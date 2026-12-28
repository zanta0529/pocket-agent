"""輕量級 Python AST 專案結構地圖產生器 (Pocket Repo Map)。

借鏡 Aider 經典 Repo Map 架構，利用 Python 原生 ast 模組提取專案所有模組之
類別定義與函式簽名（省略內部實作代碼），並透過 SQLite 與 mtime 進行增量快取，
最後依動態 Token 預算（預設約 1,024 tokens）組裝為專案鳥瞰地圖注入 Prompt。
"""

import ast
import logging
import os
import re
import sqlite3
import threading
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pocket_agent.core.context_budget import estimate_tokens
from pocket_agent.system.config import config
from pocket_agent.system.constants import (
    DEFAULT_REPO_MAP_BUDGET_TOKENS,
    MAX_FILE_SEARCH_SIZE_BYTES,
    REPO_MAP_MAX_REGEX_LINE_CHARS,
    REPO_MAP_MAX_SCAN_FILES,
    REPO_MAP_MEMORY_CACHE_MAX_ENTRIES,
    REPO_MAP_PAGERANK_DAMPING,
    REPO_MAP_PAGERANK_HEAD_CHARS,
    REPO_MAP_PAGERANK_ITERATIONS,
    REPO_MAP_PAGERANK_MAX_FILES,
)
from pocket_agent.system.paths import user_dir
from pocket_agent.tools.fs_search import iter_workspace_files

log = logging.getLogger("pocket-agent")

# 向後相容別名 (對齊 constants.py)
DEFAULT_REPO_MAP_BUDGET = DEFAULT_REPO_MAP_BUDGET_TOKENS

_PY_EXTENSIONS = frozenset({".py"})
_JS_TS_EXTENSIONS = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"})
_GO_EXTENSIONS = frozenset({".go"})
_RUST_EXTENSIONS = frozenset({".rs"})
_JVM_CS_EXTENSIONS = frozenset({".java", ".kt", ".cs"})
_C_CPP_EXTENSIONS = frozenset({".c", ".h", ".cpp", ".cc", ".hpp"})
_RUBY_EXTENSIONS = frozenset({".rb"})
_PHP_EXTENSIONS = frozenset({".php"})

_REPO_MAP_EXTENSIONS = (
    _PY_EXTENSIONS
    | _JS_TS_EXTENSIONS
    | _GO_EXTENSIONS
    | _RUST_EXTENSIONS
    | _JVM_CS_EXTENSIONS
    | _C_CPP_EXTENSIONS
    | _RUBY_EXTENSIONS
    | _PHP_EXTENSIONS
)
_MAX_SKELETON_LINES_PER_FILE = 80

_LANG_SKELETON_PATTERNS: tuple[tuple[frozenset[str], tuple[re.Pattern[str], ...]], ...] = (
    (
        _JS_TS_EXTENSIONS,
        (
            re.compile(
                r"^\s*(?:export\s+(?:default\s+)?)?(?:declare\s+)?"
                r"(?:abstract\s+)?(?:class|interface|type|enum)\s+[A-Za-z_$][\w$]*(?:<[^>{}]+>)?(?:\s+extends\s+[\w$.<>]+)?"
            ),
            re.compile(
                r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s*\*?\s*[A-Za-z_$][\w$]*\s*"
                r"(?:<[^>{}]+>)?\([^)]*\)(?:\s*:\s*[^={;\n]+)?"
            ),
            re.compile(
                r"^\s*(?:export\s+(?:const|let)\s+)[A-Za-z_$][\w$]*\s*=\s*(?:async\s+)?\([^)]*\)\s*(?::\s*[^=;\n]+)?=>"
            ),
        ),
    ),
    (
        _GO_EXTENSIONS,
        (
            re.compile(r"^\s*type\s+[A-Za-z_]\w*\s+(?:struct|interface)\b"),
            re.compile(r"^\s*func\s+(?:\([^)]+\)\s*)?[A-Za-z_]\w*\s*(?:\[[^\]]+\])?\([^)]*\)(?:\s*[^{\n]+)?"),
        ),
    ),
    (
        _RUST_EXTENSIONS,
        (
            re.compile(r"^\s*(?:pub(?:\([^)]+\))?\s+)?(?:struct|enum|trait|type)\s+[A-Za-z_]\w*(?:<[^>{}]+>)?"),
            re.compile(r"^\s*impl(?:<[^>{}]+>)?\s+[A-Za-z_][\w:<>]*(?:\s+for\s+[A-Za-z_][\w:<>]*)?"),
            re.compile(
                r"^\s*(?:pub(?:\([^)]+\))?\s+)?(?:async\s+)?fn\s+[A-Za-z_]\w*(?:<[^>{}]+>)?\([^)]*\)(?:\s*->\s*[^{\n]+)?"
            ),
        ),
    ),
    (
        _JVM_CS_EXTENSIONS,
        (
            re.compile(
                r"^\s*(?:(?:public|private|protected|internal|abstract|final|sealed|static|data|open)\s+)*"
                r"(?:class|interface|enum|record|struct)\s+[A-Za-z_]\w*(?:<[^>{}]+>)?"
            ),
            re.compile(
                r"^\s*(?:(?:public|protected|internal|private|static|async|override|virtual|suspend|fun)\s+)+"
                r"(?:[\w.<>\[\]?,]+\s+)?[A-Za-z_]\w*\s*\([^;{}]*\)"
            ),
        ),
    ),
    (
        _C_CPP_EXTENSIONS,
        (
            re.compile(r"^\s*(?:template\s*<[^>]+>\s*)?(?:class|struct|enum|namespace)\s+[A-Za-z_]\w*"),
            re.compile(r"^\s*(?:static\s+|inline\s+|virtual\s+|extern\s+)*[\w:*&<>]+\s+[A-Za-z_]\w*\s*\([^;{}]*\)"),
        ),
    ),
    (
        _RUBY_EXTENSIONS,
        (
            re.compile(r"^\s*(?:class|module)\s+[A-Z][\w:]*"),
            re.compile(r"^\s*def\s+(?:self\.)?[A-Za-z_]\w*[!?=]?(?:\([^)]*\))?"),
        ),
    ),
    (
        _PHP_EXTENSIONS,
        (
            re.compile(r"^\s*(?:abstract\s+|final\s+)?(?:class|interface|trait|enum)\s+[A-Za-z_]\w*"),
            re.compile(r"^\s*(?:(?:public|protected|private|static)\s+)*function\s+[A-Za-z_]\w*\s*\([^)]*\)"),
        ),
    ),
)

_PY_IMPORT_RE = re.compile(r"^\s*(?:from\s+([\w.]+)\s+import|import\s+([\w.,\s]+))", re.MULTILINE)
_JS_IMPORT_RE = re.compile(r"""(?:from|require\s*\(|import\s*\()\s*['"]([^'"]+)['"]""")
_GENERIC_INCLUDE_RE = re.compile(
    r"""^\s*(?:use\s+([\w:]+)|#include\s+["<]([^">]+)[">]|import\s+["']([^"']+)["'])""",
    re.MULTILINE,
)


class _AstSignatureExtractor(ast.NodeVisitor):
    """走訪 AST 僅萃取類別與函式定義簽名，忽略實作細節。"""

    def __init__(self):
        self.lines: list[str] = []
        self._indent = 0

    def _pad(self) -> str:
        return "  " * self._indent

    def visit_ClassDef(self, node: ast.ClassDef) -> Any:
        bases = [ast.unparse(b) for b in node.bases]
        bases_str = f"({', '.join(bases)})" if bases else ""
        self.lines.append(f"{self._pad()}class {node.name}{bases_str}:")
        self._indent += 1
        for item in node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self.visit(item)
        self._indent -= 1

    def visit_FunctionDef(self, node: ast.FunctionDef) -> Any:
        self._record_func(node, is_async=False)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> Any:
        self._record_func(node, is_async=True)

    def _record_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef, is_async: bool) -> None:
        prefix = "async def " if is_async else "def "
        # 參數列表格式化
        args_str = ast.unparse(node.args)
        returns_str = f" -> {ast.unparse(node.returns)}" if node.returns else ""
        self.lines.append(f"{self._pad()}{prefix}{node.name}({args_str}){returns_str}: ...")


def _extract_regex_skeleton(source: str, suffix: str) -> str:
    """使用表驅動正規表示式萃取非 Python 語言之結構簽名（不含函式主體）。"""
    patterns: tuple[re.Pattern[str], ...] = ()
    for exts, compiled in _LANG_SKELETON_PATTERNS:
        if suffix in exts:
            patterns = compiled
            break
    if not patterns:
        return ""

    lines: list[str] = []
    seen: set[str] = set()
    for raw_line in source.splitlines():
        if not raw_line.strip():
            continue
        candidate_line = raw_line[:REPO_MAP_MAX_REGEX_LINE_CHARS]
        for pat in patterns:
            match = pat.match(candidate_line)
            if match:
                sig = match.group(0).strip().rstrip("{").strip()
                if sig and sig not in seen and len(sig) <= 160:
                    seen.add(sig)
                    lines.append(sig)
                break
        if len(lines) >= _MAX_SKELETON_LINES_PER_FILE:
            break
    return "\n".join(lines)


def extract_file_skeleton(file_path: Path) -> str:
    """提取單一程式碼檔案的類別／型別與函式結構簽名；解析失敗或檔案過大回傳空字串。"""
    try:
        if file_path.stat().st_size > MAX_FILE_SEARCH_SIZE_BYTES:
            return ""
        source = file_path.read_text(encoding="utf-8", errors="replace")
        suffix = file_path.suffix.lower()
        if suffix not in _PY_EXTENSIONS:
            return _extract_regex_skeleton(source, suffix)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(source, filename=str(file_path))
        extractor = _AstSignatureExtractor()
        for stmt in tree.body:
            if isinstance(stmt, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                extractor.visit(stmt)
        return "\n".join(extractor.lines)
    except Exception as e:
        log.debug("無法解析結構骨架: %s: %s", file_path, e)
        return ""


def _extract_import_refs(source: str, suffix: str) -> set[str]:
    """從原始碼輕量萃取被引用模組名稱或路徑片段（供 PageRank 建立邊使用）。"""
    refs: set[str] = set()
    if suffix in _PY_EXTENSIONS:
        for mod_from, mod_imp in _PY_IMPORT_RE.findall(source):
            if mod_from:
                for part in mod_from.split("."):
                    if part:
                        refs.add(part.lower())
            if mod_imp:
                for chunk in mod_imp.split(","):
                    for part in chunk.strip().split("."):
                        if part:
                            refs.add(part.lower())
    elif suffix in _JS_TS_EXTENSIONS:
        for raw_ref in _JS_IMPORT_RE.findall(source):
            stem = Path(raw_ref).stem.lower()
            if stem and stem != "index":
                refs.add(stem)
    else:
        for use_mod, inc_path, imp_path in _GENERIC_INCLUDE_RE.findall(source):
            for candidate in (use_mod, inc_path, imp_path):
                if not candidate:
                    continue
                tail = candidate.replace("::", "/").replace(".", "/").rstrip("/")
                stem = Path(tail).stem.lower()
                if stem:
                    refs.add(stem)
    return refs


def _rank_files_with_pagerank(scanned_files: list[Any]) -> dict[Path, float]:
    """依跨檔 import/include 引用圖執行輕量 PageRank，找出核心被引用檔案。"""
    sample = scanned_files[:REPO_MAP_PAGERANK_MAX_FILES]
    n = len(sample)
    if n < 2:
        return {}

    stem_to_indices: dict[str, list[int]] = {}
    for idx, sf in enumerate(sample):
        stem = sf.path.stem.lower()
        if stem and stem not in ("__init__", "index", "mod"):
            stem_to_indices.setdefault(stem, []).append(idx)

    edges: list[set[int]] = [set() for _ in range(n)]
    has_edge = False
    for idx, sf in enumerate(sample):
        try:
            if sf.size > MAX_FILE_SEARCH_SIZE_BYTES:
                continue
            with sf.path.open("r", encoding="utf-8", errors="replace") as fh:
                head_text = fh.read(REPO_MAP_PAGERANK_HEAD_CHARS)
        except OSError:
            continue
        refs = _extract_import_refs(head_text, sf.path.suffix.lower())
        for ref in refs:
            for target_idx in stem_to_indices.get(ref, ()):
                if target_idx != idx:
                    edges[idx].add(target_idx)
                    has_edge = True

    if not has_edge:
        return {}

    d = REPO_MAP_PAGERANK_DAMPING
    scores = [1.0 / n] * n
    base = (1.0 - d) / n
    for _ in range(REPO_MAP_PAGERANK_ITERATIONS):
        next_scores = [base] * n
        dangling_sum = sum(scores[i] for i in range(n) if not edges[i])
        dangling_share = d * dangling_sum / n
        for i in range(n):
            next_scores[i] += dangling_share
        for src_idx, targets in enumerate(edges):
            if targets:
                share = d * scores[src_idx] / len(targets)
                for tgt_idx in targets:
                    next_scores[tgt_idx] += share
        scores = next_scores

    return {sample[idx].path: scores[idx] for idx in range(n)}


def _is_broad_non_project_root(root: Path, home_dir: Path | None) -> bool:
    """判斷目錄是否為磁碟根目錄或涵蓋使用者家目錄之廣域非專案根目錄。"""
    if root == root.parent:
        return True
    if home_dir is not None and home_dir.is_relative_to(root):
        return True
    return False


def _format_rel_path(file_path: Path, cwd: Path, root_paths: list[Path]) -> str:
    """優先回傳相對於 cwd 的路徑；若不在 cwd 下則回傳相對於所屬 root_dir 的路徑。"""
    if file_path.is_relative_to(cwd):
        return str(file_path.relative_to(cwd))
    for rp in root_paths:
        if rp.is_dir() and file_path.is_relative_to(rp):
            return str(file_path.relative_to(rp))
    return file_path.name


class RepoMapGenerator:
    """專案結構鳥瞰圖產生器，具備 SQLite 增量快取與動態 Token 預算控制。"""

    def __init__(self, db_path: Path | None = None):
        self._explicit_db_path: Path | None = db_path
        self._initialized_db_path: Path | None = None
        self._map_cache: dict[tuple[int, int, str, tuple[str, ...]], str] = {}
        self._lock = threading.RLock()
        if db_path is not None:
            self._ensure_db(db_path)

    @property
    def db_path(self) -> Path:
        if self._explicit_db_path is not None:
            return self._explicit_db_path
        db_dir = user_dir() / "db"
        db_dir.mkdir(parents=True, exist_ok=True)
        return db_dir / "repo_map_cache.db"

    @db_path.setter
    def db_path(self, value: Path | None) -> None:
        self._explicit_db_path = value
        self._initialized_db_path = None

    def _ensure_db(self, target_db: Path | None = None) -> Path:
        with self._lock:
            path = target_db if target_db is not None else self.db_path
            if self._initialized_db_path == path and path.is_file():
                return path
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with sqlite3.connect(path) as conn:
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS file_ast_cache (
                            path TEXT PRIMARY KEY,
                            mtime REAL,
                            skeleton TEXT,
                            mtime_ns INTEGER,
                            size INTEGER
                        )
                        """
                    )
                    cols = {row[1] for row in conn.execute("PRAGMA table_info(file_ast_cache)").fetchall()}
                    if "mtime_ns" not in cols:
                        conn.execute("ALTER TABLE file_ast_cache ADD COLUMN mtime_ns INTEGER")
                    if "size" not in cols:
                        conn.execute("ALTER TABLE file_ast_cache ADD COLUMN size INTEGER")
                    conn.commit()
                self._initialized_db_path = path
            except sqlite3.Error as e:
                log.warning("Repo Map 快取資料庫初始化異常: %s", e)
            return path

    def _init_db(self) -> None:
        self._ensure_db()

    @staticmethod
    def _prune_stale_in_conn(
        conn: sqlite3.Connection,
    ) -> tuple[int, list[tuple[str, float, str]]]:
        """於既有 SQLite 連線中清除磁碟已不存在之孤兒路徑，回傳 (刪除筆數, 有效列清單)。"""
        rows = conn.execute("SELECT path, mtime, skeleton FROM file_ast_cache").fetchall()
        stale_paths: list[tuple[str]] = []
        valid_rows: list[tuple[str, float, str]] = []
        for row in rows:
            if Path(row[0]).exists():
                valid_rows.append(row)
            else:
                stale_paths.append((row[0],))
        if stale_paths:
            conn.executemany("DELETE FROM file_ast_cache WHERE path = ?", stale_paths)
        return len(stale_paths), valid_rows

    @staticmethod
    def _load_and_prune_for_roots_in_conn(
        conn: sqlite3.Connection,
        root_paths: list[Path],
        scanned_path_set: set[str],
        *,
        allow_prune: bool,
    ) -> dict[str, tuple[float, str, int | None, int | None]]:
        """僅載入並清理本次 root_paths 範圍內的快取列，避免跨專案全表 Path.exists() 掃描。"""
        db_cache: dict[str, tuple[float, str, int | None, int | None]] = {}
        stale_paths: list[tuple[str]] = []
        seen_keys: set[str] = set()

        for rp in root_paths:
            if rp.is_dir():
                prefix = str(rp).rstrip("\\/") + os.sep
                upper = prefix[:-1] + chr(ord(os.sep) + 1)
                rows = conn.execute(
                    "SELECT path, mtime, skeleton, mtime_ns, size FROM file_ast_cache WHERE path >= ? AND path < ?",
                    (prefix, upper),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT path, mtime, skeleton, mtime_ns, size FROM file_ast_cache WHERE path = ?",
                    (str(rp),),
                ).fetchall()

            for p_str, mtime, skeleton, mtime_ns, size in rows:
                if p_str in seen_keys:
                    continue
                seen_keys.add(p_str)
                if p_str in scanned_path_set:
                    db_cache[p_str] = (
                        mtime,
                        skeleton,
                        int(mtime_ns) if mtime_ns is not None else None,
                        int(size) if size is not None else None,
                    )
                elif allow_prune:
                    try:
                        p_obj = Path(p_str)
                        if any(p_obj.is_relative_to(r) for r in root_paths):
                            stale_paths.append((p_str,))
                    except ValueError:
                        continue

        if stale_paths:
            conn.executemany("DELETE FROM file_ast_cache WHERE path = ?", stale_paths)
        return db_cache

    def _get_cached_or_parse(
        self,
        file_path: Path,
        conn: sqlite3.Connection,
        db_cache: dict[str, tuple[float, str, int | None, int | None]] | None = None,
        current_mtime: float | None = None,
        current_mtime_ns: int | None = None,
        current_size: int | None = None,
    ) -> str:
        str_path = str(file_path.resolve())
        if current_mtime is None or current_mtime_ns is None or current_size is None:
            try:
                st = file_path.stat()
                if current_mtime is None:
                    current_mtime = st.st_mtime
                if current_mtime_ns is None:
                    current_mtime_ns = st.st_mtime_ns
                if current_size is None:
                    current_size = st.st_size
            except OSError:
                return ""

        cached_row: tuple[float, str, int | None, int | None] | None = None
        if db_cache is not None and str_path in db_cache:
            cached_row = db_cache[str_path]
        else:
            cursor = conn.execute(
                "SELECT mtime, skeleton, mtime_ns, size FROM file_ast_cache WHERE path = ?",
                (str_path,),
            )
            row = cursor.fetchone()
            if row is not None:
                cached_row = (
                    row[0],
                    row[1],
                    int(row[2]) if row[2] is not None else None,
                    int(row[3]) if row[3] is not None else None,
                )

        if cached_row is not None:
            cached_mtime, cached_skeleton, cached_mtime_ns, cached_size = cached_row
            if cached_mtime_ns is not None and cached_size is not None:
                if cached_mtime_ns == current_mtime_ns and cached_size == current_size:
                    return cached_skeleton
            elif abs(cached_mtime - current_mtime) < 0.001:
                return cached_skeleton

        skeleton = extract_file_skeleton(file_path)
        conn.execute(
            "INSERT OR REPLACE INTO file_ast_cache (path, mtime, skeleton, mtime_ns, size) VALUES (?, ?, ?, ?, ?)",
            (str_path, current_mtime, skeleton, current_mtime_ns, current_size),
        )
        if db_cache is not None:
            db_cache[str_path] = (current_mtime, skeleton, current_mtime_ns, current_size)
        return skeleton

    def prune_stale_entries(self, *, vacuum: bool = False) -> int:
        """清除快取資料庫中已不存在於磁碟之孤兒路徑紀錄，回傳已刪除筆數。"""
        with self._lock:
            target_db = self.db_path
            if not target_db.is_file():
                return 0
            try:
                with sqlite3.connect(target_db) as conn:
                    deleted, _ = self._prune_stale_in_conn(conn)
                    if deleted == 0:
                        return 0
                    conn.commit()
                    if vacuum or deleted >= 100:
                        conn.execute("VACUUM")
                self._map_cache.clear()
                log.info("Repo Map 已清除 %d 筆孤兒快取紀錄", deleted)
                return deleted
            except sqlite3.Error as e:
                log.warning("Repo Map 孤兒快取清理失敗: %s", e)
                return 0

    @staticmethod
    def _collect_blocks_within_budget(
        file_mtimes: list[tuple[Path, float]],
        root_paths: list[Path],
        cwd: Path,
        budget_tokens: int,
        resolve_skeleton: Callable[[Path, float], str],
    ) -> str:
        """依排序後的檔案清單逐一解析並組裝至 Token 預算上限，超額即停止解析。"""
        selected_blocks: list[str] = []
        header = "## 專案核心結構鳥瞰圖 (Pocket Repo Map)\n以下為工作區核心模組與公開介面骨架（簽名摘要）：\n"
        current_tokens = estimate_tokens(header)

        for file_path, mtime in file_mtimes:
            skeleton = resolve_skeleton(file_path, mtime)
            if not skeleton.strip():
                continue
            rel_path = _format_rel_path(file_path, cwd, root_paths)
            block = f"{rel_path}:\n"
            for line in skeleton.splitlines():
                block += f"  {line}\n"

            block_tokens = estimate_tokens(block)
            if current_tokens + block_tokens > budget_tokens:
                # 超過預算則停止塞入與解析更多模組，保留頭部最具代表性之架構
                break
            selected_blocks.append(block)
            current_tokens += block_tokens

        if not selected_blocks:
            return ""
        return header + "\n".join(selected_blocks)

    def build_repo_map(self, root_dirs: list[Path | str], budget_tokens: int | None = None) -> str:
        """掃描目標目錄產生動態預算之 Repo Map Markdown 字串。"""
        if budget_tokens is None:
            cfg_budget = config.get("system.repo_map_budget")
            try:
                budget_tokens = int(cfg_budget) if cfg_budget is not None else DEFAULT_REPO_MAP_BUDGET
            except TypeError, ValueError:
                budget_tokens = DEFAULT_REPO_MAP_BUDGET

        if budget_tokens <= 0:
            return ""

        try:
            home_dir: Path | None = Path.home().resolve()
        except Exception:
            home_dir = None

        root_paths: list[Path] = []
        seen_roots: set[Path] = set()
        for r in root_dirs:
            try:
                rp = Path(r).resolve()
            except OSError:
                continue
            if not rp.exists() or rp in seen_roots:
                continue
            if rp.is_dir() and _is_broad_non_project_root(rp, home_dir):
                log.debug("略過廣域非專案根目錄之 Repo Map 掃描: %s", rp)
                continue
            seen_roots.add(rp)
            root_paths.append(rp)

        if not root_paths:
            return ""

        scanned_files, scan_truncated = iter_workspace_files(
            root_paths,
            [str(rp) for rp in root_paths],
            max_files=REPO_MAP_MAX_SCAN_FILES,
            extensions=_REPO_MAP_EXTENSIONS,
        )
        filtered_files = [sf for sf in scanned_files if sf.size <= MAX_FILE_SEARCH_SIZE_BYTES]
        if not filtered_files:
            return ""

        cwd = Path.cwd().resolve()
        state_fingerprint = hash(
            tuple(sorted((str(sf.path), sf.mtime_ns if sf.mtime_ns is not None else sf.mtime) for sf in filtered_files))
        )
        roots_key = tuple(str(rp) for rp in root_paths)
        cache_key = (state_fingerprint, budget_tokens, str(cwd), roots_key)
        with self._lock:
            if cache_key in self._map_cache:
                return self._map_cache[cache_key]

        pr_scores = _rank_files_with_pagerank(filtered_files)

        # 排序：跨檔 PageRank 核心檔案優先，同分時維持 __init__ 與核心目錄模組優先
        def file_rank(sf) -> tuple[float, int, str]:
            stem = sf.path.stem.lower()
            name_weight = 0 if stem in ("__init__", "base", "main", "core", "index") else 1
            score = round(pr_scores.get(sf.path, 0.0), 6)
            return (-score, name_weight, str(sf.path))

        filtered_files.sort(key=file_rank)
        file_mtimes: list[tuple[Path, float]] = [(sf.path, sf.mtime) for sf in filtered_files]
        sf_stats: dict[Path, tuple[int | None, int]] = {sf.path: (sf.mtime_ns, sf.size) for sf in filtered_files}
        scanned_path_set = {str(sf.path) for sf in scanned_files}

        with self._lock:
            if cache_key in self._map_cache:
                return self._map_cache[cache_key]

            result_map = ""

            try:
                target_db = self._ensure_db()
                with sqlite3.connect(target_db) as conn:
                    db_cache = self._load_and_prune_for_roots_in_conn(
                        conn,
                        root_paths,
                        scanned_path_set,
                        allow_prune=not scan_truncated,
                    )
                    result_map = self._collect_blocks_within_budget(
                        file_mtimes,
                        root_paths,
                        cwd,
                        budget_tokens,
                        lambda f, mt: self._get_cached_or_parse(
                            f,
                            conn,
                            db_cache=db_cache,
                            current_mtime=mt,
                            current_mtime_ns=sf_stats[f][0],
                            current_size=sf_stats[f][1],
                        ),
                    )
                    conn.commit()
            except sqlite3.Error as e:
                log.warning("Repo Map 快取存取失敗，使用即時解析: %s", e)
                result_map = self._collect_blocks_within_budget(
                    file_mtimes,
                    root_paths,
                    cwd,
                    budget_tokens,
                    lambda f, _mt: extract_file_skeleton(f),
                )

            if not result_map:
                return ""

            if len(self._map_cache) >= REPO_MAP_MEMORY_CACHE_MAX_ENTRIES:
                self._map_cache.pop(next(iter(self._map_cache)))
            self._map_cache[cache_key] = result_map
            return result_map


# 全域單例
default_repo_map = RepoMapGenerator()
