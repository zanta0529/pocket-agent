"""統一工作區多關鍵字相關度檢索模組（共用 WorkspaceSearchIndex 單一索引引擎）。"""

import logging
import re
from pathlib import Path
from typing import Any

from pocket_agent.core.cancellation import check_cancelled
from pocket_agent.system.constants import (
    DEFAULT_RAG_TOP_K,
    MAX_FILE_SEARCH_SIZE_BYTES,
    MAX_RAG_TOP_K,
    RAG_SNIPPET_MAX_CHARS,
    RAG_SNIPPET_MAX_LINES,
    SEARCH_FTS_THRESHOLD_FILES,
)
from pocket_agent.system.i18n import t
from pocket_agent.tools.fs_search import (
    iter_workspace_files,
    read_text_file_for_index,
    read_text_file_safe,
    resolve_workspace_roots,
)
from pocket_agent.tools.fs_security import wrap_external_content
from pocket_agent.tools.search_index import ScannedFile, SearchCandidateIndex, default_search_index

log = logging.getLogger("pocket-agent")

_TERM_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+")
_DEFAULT_READ_TEXT_FILE_SAFE = read_text_file_safe


def _resolve_workspace_roots(workspace_dirs: list[str] | None) -> list[Path]:
    return resolve_workspace_roots(workspace_dirs)


def _extract_query_terms(query: str) -> list[str]:
    """抽取中英文檢索詞彙並依大小寫不敏感去重，保留原始順序。"""
    terms: list[str] = []
    seen: set[str] = set()
    for match in _TERM_RE.finditer(query):
        tok = match.group(0)
        low = tok.lower()
        if low not in seen:
            seen.add(low)
            terms.append(tok)
    return terms


def _select_rag_candidates(
    scanned_files: list[ScannedFile],
    roots: list[Path],
    terms: list[str],
    lower_terms: list[str],
    *,
    allow_disk_index: bool,
    index: SearchCandidateIndex,
    allow_prune: bool = True,
) -> list[ScannedFile]:
    """依門檻選擇直接掃描或 FTS5 預篩；啟用索引時一併保留僅路徑命中的檔案。"""
    if not allow_disk_index or len(scanned_files) <= SEARCH_FTS_THRESHOLD_FILES or any(len(term) < 3 for term in terms):
        return scanned_files
    index_reader = (
        read_text_file_for_index if read_text_file_safe is _DEFAULT_READ_TEXT_FILE_SAFE else read_text_file_safe
    )
    fts_candidates = index.sync_and_query_terms(
        scanned_files,
        roots,
        terms,
        index_reader,
        allow_prune=allow_prune,
    )
    if fts_candidates is None:
        return scanned_files
    fts_paths = {sf.path for sf in fts_candidates}
    return [
        sf for sf in scanned_files if sf.path in fts_paths or any(lt in sf.display_path.lower() for lt in lower_terms)
    ]


def _format_snippet_line(line_no: int, raw_line: str, highlight_re: re.Pattern[str]) -> str:
    """將單行命中文字加上 >>><<< 標記並裁切至安全長度。"""
    clean = raw_line.strip()
    if len(clean) > RAG_SNIPPET_MAX_CHARS:
        m = highlight_re.search(clean)
        if m is not None:
            half = RAG_SNIPPET_MAX_CHARS // 2
            start = max(0, m.start() - half)
            end = min(len(clean), start + RAG_SNIPPET_MAX_CHARS)
            if end - start < RAG_SNIPPET_MAX_CHARS:
                start = max(0, end - RAG_SNIPPET_MAX_CHARS)
            prefix = "..." if start > 0 else ""
            suffix = "..." if end < len(clean) else ""
            clean = prefix + clean[start:end] + suffix
        else:
            clean = clean[:RAG_SNIPPET_MAX_CHARS] + "..."
    highlighted = highlight_re.sub(lambda match: f">>>{match.group(0)}<<<", clean)
    return f"L{line_no}: {highlighted}"


def _fast_display_path(sf: ScannedFile, cwd: Path | None, home: Path | None) -> str:
    """複用已正規化的 sf.path 產生顯示路徑，避免每檔重複呼叫 Path.resolve()。"""
    path = sf.path
    if path.is_absolute():
        if cwd is not None:
            try:
                return path.relative_to(cwd).as_posix()
            except ValueError:
                pass
        if home is not None:
            try:
                return f"~/{path.relative_to(home).as_posix()}"
            except ValueError:
                pass
    return path.as_posix() or sf.display_path


def _score_file(sf: ScannedFile, text: str, lower_terms: list[str]) -> float | None:
    """以單次 count() 掃描計算檔案多關鍵字相關度分數，未命中回傳 None。"""
    text_lower = text.lower()
    name_lower = sf.display_path.lower()

    matched_distinct = 0
    freq_score = 0.0
    name_bonus = 0.0
    for lt in lower_terms:
        cnt = text_lower.count(lt)
        in_name = lt in name_lower
        if cnt > 0 or in_name:
            matched_distinct += 1
            if cnt > 0:
                freq_score += min(cnt, 20) * 2.0
            if in_name:
                name_bonus += 15.0

    if matched_distinct == 0:
        return None
    return matched_distinct * 100.0 + freq_score + name_bonus


def _build_snippet(
    sf: ScannedFile,
    text: str,
    lower_terms: list[str],
    highlight_re: re.Pattern[str],
) -> str:
    """預先計算各行命中關鍵字集合並貪婪挑選最具覆蓋度之精簡摘要片段。"""
    lines = text.splitlines()
    line_hits: list[tuple[int, str, frozenset[str]]] = []
    for idx, line in enumerate(lines):
        if not line.strip():
            continue
        low_line = line.lower()
        hits = frozenset(lt for lt in lower_terms if lt in low_line)
        if hits:
            line_hits.append((idx, line, hits))

    picked: list[tuple[int, str]] = []
    picked_indices: set[int] = set()
    covered_terms: set[str] = set()

    for _ in range(RAG_SNIPPET_MAX_LINES):
        best_item: tuple[int, str, frozenset[str]] | None = None
        best_line_score = (0, 0)
        for item in line_hits:
            idx, _line, hits = item
            if idx in picked_indices:
                continue
            new_hits = sum(1 for lt in hits if lt not in covered_terms)
            line_score = (new_hits, len(hits))
            if line_score > best_line_score:
                best_line_score = line_score
                best_item = item
        if best_item is None:
            break
        b_idx, b_line, b_hits = best_item
        picked_indices.add(b_idx)
        picked.append((b_idx + 1, b_line))
        covered_terms.update(b_hits)

    if picked:
        picked.sort(key=lambda item: item[0])
        return "\n".join(_format_snippet_line(ln, txt, highlight_re) for ln, txt in picked)
    first_line = next(((i + 1, ln) for i, ln in enumerate(lines) if ln.strip()), None)
    return _format_snippet_line(first_line[0], first_line[1], highlight_re) if first_line else sf.display_path


def sync_codebase_index(workspace_dirs: list[str] | None = None) -> None:
    """將 workspace 中的純文字檔同步至統一 SQLite FTS5 Trigram 索引。"""
    roots = _resolve_workspace_roots(workspace_dirs)
    scanned_files, scan_truncated = iter_workspace_files(roots, workspace_dirs)
    index_reader = (
        read_text_file_for_index if read_text_file_safe is _DEFAULT_READ_TEXT_FILE_SAFE else read_text_file_safe
    )
    default_search_index.sync_workspace(
        scanned_files,
        roots,
        index_reader,
        allow_prune=not scan_truncated,
    )


def sync_index_if_needed(workspace_dirs: list[str] | None = None) -> None:
    """增量同步工作區索引（內部自動比對 mtime/size 略過未變更檔案）。"""
    sync_codebase_index(workspace_dirs)


def _resolve_top_k(raw_top_k: Any) -> int:
    if raw_top_k is None:
        return DEFAULT_RAG_TOP_K
    try:
        val = int(raw_top_k)
    except TypeError, ValueError:
        return DEFAULT_RAG_TOP_K
    if val <= 0:
        return DEFAULT_RAG_TOP_K
    return max(1, min(val, MAX_RAG_TOP_K))


def call_indexed_search(
    args: dict[str, Any],
    workspace_dirs: list[str] | None = None,
    *,
    allow_disk_index: bool = True,
    search_index: SearchCandidateIndex | None = None,
) -> str:
    """提供給 Agent 使用之多關鍵字相關度檢索工具（統一共用 WorkspaceSearchIndex）。"""
    query = str(args.get("query") or "").strip()
    if not query:
        return f"[ERROR] {t('rag_tool.missing_query')}"

    terms = _extract_query_terms(query)
    if not terms:
        return f"[ERROR] {t('rag_tool.invalid_keywords')}"

    top_k = _resolve_top_k(args.get("top_k"))
    roots = _resolve_workspace_roots(workspace_dirs)
    scanned_files, scan_truncated = iter_workspace_files(roots, workspace_dirs)
    if not scanned_files:
        return t("rag_tool.no_results", query=query)

    lower_terms = [term.lower() for term in terms]
    active_index = search_index if search_index is not None else default_search_index
    candidates = _select_rag_candidates(
        scanned_files,
        roots,
        terms,
        lower_terms,
        allow_disk_index=allow_disk_index,
        index=active_index,
        allow_prune=not scan_truncated,
    )

    try:
        cwd: Path | None = Path.cwd().resolve()
    except OSError, RuntimeError:
        cwd = None
    try:
        home: Path | None = Path.home().resolve()
    except OSError, RuntimeError:
        home = None

    scored_hits: list[tuple[float, str, ScannedFile]] = []
    for sf in candidates:
        check_cancelled()
        if sf.size > MAX_FILE_SEARCH_SIZE_BYTES:
            continue
        text, _enc = read_text_file_safe(sf.path)
        if text is None:
            continue
        score = _score_file(sf, text, lower_terms)
        if score is None:
            continue
        display_path = _fast_display_path(sf, cwd, home)
        scored_hits.append((score, display_path, sf))

    if not scored_hits:
        return t("rag_tool.no_results", query=query)

    scored_hits.sort(key=lambda item: (-item[0], len(item[1]), item[1]))
    highlight_pattern = "|".join(re.escape(term) for term in sorted(terms, key=len, reverse=True))
    highlight_re = re.compile(highlight_pattern, re.IGNORECASE)

    results: list[str] = []
    for _score, display_path, sf in scored_hits:
        if len(results) >= top_k:
            break
        check_cancelled()
        text, _enc = read_text_file_safe(sf.path)
        if text is None:
            continue
        snippet = _build_snippet(sf, text, lower_terms, highlight_re)
        results.append(t("rag_tool.result_item", path=display_path, snippet=snippet))

    if not results:
        return t("rag_tool.no_results", query=query)

    inner = f"{t('rag_tool.result_header')}\n" + "-" * 40 + "\n" + "\n".join(results)
    return wrap_external_content(inner)


INDEXED_SEARCH_TOOL = {
    "type": "function",
    "name": "indexed_search",
    "description": (
        "Multi-keyword ranked search across workspace text files. Useful when you remember several "
        "unrelated concepts, identifiers, or terms and want relevance-ranked snippets rather than "
        "an exact substring match. Shares the unified local incremental FTS5 index with `search_files`."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "The concept, keywords, or function names to search for."},
            "top_k": {"type": "integer", "description": "Number of top results to return (default 5, max 10)."},
        },
        "required": ["query"],
    },
    "_is_safe_read": True,
}

RAG_TOOLS = [INDEXED_SEARCH_TOOL]


def is_rag_tool(name: str) -> bool:
    return any(tool["name"] == name for tool in RAG_TOOLS)
