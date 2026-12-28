"""RepoMapGenerator 專案結構地圖單元測試。"""

import sqlite3
import warnings
from pathlib import Path

import pytest

from pocket_agent.tools.fs import iter_workspace_files
from pocket_agent.tools.repo_map import RepoMapGenerator, extract_file_skeleton


def test_extract_file_skeleton(tmp_path):
    code = """
class MyService(BaseService):
    '''Service description.'''
    def __init__(self, port: int = 8080) -> None:
        self.port = port
        print("initializing")

    async def run_job(self, task_id: str) -> bool:
        if task_id:
            return True
        return False

def standalone_helper(x: int, y: int) -> int:
    return x + y
"""
    py_file = tmp_path / "sample.py"
    py_file.write_text(code, encoding="utf-8")

    skeleton = extract_file_skeleton(py_file)
    assert "class MyService(BaseService):" in skeleton
    assert "def __init__(self, port: int=8080) -> None: ..." in skeleton
    assert "async def run_job(self, task_id: str) -> bool: ..." in skeleton
    assert "def standalone_helper(x: int, y: int) -> int: ..." in skeleton
    # 驗證實作細節被省略
    assert "self.port = port" not in skeleton
    assert "initializing" not in skeleton


def test_repo_map_generator_caching_and_budget(tmp_path):
    db_file = tmp_path / "test_cache.db"
    generator = RepoMapGenerator(db_path=db_file)

    p1 = tmp_path / "mod_a.py"
    p1.write_text("class Alpha:\n    def do_a(self): pass\n", encoding="utf-8")
    p2 = tmp_path / "mod_b.py"
    p2.write_text("class Beta:\n    def do_b(self): pass\n", encoding="utf-8")

    # 首次建置
    res1 = generator.build_repo_map([tmp_path], budget_tokens=500)
    assert "mod_a.py" in res1
    assert "class Alpha:" in res1
    assert "mod_b.py" in res1
    assert "class Beta:" in res1

    # 驗證第二次直接讀取快取（mtime 一致）
    res2 = generator.build_repo_map([tmp_path], budget_tokens=500)
    assert res1 == res2

    # 驗證嚴格預算控制截斷
    tight_res = generator.build_repo_map([tmp_path], budget_tokens=30)
    # 預算極小時可能只放下開頭或截斷第二個檔案
    assert len(tight_res) < len(res1)


@pytest.mark.parametrize("explicit_prune", [True, False])
def test_repo_map_prunes_stale_entries(tmp_path, explicit_prune: bool):
    db_file = tmp_path / f"test_prune_{explicit_prune}.db"
    generator = RepoMapGenerator(db_path=db_file)

    live_file = tmp_path / "live.py"
    live_file.write_text("def keep_me(): pass\n", encoding="utf-8")
    dead_file = tmp_path / "dead.py"
    dead_file.write_text("def remove_me(): pass\n", encoding="utf-8")

    generator.build_repo_map([tmp_path], budget_tokens=500)
    dead_file.unlink()

    if explicit_prune:
        assert generator.prune_stale_entries(vacuum=True) == 1
    else:
        generator.build_repo_map([tmp_path], budget_tokens=500)

    with sqlite3.connect(db_file) as conn:
        paths = [r[0] for r in conn.execute("SELECT path FROM file_ast_cache").fetchall()]
    assert str(live_file.resolve()) in paths
    assert str(dead_file.resolve()) not in paths


def test_repo_map_lazy_db_init_and_external_root_relative_path(tmp_path, monkeypatch):
    """驗證 RepoMapGenerator(db_path=None) 延遲初始化不立即建立檔案，且非 cwd 工作區保留子目錄相對路徑。"""
    fake_user = tmp_path / "lazy_user"
    monkeypatch.setattr("pocket_agent.tools.repo_map.user_dir", lambda: fake_user)

    gen = RepoMapGenerator()
    # 建構時尚未觸發任何磁碟或資料庫建立
    assert not (fake_user / "db" / "repo_map_cache.db").exists()

    ext_root = tmp_path / "external_repo"
    sub_pkg = ext_root / "subpkg"
    sub_pkg.mkdir(parents=True)
    (sub_pkg / "worker.py").write_text("def run_worker() -> None:\n    pass\n", encoding="utf-8")

    # 將 cwd 設為另一個無關目錄，驗證仍能顯示 subpkg/worker.py 而非僅 worker.py
    other_cwd = tmp_path / "other_cwd"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)

    res = gen.build_repo_map([ext_root], budget_tokens=500)
    assert (fake_user / "db" / "repo_map_cache.db").is_file()
    assert "subpkg" in res and "worker.py" in res
    assert "def run_worker() -> None: ..." in res


def test_extract_file_skeleton_and_repo_map_suppress_syntax_warning(tmp_path: Path) -> None:
    """驗證含無效跳脫字元之 .py 檔於萃取與建置 Repo Map 時不發出 SyntaxWarning。"""
    proj = tmp_path / "proj"
    proj.mkdir()
    bad_escape_file = proj / "escape_sample.py"
    bad_escape_file.write_text(
        "def escape_demo() -> str:\n    return '\\ '\n",
        encoding="utf-8",
    )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        skeleton = extract_file_skeleton(bad_escape_file)
        assert "def escape_demo() -> str: ..." in skeleton

        gen = RepoMapGenerator(db_path=tmp_path / "warn_cache.db")
        res = gen.build_repo_map([proj], budget_tokens=500)
        assert "escape_sample.py" in res
        assert "def escape_demo() -> str: ..." in res

    syntax_warnings = [w for w in caught if issubclass(w.category, SyntaxWarning)]
    assert syntax_warnings == []


def test_repo_map_excludes_cache_and_gitignored_dirs(tmp_path: Path) -> None:
    """驗證 .cache 與 .gitignore 排除目錄不會被掃描、解析或寫入快取資料庫。"""
    proj = tmp_path / "proj"
    (proj / "src").mkdir(parents=True)
    (proj / ".cache" / "pre-commit").mkdir(parents=True)
    (proj / "ignored_pkg").mkdir(parents=True)

    (proj / ".gitignore").write_text("ignored_pkg/\n", encoding="utf-8")
    (proj / "src" / "app.py").write_text("def run_app() -> None:\n    pass\n", encoding="utf-8")
    (proj / ".cache" / "pre-commit" / "bad.py").write_text(
        "def cached_bad() -> str:\n    return '\\ '\n",
        encoding="utf-8",
    )
    (proj / "ignored_pkg" / "skip.py").write_text("def ignored_fn() -> None:\n    pass\n", encoding="utf-8")

    db_file = tmp_path / "exclude_cache.db"
    gen = RepoMapGenerator(db_path=db_file)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        res = gen.build_repo_map([proj], budget_tokens=800)

    assert [w for w in caught if issubclass(w.category, SyntaxWarning)] == []
    assert "app.py" in res
    assert "def run_app() -> None: ..." in res
    assert "cached_bad" not in res
    assert "ignored_fn" not in res

    with sqlite3.connect(db_file) as conn:
        cached_paths = [r[0] for r in conn.execute("SELECT path FROM file_ast_cache").fetchall()]
    assert any("app.py" in p for p in cached_paths)
    assert not any(".cache" in p or "ignored_pkg" in p for p in cached_paths)


def test_repo_map_skips_home_and_parent_roots_but_allows_project_subdir(tmp_path: Path, monkeypatch) -> None:
    """驗證傳入使用者家目錄或其上層目錄時略過掃描，但家目錄下之專案子目錄仍正常建圖。"""
    fake_home = tmp_path / "fake_home"
    proj_dir = fake_home / "proj"
    proj_dir.mkdir(parents=True)

    (fake_home / "loose.py").write_text("def home_loose() -> None:\n    pass\n", encoding="utf-8")
    (proj_dir / "mod.py").write_text("def project_fn() -> None:\n    pass\n", encoding="utf-8")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    gen = RepoMapGenerator(db_path=tmp_path / "home_guard.db")
    assert gen.build_repo_map([fake_home], budget_tokens=500) == ""
    assert gen.build_repo_map([tmp_path], budget_tokens=500) == ""

    res_sub = gen.build_repo_map([proj_dir], budget_tokens=500)
    assert "mod.py" in res_sub
    assert "def project_fn() -> None: ..." in res_sub
    assert "home_loose" not in res_sub


def test_iter_workspace_files_extensions_and_repo_map_budget_early_stop(tmp_path: Path, monkeypatch) -> None:
    """驗證 extensions 過濾僅收錄 .py 檔，且 Repo Map 達 Token 預算上限後立即停止解析剩餘檔案。"""
    from pocket_agent.tools import repo_map as repo_map_mod

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "readme.md").write_text("# Doc\n", encoding="utf-8")
    (proj / "notes.txt").write_text("plain\n", encoding="utf-8")

    for idx in range(5):
        (proj / f"mod_{idx:02d}.py").write_text(
            f"def func_{idx:02d}(alpha: int, beta: str) -> bool:\n    return True\n",
            encoding="utf-8",
        )

    scanned, _ = iter_workspace_files([proj], [str(proj)], extensions=frozenset({".py"}))
    assert len(scanned) == 5
    assert all(sf.path.suffix == ".py" for sf in scanned)

    parse_calls: list[str] = []
    orig_extract = repo_map_mod.extract_file_skeleton

    def _counting_extract(py_path: Path) -> str:
        parse_calls.append(py_path.name)
        return orig_extract(py_path)

    monkeypatch.setattr(repo_map_mod, "extract_file_skeleton", _counting_extract)

    gen = RepoMapGenerator(db_path=tmp_path / "early_stop.db")
    res = gen.build_repo_map([proj], budget_tokens=80)
    assert "mod_00.py" in res
    assert len(parse_calls) < 5


def test_pagerank_reads_only_head_prefix_via_stream(tmp_path: Path) -> None:
    """_rank_files_with_pagerank 須以串流 read(head_chars) 讀取前綴，不可整份解碼。"""
    from types import SimpleNamespace

    from pocket_agent.system.constants import REPO_MAP_PAGERANK_HEAD_CHARS
    from pocket_agent.tools.repo_map import _rank_files_with_pagerank

    read_sizes: list[int | None] = []

    class _SpyTextStream:
        def __init__(self, text: str) -> None:
            self._text = text

        def __enter__(self):
            return self

        def __exit__(self, *_exc) -> None:
            return None

        def read(self, size: int = -1) -> str:
            read_sizes.append(size)
            return self._text[:size] if size >= 0 else self._text

    class _SpyPath:
        def __init__(self, real_path: Path, text: str) -> None:
            self._real = real_path
            self._text = text
            self.stem = real_path.stem

        def suffix_val(self) -> str:
            return self._real.suffix

        @property
        def suffix(self) -> str:
            return self._real.suffix

        def open(self, *_args, **_kwargs):
            return _SpyTextStream(self._text)

        def read_text(self, *_args, **_kwargs):
            raise AssertionError("不應呼叫 read_text() 解碼整份檔案")

        def __hash__(self) -> int:
            return hash(self._real)

        def __eq__(self, other: object) -> bool:
            if isinstance(other, _SpyPath):
                return self._real == other._real
            return self._real == other

    p_a = tmp_path / "alpha.py"
    p_b = tmp_path / "beta.py"
    prefix_a = "import beta\n" + ("# pad\n" * 10)
    huge_tail = "x = 1\n" * 10_000

    spy_a1 = _SpyPath(p_a, prefix_a + "tail_one\n")
    spy_a2 = _SpyPath(p_a, prefix_a + huge_tail)
    spy_b = _SpyPath(p_b, "def target():\n    pass\n")

    scores1 = _rank_files_with_pagerank([SimpleNamespace(path=spy_a1, size=100), SimpleNamespace(path=spy_b, size=50)])
    scores2 = _rank_files_with_pagerank(
        [SimpleNamespace(path=spy_a2, size=len(prefix_a + huge_tail)), SimpleNamespace(path=spy_b, size=50)]
    )

    assert read_sizes
    assert all(sz == REPO_MAP_PAGERANK_HEAD_CHARS for sz in read_sizes)
    assert scores1[spy_b] == scores2[spy_b]
    assert scores1[spy_b] > scores1[spy_a1]


def test_repo_map_scoped_prune_bounded_cache_and_cwd_key(tmp_path: Path, monkeypatch) -> None:
    """WP-1.3: 未命中僅清理本次 root 範圍、_map_cache 受上限約束且 cache_key 包含 cwd。"""
    from pocket_agent.system.constants import REPO_MAP_MEMORY_CACHE_MAX_ENTRIES

    proj = tmp_path / "proj"
    sub = proj / "pkg"
    sub.mkdir(parents=True)
    other_cwd = tmp_path / "other_cwd"
    other_cwd.mkdir()

    live = sub / "live.py"
    live.write_text("def alive() -> None:\n    pass\n", encoding="utf-8")
    dead = sub / "dead.py"
    dead.write_text("def gone() -> None:\n    pass\n", encoding="utf-8")

    db_file = tmp_path / "scoped_cache.db"
    gen = RepoMapGenerator(db_path=db_file)
    foreign_path = str((tmp_path / "foreign_repo" / "phantom.py").resolve())

    # 1. 建置並刪除 proj/pkg/dead.py，同時預塞一筆不存在於磁碟的他專案紀錄
    gen.build_repo_map([proj], budget_tokens=500)
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO file_ast_cache (path, mtime, skeleton) VALUES (?, ?, ?)",
            (foreign_path, 1234.0, "def foreign(): ..."),
        )
        conn.commit()
    dead.unlink()

    gen.build_repo_map([proj], budget_tokens=500)
    with sqlite3.connect(db_file) as conn:
        cached_paths = {r[0] for r in conn.execute("SELECT path FROM file_ast_cache").fetchall()}
    assert str(live.resolve()) in cached_paths
    assert str(dead.resolve()) not in cached_paths
    assert foreign_path in cached_paths  # 未被 build_repo_map([proj]) 誤掃或刪除

    # 2. 不同 cwd 產生對應相對路徑，不誤命中舊快取
    monkeypatch.chdir(proj)
    map_from_proj = gen.build_repo_map([proj], budget_tokens=500)
    monkeypatch.chdir(other_cwd)
    map_from_other = gen.build_repo_map([proj], budget_tokens=500)
    assert map_from_proj != map_from_other or ("pkg" in map_from_proj and "pkg" in map_from_other)
    assert len(gen._map_cache) >= 2

    # 3. _map_cache 受 REPO_MAP_MEMORY_CACHE_MAX_ENTRIES 約束
    for i in range(REPO_MAP_MEMORY_CACHE_MAX_ENTRIES + 5):
        gen.build_repo_map([proj], budget_tokens=200 + i)
    assert len(gen._map_cache) <= REPO_MAP_MEMORY_CACHE_MAX_ENTRIES


def test_repo_map_regex_bounded_and_db_error_and_mtime_ns_invalidation(tmp_path: Path) -> None:
    """CR-003 & CR-008: 長行不觸發回溯、損毀 DB 降級即時解析、亞毫秒等長覆寫使 SQLite 快取失效。"""
    import os
    import time

    from pocket_agent.tools.repo_map import _extract_regex_skeleton

    # 1. CR-003: 超長 Java/PHP 無括號修飾詞行快速完成
    evil_java = "public " + ("static " * 200) + ("Foo " * 200) + "bar;"
    t0 = time.monotonic()
    assert _extract_regex_skeleton(evil_java, ".java") == ""
    assert _extract_regex_skeleton("public static " + "a " * 400 + "function;", ".php") == ""
    assert (time.monotonic() - t0) < 0.5

    # 2. CR-008: 損毀的 SQLite 資料庫應降級即時解析而不崩潰
    proj = tmp_path / "proj"
    proj.mkdir()
    mod = proj / "mod.py"
    mod.write_text("def old_fn() -> int:\n    return 1\n", encoding="utf-8")

    corrupt_db = tmp_path / "corrupt_repo_map.db"
    corrupt_db.write_bytes(b"not a sqlite database at all")
    gen_corrupt = RepoMapGenerator(db_path=corrupt_db)
    res_corrupt = gen_corrupt.build_repo_map([proj], budget_tokens=500)
    assert "def old_fn() -> int: ..." in res_corrupt

    # 3. CR-008: 相同大小、亞毫秒 mtime_ns 變動時 SQLite 快取應重新解析
    good_db = tmp_path / "ns_repo_map.db"
    gen = RepoMapGenerator(db_path=good_db)
    res_v1 = gen.build_repo_map([proj], budget_tokens=500)
    assert "def old_fn() -> int: ..." in res_v1

    orig_ns = mod.stat().st_mtime_ns
    new_body = "def new_fn() -> int:\n    return 1\n"
    assert len(new_body) == len("def old_fn() -> int:\n    return 1\n")
    mod.write_text(new_body, encoding="utf-8")
    target_ns = orig_ns + 500_000
    os.utime(mod, ns=(target_ns, target_ns))
    if mod.stat().st_mtime_ns != orig_ns:
        gen2 = RepoMapGenerator(db_path=good_db)
        res_v2 = gen2.build_repo_map([proj], budget_tokens=500)
        assert "def new_fn() -> int: ..." in res_v2
        assert "def old_fn() -> int: ..." not in res_v2


def test_repo_map_cache_key_distinguishes_root_paths_and_order(tmp_path: Path, monkeypatch) -> None:
    """CR-010: 相同檔案集合但不同 root_paths（含順序差異）時，快取鍵須區分以避免相對路徑污染。"""
    other_cwd = tmp_path / "other_cwd"
    other_cwd.mkdir()
    parent = tmp_path / "parent"
    pkg = parent / "pkg"
    pkg.mkdir(parents=True)
    (pkg / "mod.py").write_text("def ext_fn() -> None:\n    pass\n", encoding="utf-8")

    monkeypatch.chdir(other_cwd)
    gen = RepoMapGenerator(db_path=tmp_path / "roots_key.db")

    res_parent = gen.build_repo_map([parent], budget_tokens=500)
    res_pkg = gen.build_repo_map([pkg], budget_tokens=500)
    nested_rel = str(Path("pkg") / "mod.py")
    assert nested_rel in res_parent
    assert nested_rel not in res_pkg
    assert "mod.py" in res_pkg

    res_order_a = gen.build_repo_map([parent, pkg], budget_tokens=500)
    res_order_b = gen.build_repo_map([pkg, parent], budget_tokens=500)
    assert nested_rel in res_order_a
    assert nested_rel not in res_order_b
    assert "mod.py" in res_order_b
