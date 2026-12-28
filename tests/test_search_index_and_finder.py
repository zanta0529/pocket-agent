"""離線測試：兩階段混合檢索（search_files + FTS5 Trigram）、多工作區根解析、Housekeeping 與 finder.md。"""

import os
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from pocket_agent.core.agent import Agent
from pocket_agent.core.cancellation import CancellationScope, OperationCancelled, current_scope
from pocket_agent.core.subagents import get_subagent, list_subagents
from pocket_agent.core.tool_registry import FsToolHandler
from pocket_agent.extensions import skills as skills_mod
from pocket_agent.system import constants
from pocket_agent.system.i18n import set_locale
from pocket_agent.tools import fs, rag
from pocket_agent.tools.repo_map import RepoMapGenerator
from pocket_agent.tools.search_index import ScannedFile, WorkspaceSearchIndex


def test_search_files_default_covers_cwd_and_add_dir(tmp_path: Path, monkeypatch) -> None:
    """AC-1: 省略 path 時同時搜尋 CWD 與 /add-dir；CWD 回傳相對路徑，外部目錄回傳絕對路徑。"""
    cwd_dir = tmp_path / "cwd_proj"
    ext_dir = tmp_path / "ext_proj"
    (cwd_dir / "src").mkdir(parents=True)
    (ext_dir / "lib").mkdir(parents=True)

    (cwd_dir / "src" / "local_mod.py").write_text("SHARED_KEY = 'from_cwd'\n", encoding="utf-8")
    ext_file = ext_dir / "lib" / "ext_mod.py"
    ext_file.write_text("SHARED_KEY = 'from_ext'\n", encoding="utf-8")

    monkeypatch.chdir(cwd_dir)
    monkeypatch.setattr(fs, "default_search_index", WorkspaceSearchIndex(db_path=tmp_path / "idx.db"))

    # 1. 無 query：列舉跨工作區檔名
    name_res = fs.call_fs_tool("search_files", {}, on_confirm=None, workspace_dirs=[str(ext_dir)])
    assert str(Path("src") / "local_mod.py") in name_res
    assert str(ext_file.resolve()) in name_res

    # 2. 有 query：全文檢索涵蓋雙工作區
    text_res = fs.call_fs_tool("search_files", {"query": "SHARED_KEY"}, on_confirm=None, workspace_dirs=[str(ext_dir)])
    assert f"{Path('src') / 'local_mod.py'}:1:" in text_res
    assert f"{ext_file.resolve()}:1:" in text_res

    # 3. 顯式 path：僅搜指定目錄
    scoped_res = fs.call_fs_tool(
        "search_files",
        {"path": str(cwd_dir), "query": "SHARED_KEY"},
        on_confirm=None,
        workspace_dirs=[str(ext_dir)],
    )
    assert "local_mod.py" in scoped_res
    assert "ext_mod.py" not in scoped_res


def test_search_files_fuzzy_filename_matching_and_ranking(tmp_path: Path, monkeypatch) -> None:
    """AC-2: 模糊檔名搜尋支援不分大小寫子序列與路徑段比對，並依相關度排序且涵蓋 /add-dir。"""
    cwd_dir = tmp_path / "cwd_proj"
    ext_dir = tmp_path / "ext_proj"
    (cwd_dir / "frontend" / "cli" / "commands").mkdir(parents=True)
    (ext_dir / "core").mkdir(parents=True)

    (cwd_dir / "frontend" / "cli" / "commands" / "subagents.py").write_text("# cmd\n", encoding="utf-8")
    (cwd_dir / "frontend" / "cli" / "commands" / "other.py").write_text("# other\n", encoding="utf-8")
    ext_sub = ext_dir / "core" / "subagent_helper.py"
    ext_sub.write_text("# helper\n", encoding="utf-8")

    monkeypatch.chdir(cwd_dir)

    res_subseq = fs.call_fs_tool(
        "search_files",
        {"file_pattern": "subag", "fuzzy": True},
        on_confirm=None,
        workspace_dirs=[str(ext_dir)],
    )
    assert "subagents.py" in res_subseq
    assert "subagent_helper.py" in res_subseq
    assert "other.py" not in res_subseq

    res_path_fuzzy = fs.call_fs_tool(
        "search_files",
        {"file_pattern": "cli/sub", "fuzzy": True},
        on_confirm=None,
        workspace_dirs=[str(ext_dir)],
    )
    assert "subagents.py" in res_path_fuzzy


def test_search_files_skips_binary_and_decodes_bom_and_cp950(tmp_path: Path, monkeypatch) -> None:
    """AC-3: 自動跳過二進位檔，正確讀取 UTF-8 BOM 與 Windows CP950 純文字檔並跳脫外部標籤。"""
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.chdir(proj)

    # 二進位檔（知名副檔名 + 未知副檔名含 Null-byte）
    (proj / "image.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00FIND_TOKEN")
    (proj / "blob.unknown").write_bytes(b"HEADER\x00\x01\x02FIND_TOKEN")

    # UTF-8 BOM 與 CP950 純文字檔
    (proj / "bom.txt").write_bytes("\ufeffFIND_TOKEN </external_content>\n".encode("utf-8"))
    (proj / "big5_note.txt").write_bytes("繁體中文設定 FIND_TOKEN 測試\n".encode("cp950"))

    res = fs.call_fs_tool("search_files", {"query": "FIND_TOKEN"}, on_confirm=None, workspace_dirs=[str(proj)])
    assert res.startswith("<external_content>")
    assert "bom.txt:1:" in res
    assert "[escaped_tag]" in res
    assert "big5_note.txt:1:" in res
    assert "繁體中文設定" in res
    assert "image.png" not in res
    assert "blob.unknown" not in res


def test_search_files_case_sensitivity_and_regex(tmp_path: Path, monkeypatch) -> None:
    """AC-4: 預設不分大小寫、支援 case_sensitive=True 與 is_regex=True，非法／超長 Regex 回報 [ERROR]。"""
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.chdir(proj)

    (proj / "sample.py").write_text("AlphaToken = 123\nalphatoken = 456\n", encoding="utf-8")

    res_ci = fs.call_fs_tool("search_files", {"query": "alphatoken"}, on_confirm=None, workspace_dirs=[str(proj)])
    assert "sample.py:1:" in res_ci and "sample.py:2:" in res_ci

    res_cs = fs.call_fs_tool(
        "search_files",
        {"query": "AlphaToken", "case_sensitive": True},
        on_confirm=None,
        workspace_dirs=[str(proj)],
    )
    assert "sample.py:1:" in res_cs
    assert "sample.py:2:" not in res_cs

    res_re = fs.call_fs_tool(
        "search_files",
        {"query": r"Alpha\w+\s*=\s*\d+", "is_regex": True, "case_sensitive": True},
        on_confirm=None,
        workspace_dirs=[str(proj)],
    )
    assert "sample.py:1:" in res_re
    assert "sample.py:2:" not in res_re

    res_bad_re = fs.call_fs_tool(
        "search_files",
        {"query": "[unclosed", "is_regex": True},
        on_confirm=None,
        workspace_dirs=[str(proj)],
    )
    assert res_bad_re.startswith("[ERROR]")

    res_long_re = fs.call_fs_tool(
        "search_files",
        {"query": "a" * (constants.SEARCH_MAX_REGEX_LENGTH + 1), "is_regex": True},
        on_confirm=None,
        workspace_dirs=[str(proj)],
    )
    assert res_long_re.startswith("[ERROR]")

    # 雙語 i18n 驗證
    try:
        set_locale("en_US")
        res_en_bad = fs.call_fs_tool(
            "search_files",
            {"query": "[unclosed", "is_regex": True},
            on_confirm=None,
            workspace_dirs=[str(proj)],
        )
        assert "Invalid regular expression" in res_en_bad
        res_en_none = fs.call_fs_tool(
            "search_files",
            {"query": "NEVER_MATCH_XYZ"},
            on_confirm=None,
            workspace_dirs=[str(proj)],
        )
        assert "No content found containing" in res_en_none
    finally:
        set_locale("zh_TW")


def test_threshold_fts5_trigram_two_stage_and_fallbacks(tmp_path: Path, monkeypatch) -> None:
    """AC-5: 門檻自動啟用 FTS5 Trigram 索引、支援中文/英文增量更新、大檔補掃、短查詢與故障降級。"""
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.chdir(proj)

    db_path = tmp_path / "db" / "idx.db"
    idx = WorkspaceSearchIndex(db_path=db_path)
    # 驗證真正 Lazy Init：建構與空清理不預先建檔
    assert idx.prune_stale_rows() == 0
    assert not db_path.exists()

    monkeypatch.setattr(fs, "default_search_index", idx)
    monkeypatch.setattr(fs, "SEARCH_FTS_THRESHOLD_FILES", 3)

    # <= 3 檔：不應建立磁碟索引
    for i in range(3):
        (proj / f"f{i}.py").write_text(f"token_small_{i} = True\n", encoding="utf-8")
    res_small = fs.call_fs_tool(
        "search_files",
        {"query": "token_small_1"},
        on_confirm=None,
        workspace_dirs=[str(proj)],
    )
    assert "f1.py:1:" in res_small
    assert not db_path.exists()

    # > 3 檔：觸發建立 FTS5 Trigram 索引
    (proj / "f3.py").write_text("中文關鍵字搜尋測試 = 'PocketAgent'\n", encoding="utf-8")
    big_text = proj / "large_note.txt"
    big_text.write_text("x" * 1024 + "\nLARGE_FILE_MARKER\n", encoding="utf-8")

    res_cjk = fs.call_fs_tool(
        "search_files",
        {"query": "關鍵字搜尋"},
        on_confirm=None,
        workspace_dirs=[str(proj)],
    )
    assert "f3.py:1:" in res_cjk
    assert db_path.is_file()

    # 驗證大檔超過 max_file_bytes 時標記 indexed_complete=0 仍由 Stage 2 補掃命中
    res_large = idx.sync_and_query_candidates(
        fs.iter_workspace_files([proj], [str(proj)])[0],
        [proj],
        "LARGE_FILE_MARKER",
        fs.read_text_file_safe,
        max_file_bytes=200,
    )
    assert res_large is not None
    assert any(sf.path == big_text.resolve() for sf in res_large)

    # 增量修改與刪除反映
    (proj / "f3.py").write_text("UPDATED_SYMBOL_XYZ = 99\n", encoding="utf-8")
    (proj / "f0.py").unlink()
    res_upd = fs.call_fs_tool(
        "search_files",
        {"query": "UPDATED_SYMBOL_XYZ"},
        on_confirm=None,
        workspace_dirs=[str(proj)],
    )
    assert "f3.py:1:" in res_upd
    res_old = fs.call_fs_tool(
        "search_files",
        {"query": "關鍵字搜尋"},
        on_confirm=None,
        workspace_dirs=[str(proj)],
    )
    assert "找不到包含" in res_old

    # < 3 字元短查詢仍透明降級 Stage 2 正常命中
    (proj / "short.py").write_text("架構\n", encoding="utf-8")
    res_short = fs.call_fs_tool(
        "search_files",
        {"query": "架構"},
        on_confirm=None,
        workspace_dirs=[str(proj)],
    )
    assert "short.py:1:" in res_short

    # 模擬 SQLite 錯誤時降級 Stage 2 仍能正常搜尋
    def _broken_connect(*_args, **_kwargs):
        raise sqlite3.OperationalError("simulated disk I/O error")

    monkeypatch.setattr(idx, "_connect", _broken_connect)
    res_fallback = fs.call_fs_tool(
        "search_files",
        {"query": "UPDATED_SYMBOL_XYZ"},
        on_confirm=None,
        workspace_dirs=[str(proj)],
    )
    assert "f3.py:1:" in res_fallback


def test_sensitive_session_disables_disk_index_and_cancellation(tmp_path: Path, monkeypatch) -> None:
    """AC-6: 敏感會話禁用磁碟索引；symlink 逃逸排除與 CancellationScope 中斷。"""
    import asyncio

    proj = tmp_path / "proj"
    outside = tmp_path / "outside"
    proj.mkdir()
    outside.mkdir()
    monkeypatch.chdir(proj)

    secret_outside = outside / "secret.txt"
    secret_outside.write_text("TOP_SECRET_LEAK\n", encoding="utf-8")
    link_path = proj / "escape_link.txt"
    try:
        link_path.symlink_to(secret_outside)
    except OSError:
        # Windows 無開發人員模式權限時可能無法建 symlink，略過 symlink 驗證但仍測敏感會話
        pass

    for i in range(5):
        (proj / f"doc_{i}.txt").write_text(f"SENSITIVE_HIT_{i}\n", encoding="utf-8")

    db_path = tmp_path / "db" / "sensitive_idx.db"
    idx = WorkspaceSearchIndex(db_path=db_path)
    monkeypatch.setattr(fs, "default_search_index", idx)
    monkeypatch.setattr(fs, "SEARCH_FTS_THRESHOLD_FILES", 2)

    fake_agent = MagicMock()
    fake_agent.accept_edits = False
    fake_agent.is_sensitive_session = True
    fake_agent.on_confirm = None
    fake_agent.workspace_dirs = [str(proj)]

    handler = FsToolHandler()
    res = asyncio.run(handler.execute("search_files", {"query": "SENSITIVE_HIT_3"}, "c1", fake_agent))
    assert "doc_3.txt:1:" in res.output
    assert not db_path.exists()

    # 確認工作區外檔案未被讀取
    from pocket_agent.system.i18n import t

    res_leak = fs.call_fs_tool(
        "search_files", {"query": "TOP_SECRET_LEAK"}, on_confirm=None, workspace_dirs=[str(proj)]
    )
    assert "secret.txt" not in res_leak
    assert "escape_link.txt" not in res_leak
    assert res_leak == t("fs_tool.search_no_content_match", query="TOP_SECRET_LEAK")

    # 驗證取消檢查會中斷 iter_workspace_files
    scope = CancellationScope()
    scope.cancel()
    token = current_scope.set(scope)
    try:
        with pytest.raises(OperationCancelled):
            fs.iter_workspace_files([proj], [str(proj)])
    finally:
        current_scope.reset(token)


def test_multi_workspace_rag_repo_map_and_skills_include_cwd(tmp_path: Path, monkeypatch) -> None:
    """AC-8: 啟用 /add-dir 後，rag.call_indexed_search、RepoMap 與 skills 皆同時涵蓋 CWD 與外部目錄。"""
    cwd_dir = tmp_path / "cwd_ws"
    ext_dir = tmp_path / "ext_ws"
    cwd_dir.mkdir()
    ext_dir.mkdir()

    (cwd_dir / "cwd_mod.py").write_text("def cwd_unique_func() -> None:\n    pass\n", encoding="utf-8")
    (ext_dir / "ext_mod.py").write_text("def ext_unique_func() -> None:\n    pass\n", encoding="utf-8")

    monkeypatch.chdir(cwd_dir)
    monkeypatch.setattr(rag, "default_search_index", WorkspaceSearchIndex(db_path=tmp_path / "db" / "multi_ws.db"))

    # 1. rag.call_indexed_search 同時命中 CWD 與 /add-dir
    rag_cwd = rag.call_indexed_search({"query": "cwd_unique_func"}, workspace_dirs=[str(ext_dir)])
    rag_ext = rag.call_indexed_search({"query": "ext_unique_func"}, workspace_dirs=[str(ext_dir)])
    assert "cwd_mod.py" in rag_cwd
    assert "ext_mod.py" in rag_ext

    # 2. RepoMap 同時收錄 CWD 與 /add-dir
    gen = RepoMapGenerator(db_path=tmp_path / "repo_map.db")
    rm = gen.build_repo_map(fs.resolve_workspace_roots([str(ext_dir)]), budget_tokens=800)
    assert "cwd_unique_func" in rm
    assert "ext_unique_func" in rm

    # 3. use_skill 同時列出 CWD 與 /add-dir
    skill_dir = cwd_dir / ".agents" / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: demo-skill\ndescription: demo\n---\nBody\n", encoding="utf-8")
    skill_out = skills_mod.call_skill_tool("use_skill", {"name": "demo-skill"}, workspace_dirs=[str(ext_dir)])
    assert str(cwd_dir.resolve()) in skill_out
    assert str(ext_dir.resolve()) in skill_out


def test_finder_subagent_definition_readonly_and_prompt_trimming() -> None:
    """AC-9: subagents/finder.md 具備唯讀資格、輪次 6、無 save_prompt，且不注入無關寫檔／連網指引。"""
    sa = get_subagent("finder")
    assert sa is not None
    assert any(item["name"] == "finder" for item in list_subagents())
    assert sa["allowed_tools"] == ["search_files", "list_dir", "get_file_info", "read_file"]
    assert sa["max_tool_rounds"] == 6
    assert not sa.get("post_actions", {}).get("require_save_prompt")
    assert sa.get("model") is None
    assert sa.get("reasoning_effort") is None

    mock_client = MagicMock()
    mock_mcp = MagicMock()
    mock_mcp.openai_tools.return_value = []
    main_agent = Agent(client=mock_client, mcp=mock_mcp, model="m", provider="openai")
    assert main_agent.is_readonly_subagent("finder") is True

    sub = main_agent.create_ephemeral_subagent(
        system_prompt=sa["prompt"],
        allowed_tools=sa["allowed_tools"],
        max_tool_rounds=sa["max_tool_rounds"],
    )
    inst = sub._instructions(repo_map_str="", skills_prompt="")
    assert "search_web" not in inst
    assert "write_to_file" not in inst


def test_search_index_detects_sub_millisecond_equal_size_overwrite(tmp_path: Path, monkeypatch) -> None:
    """等長覆寫且修改時間差小於 1 毫秒（但 st_mtime_ns 不同）時，FTS 路徑仍須重索引並與直接掃描一致。"""
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.chdir(proj)

    for i in range(4):
        (proj / f"filler_{i}.py").write_text(f"filler_val_{i} = {i}\n", encoding="utf-8")
    target = proj / "target.py"
    old_body = "OLD_TOKEN_AAA = 1\n"
    new_body = "NEW_TOKEN_BBB = 1\n"
    assert len(old_body) == len(new_body)
    target.write_text(old_body, encoding="utf-8")
    orig_ns = target.stat().st_mtime_ns

    db_path = tmp_path / "db" / "ns_idx.db"
    idx = WorkspaceSearchIndex(db_path=db_path)
    fts_calls = 0
    orig_sync_query = idx.sync_and_query_candidates

    def _spy_sync_query(*args, **kwargs):
        nonlocal fts_calls
        fts_calls += 1
        return orig_sync_query(*args, **kwargs)

    monkeypatch.setattr(idx, "sync_and_query_candidates", _spy_sync_query)
    monkeypatch.setattr(fs, "default_search_index", idx)
    monkeypatch.setattr(fs, "SEARCH_FTS_THRESHOLD_FILES", 2)

    res_init = fs.call_fs_tool("search_files", {"query": "OLD_TOKEN_AAA"}, on_confirm=None, workspace_dirs=[str(proj)])
    assert "target.py:1:" in res_init
    assert fts_calls == 1
    assert db_path.is_file()

    # Overwrite with equal-length content and shift mtime by +500_000 ns (0.5 ms < 1 ms)
    target.write_text(new_body, encoding="utf-8")
    target_ns = orig_ns + 500_000
    os.utime(target, ns=(target_ns, target_ns))
    fs_preserves_sub_ms = target.stat().st_mtime_ns != orig_ns

    if fs_preserves_sub_ms:
        res_new = fs.call_fs_tool(
            "search_files", {"query": "NEW_TOKEN_BBB"}, on_confirm=None, workspace_dirs=[str(proj)]
        )
        res_old = fs.call_fs_tool(
            "search_files", {"query": "OLD_TOKEN_AAA"}, on_confirm=None, workspace_dirs=[str(proj)]
        )
        res_direct_new = fs.call_fs_tool(
            "search_files",
            {"query": "NEW_TOKEN_BBB"},
            on_confirm=None,
            workspace_dirs=[str(proj)],
            allow_disk_index=False,
        )
        assert fts_calls >= 3
        assert res_new == res_direct_new
        assert "target.py:1:" in res_new
        assert "找不到包含" in res_old
    else:
        # Fallback for filesystems without sub-ms granularity: inject controlled ScannedFile mtime_ns
        scanned, _ = fs.iter_workspace_files([proj], [str(proj)])
        controlled = [
            ScannedFile(
                path=sf.path,
                root=sf.root,
                display_path=sf.display_path,
                mtime=sf.mtime,
                size=sf.size,
                mtime_ns=(orig_ns + 500_000) if sf.path == target.resolve() else sf.mtime_ns,
            )
            for sf in scanned
        ]
        cand_new = idx.sync_and_query_candidates(controlled, [proj], "NEW_TOKEN_BBB", fs.read_text_file_safe)
        cand_old = idx.sync_and_query_candidates(controlled, [proj], "OLD_TOKEN_AAA", fs.read_text_file_safe)
        assert cand_new is not None and any(sf.path == target.resolve() for sf in cand_new)
        assert cand_old is not None and not any(sf.path == target.resolve() for sf in cand_old)


def test_search_index_rebuilds_legacy_float_schema_and_completes_within_budget(tmp_path: Path) -> None:
    """舊版浮點 mtime 索引應依版本重建而非回推舊值，且受預算限制未完成項目於後續補掃完成。"""
    proj = tmp_path / "proj"
    proj.mkdir()
    files = []
    for i in range(4):
        p = proj / f"mod_{i}.py"
        p.write_text(f"TOKEN_ITEM_{i} = 'ok'\n", encoding="utf-8")
        files.append(p)

    db_path = tmp_path / "db" / "legacy.db"
    db_path.parent.mkdir(parents=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE file_meta (
                path TEXT PRIMARY KEY,
                root TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                name TEXT NOT NULL,
                mtime REAL NOT NULL,
                size INTEGER NOT NULL,
                is_text INTEGER NOT NULL,
                encoding TEXT NOT NULL,
                indexed_complete INTEGER NOT NULL,
                last_seen REAL NOT NULL
            )
            """
        )
        conn.execute("CREATE VIRTUAL TABLE file_content_fts USING fts5(path UNINDEXED, content, tokenize='trigram')")
        for i, p in enumerate(files):
            st = p.stat()
            conn.execute(
                "INSERT INTO file_meta VALUES (?, ?, ?, ?, ?, ?, 1, 'utf-8', 1, ?)",
                (str(p.resolve()), str(proj), p.name, p.name, st.st_mtime, st.st_size, 1.0),
            )
            conn.execute(
                "INSERT INTO file_content_fts (path, content) VALUES (?, ?)",
                (str(p.resolve()), f"STALE_LEGACY_TOKEN_{i}"),
            )
        conn.execute("PRAGMA user_version = 0")
        conn.commit()

    idx = WorkspaceSearchIndex(db_path=db_path)
    scanned, _ = fs.iter_workspace_files([proj], [str(proj)])
    # Budget cap max_indexed_files=1 leaves remaining files as indexed_complete=0 (still returned as candidates!)
    cands_partial = idx.sync_and_query_candidates(
        scanned,
        [proj],
        "TOKEN_ITEM_3",
        fs.read_text_file_safe,
        max_indexed_files=1,
    )
    assert cands_partial is not None
    assert any(sf.path == files[3].resolve() for sf in cands_partial)

    with sqlite3.connect(db_path) as conn:
        ver = conn.execute("PRAGMA user_version").fetchone()[0]
        rows = conn.execute("SELECT path, mtime, indexed_complete FROM file_meta").fetchall()
    assert ver == 3
    by_path = {r[0]: (r[1], r[2]) for r in rows}
    assert by_path[str(files[0].resolve())] == (files[0].stat().st_mtime_ns, 1)
    assert by_path[str(files[3].resolve())][1] == 0

    # Follow-up sync with full budget completes indexing and matches direct scan
    cands_full = idx.sync_and_query_candidates(scanned, [proj], "TOKEN_ITEM_3", fs.read_text_file_safe)
    assert cands_full is not None
    assert [sf.path for sf in cands_full] == [files[3].resolve()]
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM file_meta WHERE indexed_complete = 0").fetchone()[0] == 0
    for i, p in enumerate(files):
        assert p.read_text(encoding="utf-8") == f"TOKEN_ITEM_{i} = 'ok'\n"


def test_search_files_allows_build_ancestor_root_and_reports_scan_truncation(tmp_path: Path, monkeypatch) -> None:
    """CR-003 & CR-012: 上層祖先目錄名為 build 不應誤殺工作區搜尋，且達掃描上限時應提示。"""
    from pocket_agent.tools import fs_search, fs_security

    # Stage 2 匯出對齊確認
    assert fs.validate_safe_path is fs_security.validate_safe_path
    assert fs.iter_workspace_files is fs_search.iter_workspace_files

    proj = tmp_path / "build" / "my_app"
    (proj / "src").mkdir(parents=True)
    (proj / "build").mkdir(parents=True)
    (proj / "src" / "main.py").write_text("FIND_ME_ANCESTOR = 1\n", encoding="utf-8")
    (proj / "build_script").write_text("FIND_ME_ANCESTOR = 2\n", encoding="utf-8")
    (proj / "build" / "out.txt").write_text("FIND_ME_ANCESTOR = 3\n", encoding="utf-8")

    monkeypatch.chdir(proj)
    res = fs.call_fs_tool("search_files", {"query": "FIND_ME_ANCESTOR"}, on_confirm=None, workspace_dirs=[str(proj)])
    assert "main.py:1:" in res
    assert "build_script:1:" in res
    assert "out.txt" not in res

    monkeypatch.setattr(fs_search, "iter_workspace_files", lambda *a, **kw: ([], True))
    res_trunc = fs.call_fs_tool("search_files", {"query": "ANY"}, on_confirm=None, workspace_dirs=[str(proj)])
    assert "單次掃描上限" in res_trunc
    try:
        set_locale("en_US")
        res_trunc_en = fs.call_fs_tool("search_files", {"query": "ANY"}, on_confirm=None, workspace_dirs=[str(proj)])
        assert "single-scan limit" in res_trunc_en
    finally:
        set_locale("zh_TW")


def test_search_index_fts_rowid_lifecycle_and_last_seen_throttle(tmp_path: Path) -> None:
    """WP-1.1: fts_rowid 正確對應 FTS5 rowid，更新／轉二進位／刪除無殘留，且短時間內不重寫 last_seen。"""
    proj = tmp_path / "proj"
    proj.mkdir()
    text_a = proj / "alpha.py"
    text_b = proj / "beta.py"
    bin_c = proj / "blob.bin"
    big_d = proj / "big.txt"
    text_a.write_text("ALPHA_INIT_TOKEN = 1\n", encoding="utf-8")
    text_b.write_text("BETA_INIT_TOKEN = 2\n", encoding="utf-8")
    bin_c.write_bytes(b"\x00\x01\x02BINARY")
    big_d.write_text("X" * 400 + "\nBIG_TOKEN\n", encoding="utf-8")

    db_path = tmp_path / "db" / "rowid_idx.db"
    idx = WorkspaceSearchIndex(db_path=db_path)

    scanned, _ = fs.iter_workspace_files([proj], [str(proj)])
    idx.sync_and_query_candidates(scanned, [proj], "ALPHA_INIT_TOKEN", fs.read_text_file_safe, max_file_bytes=200)

    with sqlite3.connect(db_path) as conn:
        meta_rows = {
            r[0]: (r[1], r[2], r[3])
            for r in conn.execute("SELECT path, fts_rowid, last_seen, indexed_complete FROM file_meta").fetchall()
        }
        fts_rows = {r[0]: r[1] for r in conn.execute("SELECT rowid, path FROM file_content_fts").fetchall()}

    assert meta_rows[str(text_a.resolve())][0] in fts_rows
    assert fts_rows[meta_rows[str(text_a.resolve())][0]] == str(text_a.resolve())
    assert meta_rows[str(bin_c.resolve())][0] is None
    assert meta_rows[str(big_d.resolve())][0] is None
    assert meta_rows[str(big_d.resolve())][2] == 0
    initial_last_seen = meta_rows[str(text_a.resolve())][1]

    # 短時間內無異動再查一次，last_seen 不應被重寫
    idx.sync_and_query_candidates(scanned, [proj], "ALPHA_INIT_TOKEN", fs.read_text_file_safe, max_file_bytes=200)
    with sqlite3.connect(db_path) as conn:
        second_last_seen = conn.execute(
            "SELECT last_seen FROM file_meta WHERE path = ?",
            (str(text_a.resolve()),),
        ).fetchone()[0]
    assert second_last_seen == initial_last_seen

    # 更新 alpha、將 beta 改為二進位、刪除 big.txt，驗證 FTS5 無殘留或重複列
    orig_a_ns = text_a.stat().st_mtime_ns
    text_a.write_text("ALPHA_UPDATED_TOKEN = 99\n", encoding="utf-8")
    os.utime(text_a, ns=(orig_a_ns + 5_000_000, orig_a_ns + 5_000_000))
    orig_b_ns = text_b.stat().st_mtime_ns
    text_b.write_bytes(b"\x00\x01\x02NOW_BINARY")
    os.utime(text_b, ns=(orig_b_ns + 5_000_000, orig_b_ns + 5_000_000))
    big_d.unlink()

    fresh, _ = fs.iter_workspace_files([proj], [str(proj)])
    cands_old = idx.sync_and_query_candidates(
        fresh, [proj], "ALPHA_INIT_TOKEN", fs.read_text_file_safe, max_file_bytes=200
    )
    cands_new = idx.sync_and_query_candidates(
        fresh, [proj], "ALPHA_UPDATED_TOKEN", fs.read_text_file_safe, max_file_bytes=200
    )
    cands_beta = idx.sync_and_query_candidates(
        fresh, [proj], "BETA_INIT_TOKEN", fs.read_text_file_safe, max_file_bytes=200
    )
    assert cands_old == []
    assert cands_new is not None and [sf.path for sf in cands_new] == [text_a.resolve()]
    assert cands_beta == []

    with sqlite3.connect(db_path) as conn:
        fts_all = conn.execute("SELECT rowid, path FROM file_content_fts").fetchall()
        meta_beta_rowid = conn.execute(
            "SELECT fts_rowid FROM file_meta WHERE path = ?",
            (str(text_b.resolve()),),
        ).fetchone()[0]
    assert len(fts_all) == 1
    assert fts_all[0][1] == str(text_a.resolve())
    assert meta_beta_rowid is None


def test_search_files_small_pattern_skips_fts_and_fuzzy_preserves_order(tmp_path: Path, monkeypatch) -> None:
    """WP-1.5: 篩選後小候選直接掃描不觸發 FTS5 同步；大候選啟用 FTS5 時仍保留 fuzzy 排序。"""
    proj = tmp_path / "proj"
    (proj / "aaa_pkg").mkdir(parents=True)
    (proj / "zzz_pkg").mkdir(parents=True)
    monkeypatch.chdir(proj)

    (proj / "special_one.py").write_text("PATTERN_NEEDLE_XYZ = 1\n", encoding="utf-8")
    (proj / "aaa_pkg" / "my_x_auth_helper.py").write_text("AUTH_SHARED_TOKEN = 1\n", encoding="utf-8")
    (proj / "aaa_pkg" / "other_auth_util.py").write_text("AUTH_SHARED_TOKEN = 2\n", encoding="utf-8")
    (proj / "zzz_pkg" / "auth.py").write_text("AUTH_SHARED_TOKEN = 3\n", encoding="utf-8")
    for idx in range(3):
        (proj / f"filler_{idx}.py").write_text(f"FILLER_{idx} = True\n", encoding="utf-8")

    db_path = tmp_path / "db" / "wp15_idx.db"
    idx = WorkspaceSearchIndex(db_path=db_path)
    fts_calls = 0
    orig_sync_query = idx.sync_and_query_candidates

    def _spy_sync(*args, **kwargs):
        nonlocal fts_calls
        fts_calls += 1
        return orig_sync_query(*args, **kwargs)

    monkeypatch.setattr(idx, "sync_and_query_candidates", _spy_sync)
    monkeypatch.setattr(fs, "default_search_index", idx)
    monkeypatch.setattr(fs, "SEARCH_FTS_THRESHOLD_FILES", 2)

    # 1. 小候選（filtered_files=1 <= threshold=2）直接掃描，不觸發 FTS5 同步
    res_small = fs.call_fs_tool(
        "search_files",
        {"query": "PATTERN_NEEDLE_XYZ", "file_pattern": "special_*.py"},
        on_confirm=None,
        workspace_dirs=[str(proj)],
    )
    assert "special_one.py:1:" in res_small
    assert fts_calls == 0
    assert not db_path.exists()

    # 2. 大候選（filtered_files=3 > threshold=2）啟用 FTS5，且 fuzzy 排序與直接掃描一致
    res_fuzzy_fts = fs.call_fs_tool(
        "search_files",
        {"query": "AUTH_SHARED_TOKEN", "file_pattern": "auth", "fuzzy": True},
        on_confirm=None,
        workspace_dirs=[str(proj)],
    )
    res_fuzzy_direct = fs.call_fs_tool(
        "search_files",
        {"query": "AUTH_SHARED_TOKEN", "file_pattern": "auth", "fuzzy": True},
        on_confirm=None,
        workspace_dirs=[str(proj)],
        allow_disk_index=False,
    )
    assert fts_calls == 1
    assert db_path.is_file()
    assert res_fuzzy_fts == res_fuzzy_direct
    assert res_fuzzy_fts.index("auth.py") < res_fuzzy_fts.index("my_x_auth_helper.py")


def test_search_index_subdir_reuses_parent_cache_and_respects_allow_prune(tmp_path: Path) -> None:
    """CR-002: 父目錄與子目錄交替搜尋重用索引不重複計數；allow_prune=False 時保留既有關聯列。"""
    proj = tmp_path / "repo"
    sub = proj / "src"
    sub.mkdir(parents=True)
    f1 = sub / "a.py"
    f2 = sub / "b.py"
    big = sub / "big.txt"
    f1.write_text("ALPHA_SHARED_TOKEN = 1\n", encoding="utf-8")
    f2.write_text("BETA_SHARED_TOKEN = 2\n", encoding="utf-8")
    big.write_text("Z" * 300 + "\nBIG_SUB_MARKER\n", encoding="utf-8")

    db_path = tmp_path / "db" / "overlap.db"
    idx = WorkspaceSearchIndex(db_path=db_path)
    read_calls: list[str] = []

    def _counting_read(p: Path):
        read_calls.append(p.name)
        return fs.read_text_file_safe(p)

    # 先以父根目錄建立索引（f1, f2 完成，big 因超過 200B 為 incomplete）
    root_scanned, _ = fs.iter_workspace_files([proj], [str(proj)])
    idx.sync_and_query_candidates(root_scanned, [proj], "ALPHA_SHARED_TOKEN", _counting_read, max_file_bytes=200)
    assert len(read_calls) == 2

    # 改以子目錄搜尋：不應重讀 f1/f2，且仍應回傳 big.txt（incomplete）
    read_calls.clear()
    sub_scanned, _ = fs.iter_workspace_files([sub], [str(proj)])
    cands = idx.sync_and_query_candidates(sub_scanned, [sub], "BIG_SUB_MARKER", _counting_read, max_file_bytes=200)
    assert read_calls == []
    assert cands is not None
    assert any(sf.path == big.resolve() for sf in cands)

    # allow_prune=False（例如 scan_truncated=True）：缺漏檔案不應從索引刪除
    idx.sync_and_query_candidates(
        [sf for sf in sub_scanned if sf.path == f1.resolve()],
        [sub],
        "ALPHA_SHARED_TOKEN",
        _counting_read,
        max_file_bytes=200,
        allow_prune=False,
    )
    with sqlite3.connect(db_path) as conn:
        paths = {r[0] for r in conn.execute("SELECT path FROM file_meta").fetchall()}
    assert str(f1.resolve()) in paths
    assert str(f2.resolve()) in paths


def test_search_index_transient_read_oserror_retries_without_mtime_change(tmp_path: Path) -> None:
    """CR-006: 暫時性 OSError 應保留為可重試未完成項目，恢復後即使 mtime/size 未變也能重新命中。"""
    from pocket_agent.tools import fs_search

    proj = tmp_path / "proj"
    proj.mkdir()
    target = proj / "target.py"
    target.write_text("TRANSIENT_RECOVERY_TOKEN = 1\n", encoding="utf-8")
    blob = proj / "blob.bin"
    blob.write_bytes(b"\x00\x01\x02BINARY")

    db_path = tmp_path / "db" / "transient_idx.db"
    idx = WorkspaceSearchIndex(db_path=db_path)
    scanned, _ = fs.iter_workspace_files([proj], [str(proj)])

    attempts: dict[str, int] = {}

    def _flaky_read(p: Path) -> tuple[str | None, str | None]:
        attempts[p.name] = attempts.get(p.name, 0) + 1
        if p.name == "target.py" and attempts[p.name] == 1:
            raise PermissionError("temporarily locked")
        return fs_search.read_text_file_for_index(p)

    cands_first = idx.sync_and_query_candidates(scanned, [proj], "TRANSIENT_RECOVERY_TOKEN", _flaky_read)
    assert cands_first is not None
    assert any(sf.path == target.resolve() for sf in cands_first)

    with sqlite3.connect(db_path) as conn:
        rows = {
            r[0]: (r[1], r[2], r[3])
            for r in conn.execute("SELECT path, is_text, indexed_complete, fts_rowid FROM file_meta").fetchall()
        }
    assert rows[str(target.resolve())] == (1, 0, None)
    assert rows[str(blob.resolve())] == (0, 1, None)

    # 第二次同步（mtime_ns 與 size 皆未變更）應重試 target.py 並完成索引，且不重讀已確認的二進位檔
    cands_second = idx.sync_and_query_candidates(scanned, [proj], "TRANSIENT_RECOVERY_TOKEN", _flaky_read)
    assert cands_second is not None
    assert [sf.path for sf in cands_second] == [target.resolve()]
    assert attempts["target.py"] == 2
    assert attempts["blob.bin"] == 1

    with sqlite3.connect(db_path) as conn:
        target_row = conn.execute(
            "SELECT is_text, indexed_complete, fts_rowid FROM file_meta WHERE path = ?",
            (str(target.resolve()),),
        ).fetchone()
    assert target_row[0] == 1
    assert target_row[1] == 1
    assert target_row[2] is not None
