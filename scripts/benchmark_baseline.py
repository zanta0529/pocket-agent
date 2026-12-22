#!/usr/bin/env python3
"""PocketAgent Phase 0 離線基準量測腳本（純標準庫、完全暫存隔離）。

用途：建立 B01～B08 的本機效能與程式碼規模基線，支援以 JSON 快照保存及 --compare 前後比對。
安全邊界：絕不讀取或修改 ~/.pocket-agent/、真實 .env、Token 或私人會話。
"""

from __future__ import annotations

import argparse
import ast
import cProfile
import io
import json
import os
import platform
import pstats
import sqlite3
import subprocess
import sys
import tempfile
import time
import tokenize
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"

MODE_DEFAULTS: dict[str, dict[str, int]] = {
    "quick": {
        "files": 1_000,
        "repeats": 10,
        "warmup": 2,
        "other_proj_files": 300,
        "import_repeats": 3,
    },
    "full": {
        "files": 10_000,
        "repeats": 30,
        "warmup": 5,
        "other_proj_files": 1_500,
        "import_repeats": 5,
    },
}

ALL_BENCH_IDS = ("B01", "B02", "B03", "B04", "B05", "B06", "B07", "B08")
SPECIAL_TARGET_COUNT = 8
RARE_HIT_COUNT = 5


@dataclass(frozen=True)
class BenchConfig:
    """單次基準執行參數。"""

    mode: str
    files: int
    repeats: int
    warmup: int
    other_proj_files: int
    import_repeats: int
    selected: frozenset[str]


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * pct
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _run_timed(fn: Callable[[], Any], *, warmup: int, repeats: int) -> dict[str, float]:
    """量測函式壁鐘耗時（毫秒），回傳 p50 / p95 / min / max。"""
    for _ in range(max(0, warmup)):
        fn()
    samples_ms: list[float] = []
    for _ in range(max(1, repeats)):
        t0 = time.perf_counter_ns()
        fn()
        elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
        samples_ms.append(elapsed_ms)
    samples_ms.sort()
    return {
        "p50_ms": round(_percentile(samples_ms, 0.50), 3),
        "p95_ms": round(_percentile(samples_ms, 0.95), 3),
        "min_ms": round(samples_ms[0], 3),
        "max_ms": round(samples_ms[-1], 3),
    }


def _read_git_head_sha() -> str:
    """直接讀取 .git/HEAD（不呼叫 git.exe）取得目前 Commit SHA。"""
    head_file = REPO_ROOT / ".git" / "HEAD"
    try:
        content = head_file.read_text(encoding="utf-8").strip()
        if not content.startswith("ref:"):
            return content[:12] if content else "unknown"
        ref_rel = content.split(":", 1)[1].strip()
        ref_file = REPO_ROOT / ".git" / ref_rel
        if ref_file.is_file():
            return ref_file.read_text(encoding="utf-8").strip()[:12]
        packed = REPO_ROOT / ".git" / "packed-refs"
        if packed.is_file():
            for line in packed.read_text(encoding="utf-8").splitlines():
                if line.endswith(ref_rel):
                    return line.split()[0][:12]
    except OSError:
        pass
    return "unknown"


def _check_fts5_trigram() -> bool:
    """測試目前 SQLite 是否支援 FTS5 Trigram tokenizer。"""
    try:
        with sqlite3.connect(":memory:") as conn:
            conn.execute("CREATE VIRTUAL TABLE _t USING fts5(c, tokenize='trigram')")
            return True
    except sqlite3.Error:
        return False


def _collect_env_info() -> dict[str, Any]:
    return {
        "commit_sha": _read_git_head_sha(),
        "python_version": platform.python_version(),
        "sqlite_version": sqlite3.sqlite_version,
        "fts5_trigram": _check_fts5_trigram(),
        "os": platform.platform(),
        "processor": platform.processor() or "unknown",
        "cpu_count": os.cpu_count() or 0,
    }


def _create_synthetic_workspace(ws_root: Path, num_files: int) -> tuple[list[Path], list[Path]]:
    """建立合成工作區（含巢狀目錄、.gitignore、被忽略檔、特殊目標檔與稀有關鍵字）。"""
    ws_root.mkdir(parents=True, exist_ok=True)
    (ws_root / ".gitignore").write_text("ignored_gen/\n*.bak\n", encoding="utf-8")

    ignored_dir = ws_root / "ignored_gen"
    ignored_dir.mkdir(exist_ok=True)
    for idx in range(min(20, max(2, num_files // 50))):
        (ignored_dir / f"skip_{idx}.py").write_text("COMMON_SHARED_KEYWORD = True\n", encoding="utf-8")
    (ws_root / "legacy.bak").write_text("COMMON_SHARED_KEYWORD = True\n", encoding="utf-8")

    pycache = ws_root / "__pycache__"
    pycache.mkdir(exist_ok=True)
    (pycache / "cached.pyc").write_bytes(b"\x00\x01\x02")

    py_files: list[Path] = []
    special_files: list[Path] = []
    for idx in range(num_files):
        pkg = f"pkg_{idx % 20:02d}"
        sub = f"sub_{(idx // 20) % 10:02d}"
        folder = ws_root / pkg / sub
        folder.mkdir(parents=True, exist_ok=True)

        if idx < SPECIAL_TARGET_COUNT:
            fpath = folder / f"target_special_{idx:02d}.py"
            body = (
                f'"""Target module {idx}."""\n'
                f"from pkg_00.sub_00 import mod_0000\n\n"
                f"UNIQUE_NEEDLE_TOKEN = {idx}\n"
                f"COMMON_SHARED_KEYWORD = True\n"
                f"def target_handler_{idx}(value: int) -> int:\n"
                f"    return value + {idx}\n"
            )
            special_files.append(fpath)
        else:
            fpath = folder / f"mod_{idx:04d}.py"
            has_common = (idx % 5) != 0
            common_line = "COMMON_SHARED_KEYWORD = True\n" if has_common else ""
            is_rare = SPECIAL_TARGET_COUNT <= idx < SPECIAL_TARGET_COUNT + RARE_HIT_COUNT
            rare_line = "RARE_TARGET_SYMBOL = 'hit'\n" if is_rare else ""
            body = (
                f'"""Synthetic module {idx}."""\n'
                f"import os\n"
                f"{common_line}{rare_line}"
                f"def compute_{idx:04d}(x: int) -> int:\n"
                f"    return x * 2 + {idx}\n"
            )
        fpath.write_text(body, encoding="utf-8")
        py_files.append(fpath)
    return py_files, special_files


def _bench_b01_walk(ws_root: Path, cfg: BenchConfig) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """B01：量測共用檔案走訪 iter_workspace_files() 與 cProfile 熱點。"""
    from pocket_agent.tools.fs_search import iter_workspace_files

    last_count = 0

    def _run() -> None:
        nonlocal last_count
        scanned, _ = iter_workspace_files([ws_root], [str(ws_root)])
        last_count = len(scanned)

    stats = _run_timed(_run, warmup=cfg.warmup, repeats=cfg.repeats)
    stats["note"] = f"files={last_count}"

    profiler = cProfile.Profile()
    profiler.enable()
    iter_workspace_files([ws_root], [str(ws_root)])
    profiler.disable()

    buf = io.StringIO()
    ps = pstats.Stats(profiler, stream=buf).sort_stats("cumtime")
    top_funcs: list[dict[str, Any]] = []
    for func_key, val in sorted(ps.stats.items(), key=lambda kv: kv[1][3], reverse=True)[:6]:
        filename, lineno, func_name = func_key
        cc, _nc, tt, ct, _callers = val
        top_funcs.append(
            {
                "func": f"{Path(filename).name}:{lineno} ({func_name})",
                "calls": cc,
                "tottime_ms": round(tt * 1000.0, 3),
                "cumtime_ms": round(ct * 1000.0, 3),
            }
        )
    return stats, top_funcs


def _bench_b02_fts5(
    ws_root: Path,
    py_files: list[Path],
    tmp_dir: Path,
    cfg: BenchConfig,
) -> tuple[dict[str, dict[str, Any]], str, Any]:
    """B02：量測 FTS5 索引冷建、查詢計畫、0% 異動暖查與 1%／10% 異動更新。"""
    from pocket_agent.tools.fs_search import iter_workspace_files, read_text_file_safe
    from pocket_agent.tools.search_index import WorkspaceSearchIndex

    db_path = tmp_dir / "b02_search_index.db"
    idx = WorkspaceSearchIndex(db_path=db_path)
    roots = [ws_root]
    scanned, _ = iter_workspace_files(roots, [str(ws_root)])

    # 冷建立（單次完整同步）
    t0 = time.perf_counter_ns()
    idx.sync_and_query_candidates(
        scanned,
        roots,
        "UNIQUE_NEEDLE_TOKEN",
        read_text_file_safe,
        sync_budget_sec=60.0,
    )
    cold_ms = round((time.perf_counter_ns() - t0) / 1_000_000.0, 3)

    indexed_complete = 0
    eqp_text = "unavailable"
    try:
        with sqlite3.connect(db_path) as conn:
            indexed_complete = int(
                conn.execute("SELECT COUNT(*) FROM file_meta WHERE is_text = 1 AND indexed_complete = 1").fetchone()[0]
            )
            plan_rows = conn.execute(
                "EXPLAIN QUERY PLAN DELETE FROM file_content_fts WHERE path = ?",
                (str(py_files[0].resolve()),),
            ).fetchall()
            eqp_text = "; ".join(str(r[-1]) for r in plan_rows) if plan_rows else "(empty)"
    except sqlite3.Error as exc:
        eqp_text = f"error: {exc}"

    results: dict[str, dict[str, Any]] = {
        "B02_cold_build": {
            "p50_ms": cold_ms,
            "p95_ms": cold_ms,
            "min_ms": cold_ms,
            "max_ms": cold_ms,
            "note": f"indexed_complete={indexed_complete}/{len(scanned)}",
        }
    }

    # 0% 異動暖查
    def _warm_noop() -> None:
        idx.sync_and_query_candidates(
            scanned,
            roots,
            "UNIQUE_NEEDLE_TOKEN",
            read_text_file_safe,
            sync_budget_sec=60.0,
        )

    warm_stats = _run_timed(_warm_noop, warmup=cfg.warmup, repeats=cfg.repeats)
    warm_stats["note"] = "0% modified (measures last_seen writes)"
    results["B02_warm_noop"] = warm_stats

    # 局部 1% / 10% 異動
    update_repeats = max(3, min(cfg.repeats, 5))
    for pct, label in ((1, "B02_update_1pct"), (10, "B02_update_10pct")):
        count = max(1, (len(py_files) * pct) // 100)
        targets = py_files[-count:]
        step = 0

        def _mutate_and_sync() -> None:
            nonlocal step
            step += 1
            for fp in targets:
                st = fp.stat()
                fp.write_text(
                    f"MODIFIED_REV_{step} = True\nCOMMON_SHARED_KEYWORD = True\n",
                    encoding="utf-8",
                )
                new_ns = st.st_mtime_ns + 10_000_000
                os.utime(fp, ns=(new_ns, new_ns))
            fresh, _ = iter_workspace_files(roots, [str(ws_root)])
            idx.sync_and_query_candidates(
                fresh,
                roots,
                f"MODIFIED_REV_{step}",
                read_text_file_safe,
                sync_budget_sec=60.0,
            )

        up_stats = _run_timed(_mutate_and_sync, warmup=0, repeats=update_repeats)
        up_stats["note"] = f"modified={count} files"
        results[label] = up_stats

    return results, eqp_text, idx


def _bench_b03_file_pattern(
    ws_root: Path,
    tmp_dir: Path,
    warm_idx: Any,
    cfg: BenchConfig,
) -> dict[str, dict[str, Any]]:
    """B03：量測大型工作區中指定精準 file_pattern（僅命中 8 檔）的 search_files 耗時。"""
    from pocket_agent.tools.fs_search import search_files_in_targets
    from pocket_agent.tools.search_index import WorkspaceSearchIndex

    args = {"query": "UNIQUE_NEEDLE_TOKEN", "file_pattern": "target_special_*.py"}
    out: dict[str, dict[str, Any]] = {}

    if warm_idx is not None:
        warm_stats = _run_timed(
            lambda: search_files_in_targets(
                [ws_root],
                args,
                [str(ws_root)],
                search_index=warm_idx,
                fts_threshold=300,
            ),
            warmup=cfg.warmup,
            repeats=cfg.repeats,
        )
        warm_stats["note"] = f"pattern hits={SPECIAL_TARGET_COUNT}, warm FTS"
        out["B03_pattern_warm_fts"] = warm_stats

    cold_db = tmp_dir / "b03_cold_search.db"

    def _run_cold() -> None:
        if cold_db.exists():
            try:
                cold_db.unlink()
            except OSError:
                pass
        cold_idx = WorkspaceSearchIndex(db_path=cold_db)
        search_files_in_targets(
            [ws_root],
            args,
            [str(ws_root)],
            search_index=cold_idx,
            fts_threshold=300,
        )

    cold_stats = _run_timed(_run_cold, warmup=0, repeats=1)
    cold_stats["note"] = f"pattern hits={SPECIAL_TARGET_COUNT}, cold FTS"
    out["B03_pattern_cold_fts"] = cold_stats
    return out


def _bench_b04_rag(
    ws_root: Path,
    tmp_dir: Path,
    warm_idx: Any,
    cfg: BenchConfig,
) -> dict[str, dict[str, Any]]:
    """B04：量測 RAG 高命中／低命中耗時，並計數讀檔與建立摘要次數。"""
    from pocket_agent.tools import rag
    from pocket_agent.tools.fs_search import iter_workspace_files, read_text_file_safe
    from pocket_agent.tools.search_index import WorkspaceSearchIndex

    active_idx = warm_idx
    if active_idx is None:
        active_idx = WorkspaceSearchIndex(db_path=tmp_dir / "b04_search_index.db")
        scanned, _ = iter_workspace_files([ws_root], [str(ws_root)])
        active_idx.sync_and_query_candidates(
            scanned,
            [ws_root],
            "COMMON_SHARED_KEYWORD",
            read_text_file_safe,
            sync_budget_sec=60.0,
        )

    orig_read = rag.read_text_file_safe
    snippet_attr = "_build_snippet" if hasattr(rag, "_build_snippet") else "_score_and_build_snippet"
    orig_score = getattr(rag, snippet_attr, None)
    read_calls = 0
    snippet_calls = 0

    def _counting_read(path: Path) -> tuple[str | None, str | None]:
        nonlocal read_calls
        read_calls += 1
        return orig_read(path)

    def _counting_score(*args: Any, **kwargs: Any) -> Any:
        nonlocal snippet_calls
        snippet_calls += 1
        return orig_score(*args, **kwargs) if orig_score is not None else None

    out: dict[str, dict[str, Any]] = {}
    scenarios = (
        ("B04_high_hit_direct", "COMMON_SHARED_KEYWORD", False),
        ("B04_high_hit_fts", "COMMON_SHARED_KEYWORD", True),
        ("B04_low_hit_fts", "RARE_TARGET_SYMBOL", True),
    )

    try:
        rag.read_text_file_safe = _counting_read
        if orig_score is not None:
            setattr(rag, snippet_attr, _counting_score)

        for label, query, allow_disk in scenarios:
            last_reads = 0
            last_snippets = 0

            def _run_once() -> None:
                nonlocal read_calls, snippet_calls, last_reads, last_snippets
                read_calls = 0
                snippet_calls = 0
                rag.call_indexed_search(
                    {"query": query, "top_k": 5},
                    workspace_dirs=[str(ws_root)],
                    allow_disk_index=allow_disk,
                    search_index=active_idx,
                )
                last_reads = read_calls
                last_snippets = snippet_calls

            stats = _run_timed(_run_once, warmup=min(2, cfg.warmup), repeats=max(3, min(cfg.repeats, 10)))
            stats["note"] = f"reads={last_reads}, snippets={last_snippets}"
            out[label] = stats
    finally:
        rag.read_text_file_safe = orig_read
        if orig_score is not None:
            setattr(rag, snippet_attr, orig_score)
    return out


def _bench_b05_repo_map(
    ws_root: Path,
    py_files: list[Path],
    tmp_dir: Path,
    cfg: BenchConfig,
) -> dict[str, dict[str, Any]]:
    """B05：量測 Repo Map 快取命中與單檔異動未命中（含他專案歷史快取列）。"""
    from pocket_agent.tools.repo_map import RepoMapGenerator

    other_proj = tmp_dir / "other_proj"
    other_proj.mkdir(parents=True, exist_ok=True)
    seed_rows: list[tuple[str, float, str]] = []
    for idx in range(cfg.other_proj_files):
        op = other_proj / f"hist_{idx:04d}.py"
        op.write_text(f"def h_{idx}(): pass\n", encoding="utf-8")
        seed_rows.append((str(op.resolve()), op.stat().st_mtime, f"def h_{idx}(): ..."))

    db_path = tmp_dir / "b05_repo_map_cache.db"
    gen = RepoMapGenerator(db_path=db_path)
    with sqlite3.connect(db_path) as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO file_ast_cache (path, mtime, skeleton) VALUES (?, ?, ?)",
            seed_rows,
        )
        conn.commit()

    # 暖機 _map_cache
    gen.build_repo_map([ws_root], budget_tokens=1024)

    hit_stats = _run_timed(
        lambda: gen.build_repo_map([ws_root], budget_tokens=1024),
        warmup=cfg.warmup,
        repeats=cfg.repeats,
    )
    hit_stats["note"] = f"other_proj_rows={cfg.other_proj_files}"

    touch_target = py_files[0]

    def _miss_once() -> None:
        st = touch_target.stat()
        new_ns = st.st_mtime_ns + 5_000_000
        os.utime(touch_target, ns=(new_ns, new_ns))
        gen.build_repo_map([ws_root], budget_tokens=1024)

    miss_stats = _run_timed(_miss_once, warmup=min(1, cfg.warmup), repeats=max(3, min(cfg.repeats, 10)))
    miss_stats["note"] = f"1-file mtime bump, other_proj_rows={cfg.other_proj_files}"
    return {
        "B05_cache_hit": hit_stats,
        "B05_cache_miss_1file": miss_stats,
    }


def _bench_b06_context(cfg: BenchConfig) -> dict[str, dict[str, Any]]:
    """B06：量測一般輪次 estimate_items() 與超限救援 Pass B／Pass C 呼叫次數。"""
    from pocket_agent.core.context_budget import ContextBudget
    from pocket_agent.core.context_pipeline import ContextPipeline

    tools = [
        {
            "type": "function",
            "name": f"mock_tool_{idx:02d}",
            "description": f"Synthetic tool schema {idx} for token estimation baseline.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Target file path."},
                    "query": {"type": "string", "description": "Search keyword or pattern."},
                    "limit": {"type": "integer", "description": "Result count limit."},
                },
                "required": ["path"],
            },
        }
        for idx in range(50)
    ]
    normal_items = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"Message {i} " * 40} for i in range(40)]
    instructions = "System instruction baseline text. " * 30
    normal_budget = ContextBudget(window=128_000, reserve_output=4_096, safety_margin=1_024)

    norm_stats = _run_timed(
        lambda: normal_budget.estimate_items(normal_items, instructions, tools),
        warmup=cfg.warmup,
        repeats=cfg.repeats,
    )
    norm_stats["note"] = "tools=50, messages=40"

    rescue_budget = ContextBudget(window=8_000, reserve_output=0, safety_margin=0)
    pipeline = ContextPipeline(rescue_budget, engine=None)  # type: ignore[arg-type]
    rescue_items = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"Long content {i} " * 600} for i in range(30)
    ]
    rescue_items.append({"role": "user", "content": "Final question"})
    initial_tokens = rescue_budget.estimate_items(rescue_items, "", tools)

    orig_estimate = rescue_budget.estimate_items
    call_count = 0

    def _counting_estimate(*args: Any, **kwargs: Any) -> int:
        nonlocal call_count
        call_count += 1
        return orig_estimate(*args, **kwargs)

    last_calls = 0
    try:
        rescue_budget.estimate_items = _counting_estimate  # type: ignore[method-assign]

        def _run_rescue() -> None:
            nonlocal call_count, last_calls
            call_count = 0
            pipeline._rescue_over_budget(list(rescue_items), "", tools, initial_tokens)
            last_calls = call_count

        rescue_stats = _run_timed(_run_rescue, warmup=min(1, cfg.warmup), repeats=max(3, min(cfg.repeats, 10)))
        rescue_stats["note"] = f"estimate_items_calls={last_calls}"
    finally:
        rescue_budget.estimate_items = orig_estimate  # type: ignore[method-assign]

    return {
        "B06_normal_estimate": norm_stats,
        "B06_rescue_pass_bc": rescue_stats,
    }


def _parse_importtime_top(stderr_text: str, limit: int = 10) -> list[dict[str, Any]]:
    """解析 Python -X importtime 輸出，取累積耗時前 N 個模組。"""
    entries: list[tuple[float, float, str]] = []
    for line in stderr_text.splitlines():
        if not line.startswith("import time:"):
            continue
        payload = line.removeprefix("import time:").strip()
        parts = [p.strip() for p in payload.split("|")]
        if len(parts) != 3:
            continue
        try:
            self_us = float(parts[0])
            cum_us = float(parts[1])
        except ValueError:
            continue
        mod_name = parts[2].strip()
        if mod_name in ("self [us]", "cumulative"):
            continue
        entries.append((cum_us / 1000.0, self_us / 1000.0, mod_name))
    entries.sort(key=lambda item: item[0], reverse=True)
    return [{"module": mod, "cum_ms": round(cum, 3), "self_ms": round(slf, 3)} for cum, slf, mod in entries[:limit]]


def _bench_b07_startup(tmp_dir: Path, cfg: BenchConfig) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """B07：以子行程量測 pocket_agent.main 與 pocket_agent.frontend 啟動匯入耗時。"""
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{existing_pp}" if existing_pp else str(SRC_DIR)
    env["POCKET_AGENT_USER_DIR"] = str(tmp_dir / "b07_user_dir")

    results: dict[str, dict[str, Any]] = {}
    slowest_imports: list[dict[str, Any]] = []
    for label, stmt in (
        ("B07_import_main", "import pocket_agent.main"),
        ("B07_import_frontend", "import pocket_agent.frontend"),
    ):
        samples: list[float] = []
        last_stderr = ""
        for _ in range(max(1, cfg.import_repeats)):
            t0 = time.perf_counter_ns()
            proc = subprocess.run(
                [sys.executable, "-X", "importtime", "-c", stmt],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=60,
                check=False,
            )
            samples.append((time.perf_counter_ns() - t0) / 1_000_000.0)
            last_stderr = proc.stderr
        samples.sort()
        results[label] = {
            "p50_ms": round(_percentile(samples, 0.50), 3),
            "p95_ms": round(_percentile(samples, 0.95), 3),
            "min_ms": round(samples[0], 3),
            "max_ms": round(samples[-1], 3),
            "note": f"runs={cfg.import_repeats}",
        }
        if label == "B07_import_frontend":
            slowest_imports = _parse_importtime_top(last_stderr, limit=10)
    return results, slowest_imports


def _docstring_lines(source: str) -> set[int]:
    """收集模組、類別與函式頂層 docstring 涵蓋的行號集合。"""
    doc_lines: set[int] = set()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return doc_lines
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.body:
            continue
        first = node.body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
            and first.lineno is not None
            and first.end_lineno is not None
        ):
            doc_lines.update(range(first.lineno, first.end_lineno + 1))
    return doc_lines


def _count_effective_loc(py_file: Path) -> tuple[int, int]:
    """回傳 (總行數, 有效程式碼行數)；排除空白、純註解與 docstring。"""
    raw = py_file.read_text(encoding="utf-8", errors="replace")
    total_lines = len(raw.splitlines())
    doc_lines = _docstring_lines(raw)
    code_lines: set[int] = set()
    ignored_tokens = {
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.COMMENT,
        tokenize.ENDMARKER,
        tokenize.ENCODING,
    }
    try:
        for tok in tokenize.generate_tokens(io.StringIO(raw).readline):
            if tok.type in ignored_tokens:
                continue
            start_line = tok.start[0]
            end_line = tok.end[0]
            for lineno in range(start_line, end_line + 1):
                if lineno not in doc_lines:
                    code_lines.add(lineno)
    except tokenize.TokenError:
        pass
    return total_lines, len(code_lines)


def _bench_b08_loc() -> list[dict[str, Any]]:
    """B08：統計各目錄有效程式碼行數基準。"""
    groups = (
        ("src/pocket_agent", (REPO_ROOT / "src" / "pocket_agent",)),
        ("mcp_servers", (REPO_ROOT / "mcp_servers",)),
        ("tests", (REPO_ROOT / "tests",)),
        ("scripts + build_scripts", (REPO_ROOT / "scripts", REPO_ROOT / "build_scripts")),
    )
    rows: list[dict[str, Any]] = []
    for name, dirs in groups:
        file_count = 0
        total = 0
        effective = 0
        for d in dirs:
            if not d.is_dir():
                continue
            for py_file in sorted(d.rglob("*.py")):
                if "__pycache__" in py_file.parts:
                    continue
                t_lines, e_lines = _count_effective_loc(py_file)
                file_count += 1
                total += t_lines
                effective += e_lines
        rows.append(
            {
                "scope": name,
                "files": file_count,
                "total_lines": total,
                "effective_loc": effective,
            }
        )
    return rows


def _format_markdown_report(data: dict[str, Any], compare_data: dict[str, Any] | None) -> str:
    env = data["env"]
    cfg = data["config"]
    lines: list[str] = [
        "# PocketAgent Phase 0 基準量測報告",
        "",
        "## 1. 環境與執行參數",
        "",
        f"- Commit SHA：`{env['commit_sha']}`",
        f"- Python：`{env['python_version']}` ／ SQLite：`{env['sqlite_version']}` ／ "
        f"FTS5 Trigram：`{env['fts5_trigram']}`",
        f"- 作業系統：`{env['os']}` ／ CPU：`{env['cpu_count']}` 核心",
        f"- 模式：`{cfg['mode']}` ／ 檔案數：`{cfg['files']}` ／ "
        f"重複次數：`{cfg['repeats']}`（暖機 `{cfg['warmup']}`）",
        "",
        "## 2. 效能基準總表",
        "",
        "| 項目 | P50 (ms) | P95 (ms) | Min (ms) | Max (ms) | 關鍵指標／備註 |",
        "| :--- | ---: | ---: | ---: | ---: | :--- |",
    ]
    for metric_id, val in data["metrics"].items():
        lines.append(
            f"| `{metric_id}` | {val['p50_ms']:.3f} | {val['p95_ms']:.3f} | "
            f"{val['min_ms']:.3f} | {val['max_ms']:.3f} | {val.get('note', '')} |"
        )

    if data.get("b01_top_funcs"):
        lines.extend(
            [
                "",
                "## 3. B01 `iter_workspace_files()` cProfile 熱點（前 6 名）",
                "",
                "| 函式 | 呼叫次數 | 自身耗時 (ms) | 累積耗時 (ms) |",
                "| :--- | ---: | ---: | ---: |",
            ]
        )
        for item in data["b01_top_funcs"]:
            lines.append(
                f"| `{item['func']}` | {item['calls']} | {item['tottime_ms']:.3f} | {item['cumtime_ms']:.3f} |"
            )

    if data.get("b02_eqp"):
        lines.extend(
            [
                "",
                "## 4. B02 `EXPLAIN QUERY PLAN`",
                "",
                f"`DELETE FROM file_content_fts WHERE path = ?` → `{data['b02_eqp']}`",
            ]
        )

    if data.get("b07_top_imports"):
        lines.extend(
            [
                "",
                "## 5. B07 最慢匯入模組（`import pocket_agent.frontend` 前 10 名）",
                "",
                "| 模組 | 累積耗時 (ms) | 自身耗時 (ms) |",
                "| :--- | ---: | ---: |",
            ]
        )
        for item in data["b07_top_imports"]:
            lines.append(f"| `{item['module']}` | {item['cum_ms']:.3f} | {item['self_ms']:.3f} |")

    if data.get("b08_loc"):
        lines.extend(
            [
                "",
                "## 6. B08 有效程式碼行數基準",
                "",
                "| 範圍 | 檔案數 | 總行數 | 有效程式碼行數 |",
                "| :--- | ---: | ---: | ---: |",
            ]
        )
        for row in data["b08_loc"]:
            lines.append(f"| `{row['scope']}` | {row['files']} | {row['total_lines']:,} | {row['effective_loc']:,} |")

    if compare_data is not None:
        old_metrics = compare_data.get("metrics", {})
        lines.extend(
            [
                "",
                "## 7. 前後對照（Before vs After）",
                "",
                "| 項目 | 原始 P50 (ms) | 目前 P50 (ms) | 加速倍率 (P50) | 原始 P95 (ms) | 目前 P95 (ms) |",
                "| :--- | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for metric_id, cur in data["metrics"].items():
            prev = old_metrics.get(metric_id)
            if not prev:
                continue
            speedup = (prev["p50_ms"] / cur["p50_ms"]) if cur["p50_ms"] > 0 else 0.0
            lines.append(
                f"| `{metric_id}` | {prev['p50_ms']:.3f} | {cur['p50_ms']:.3f} | {speedup:.2f}x | "
                f"{prev['p95_ms']:.3f} | {cur['p95_ms']:.3f} |"
            )
    return "\n".join(lines) + "\n"


def _parse_args() -> tuple[BenchConfig, Path | None, Path | None]:
    parser = argparse.ArgumentParser(description="PocketAgent Phase 0 離線基準量測腳本")
    parser.add_argument("--mode", choices=("quick", "full"), default="quick", help="基準規模模式（預設 quick）")
    parser.add_argument("--files", type=int, default=None, help="覆寫合成工作區檔案數")
    parser.add_argument("--repeats", type=int, default=None, help="覆寫正式量測重複次數")
    parser.add_argument("--only", type=str, default=None, help="僅執行指定項目，逗號分隔（如 B01,B02,B08）")
    parser.add_argument("--json-out", type=Path, default=None, help="將完整基準結果輸出為 JSON 檔")
    parser.add_argument("--compare", type=Path, default=None, help="與既有基準 JSON 檔輸出加速倍率對照表")
    ns = parser.parse_args()

    defaults = MODE_DEFAULTS[ns.mode]
    if ns.only:
        selected = frozenset(item.strip().upper() for item in ns.only.split(",") if item.strip())
    else:
        selected = frozenset(ALL_BENCH_IDS)

    cfg = BenchConfig(
        mode=ns.mode,
        files=max(20, ns.files if ns.files is not None else defaults["files"]),
        repeats=max(1, ns.repeats if ns.repeats is not None else defaults["repeats"]),
        warmup=defaults["warmup"],
        other_proj_files=defaults["other_proj_files"],
        import_repeats=defaults["import_repeats"],
        selected=selected,
    )
    return cfg, ns.json_out, ns.compare


def main() -> int:
    cfg, json_out, compare_path = _parse_args()

    if str(SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SRC_DIR))

    orig_cwd = Path.cwd()
    env_info = _collect_env_info()
    metrics: dict[str, dict[str, Any]] = {}
    b01_top_funcs: list[dict[str, Any]] = []
    b02_eqp = ""
    b07_top_imports: list[dict[str, Any]] = []
    b08_loc: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="pocket_bench_", ignore_cleanup_errors=True) as tmp_str:
        tmp_dir = Path(tmp_str)
        isolated_user_dir = tmp_dir / "isolated_user"
        isolated_user_dir.mkdir(parents=True, exist_ok=True)
        os.environ["POCKET_AGENT_USER_DIR"] = str(isolated_user_dir)

        need_ws = bool(cfg.selected & {"B01", "B02", "B03", "B04", "B05"})
        ws_root = tmp_dir / "synthetic_ws"
        py_files: list[Path] = []
        if need_ws:
            print(f"[Phase 0] 建立合成工作區（{cfg.files} 檔）…", file=sys.stderr)
            py_files, _ = _create_synthetic_workspace(ws_root, cfg.files)

        try:
            if need_ws:
                os.chdir(ws_root)

            warm_idx: Any = None
            if "B01" in cfg.selected:
                print("[Phase 0] 執行 B01（iter_workspace_files）…", file=sys.stderr)
                b01_stats, b01_top_funcs = _bench_b01_walk(ws_root, cfg)
                metrics["B01_walk"] = b01_stats

            if "B02" in cfg.selected:
                print("[Phase 0] 執行 B02（FTS5 索引與查詢計畫）…", file=sys.stderr)
                b02_res, b02_eqp, warm_idx = _bench_b02_fts5(ws_root, py_files, tmp_dir, cfg)
                metrics.update(b02_res)

            if "B03" in cfg.selected:
                print("[Phase 0] 執行 B03（file_pattern 精準篩選）…", file=sys.stderr)
                metrics.update(_bench_b03_file_pattern(ws_root, tmp_dir, warm_idx, cfg))

            if "B04" in cfg.selected:
                print("[Phase 0] 執行 B04（RAG 讀檔與摘要計數）…", file=sys.stderr)
                metrics.update(_bench_b04_rag(ws_root, tmp_dir, warm_idx, cfg))

            if "B05" in cfg.selected:
                print("[Phase 0] 執行 B05（Repo Map 快取命中與未命中）…", file=sys.stderr)
                metrics.update(_bench_b05_repo_map(ws_root, py_files, tmp_dir, cfg))

            if "B06" in cfg.selected:
                print("[Phase 0] 執行 B06（Context 預算與超限救援）…", file=sys.stderr)
                metrics.update(_bench_b06_context(cfg))

            if "B07" in cfg.selected:
                print("[Phase 0] 執行 B07（CLI 啟動匯入剖析）…", file=sys.stderr)
                b07_res, b07_top_imports = _bench_b07_startup(tmp_dir, cfg)
                metrics.update(b07_res)

            if "B08" in cfg.selected:
                print("[Phase 0] 執行 B08（有效程式碼行數統計）…", file=sys.stderr)
                b08_loc = _bench_b08_loc()
        finally:
            os.chdir(orig_cwd)

    payload: dict[str, Any] = {
        "env": env_info,
        "config": {
            "mode": cfg.mode,
            "files": cfg.files,
            "repeats": cfg.repeats,
            "warmup": cfg.warmup,
            "other_proj_files": cfg.other_proj_files,
            "import_repeats": cfg.import_repeats,
            "selected": sorted(cfg.selected),
        },
        "metrics": metrics,
        "b01_top_funcs": b01_top_funcs,
        "b02_eqp": b02_eqp,
        "b07_top_imports": b07_top_imports,
        "b08_loc": b08_loc,
    }

    if json_out is not None:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[Phase 0] 已寫入 JSON 快照：{json_out}", file=sys.stderr)

    compare_data: dict[str, Any] | None = None
    if compare_path is not None and compare_path.is_file():
        compare_data = json.loads(compare_path.read_text(encoding="utf-8"))

    print(_format_markdown_report(payload, compare_data), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
