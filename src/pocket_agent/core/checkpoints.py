"""研究與子代理中斷自動檢查點落盤與交接提示組裝。"""

import logging
from pathlib import Path

log = logging.getLogger("pocket-agent")


def write_research_checkpoint(
    items: list[dict],
    error_reason: str,
    *,
    filename: str = "research_checkpoint.md",
    is_sensitive: bool = False,
    extra_note_paths: list[str] | None = None,
) -> tuple[Path | None, int]:
    """將已完成的工具檢索紀錄寫入沙盒檢查點檔案，回傳 (檔案路徑, 工具呼叫數)。"""
    tool_calls = [m for m in items if isinstance(m, dict) and m.get("type") == "function_call"]
    if not tool_calls and not extra_note_paths:
        return None, 0
    if is_sensitive:
        return None, len(tool_calls)
    outputs_by_id = {
        m.get("call_id"): str(m.get("output", ""))
        for m in items
        if isinstance(m, dict) and m.get("type") == "function_call_output"
    }
    try:
        from pocket_agent.system.paths import scratch_dir

        ckpt_path = scratch_dir() / filename
        lines = [
            "# 研究中斷自動檢查點 (Research Checkpoint)",
            "",
            f"- 中斷原因：{error_reason}",
            f"- 已完成工具呼叫數：{len(tool_calls)}",
        ]
        if extra_note_paths:
            lines.append("- 已保存之沙盒筆記：")
            for np in extra_note_paths:
                lines.append(f"  - `{np}`")
        lines.extend(["", "## 已完成之檢索與工具紀錄", ""])
        for idx, tc in enumerate(tool_calls, 1):
            t_name = tc.get("name", "unknown")
            t_args = " ".join(str(tc.get("arguments", "")).split())[:160]
            t_out = outputs_by_id.get(tc.get("call_id"), "")
            snippet = " ".join(t_out.split())[:400]
            lines.append(f"### {idx}. `{t_name}` ({t_args})")
            lines.append(f"{snippet}")
            lines.append("")
        ckpt_path.parent.mkdir(parents=True, exist_ok=True)
        ckpt_path.write_text("\n".join(lines), encoding="utf-8")
        return ckpt_path, len(tool_calls)
    except Exception as ckpt_err:
        log.debug("寫入 %s 失敗：%s", filename, ckpt_err)
        return None, len(tool_calls)


def build_subagent_handoff_notice(
    items: list[dict],
    *,
    session_id: str | None,
    run_id: str,
    reason: str,
    is_sensitive: bool = False,
    extra_note_paths: list[str] | None = None,
) -> str:
    """子代理中斷或達上限時，統一落盤檢查點並組裝交接提示給主代理。"""
    from pocket_agent.system.paths import session_scope

    note_paths = list(extra_note_paths or [])
    with session_scope(session_id):
        ckpt_path, tool_count = write_research_checkpoint(
            items,
            reason,
            filename=f"research_checkpoint_{run_id}.md",
            is_sensitive=is_sensitive,
            extra_note_paths=note_paths,
        )
    if not ckpt_path and not note_paths and tool_count == 0:
        return ""
    parts = [f"💾 **子代理進度保護**（已完成 {tool_count} 次工具呼叫）："]
    if note_paths:
        joined_notes = "、".join(f"`{p}`" for p in note_paths)
        parts.append(f"- 沙盒研究筆記：{joined_notes}")
    if ckpt_path:
        parts.append(f"- 系統檢查點：`{ckpt_path}`")
    parts.append("主代理可使用 `read_file` 讀取上述檔案進行彙整，或重派子代理從斷點接續研究。")
    return "\n".join(parts)


def build_interrupted_checkpoint_notice(
    items: list[dict],
    *,
    error_reason: str,
    is_sensitive: bool = False,
    extra_note_paths: list[str] | None = None,
) -> str:
    """當串流連線重試耗盡中斷時，將本輪已完成的工具檢索寫入檢查點檔案並回傳續跑提示。"""
    ckpt_path, tool_count = write_research_checkpoint(
        items,
        error_reason,
        filename="research_checkpoint.md",
        is_sensitive=is_sensitive,
        extra_note_paths=list(extra_note_paths) if extra_note_paths else None,
    )
    if tool_count == 0:
        return ""
    ckpt_path_str = f"，並已寫入階段性檢查點 `{ckpt_path}`" if ckpt_path else ""
    return (
        f"\n\n💾 **研究進度已自動保護**：本輪已完成的 {tool_count} 次工具檢索結果"
        f"已完整保留於對話歷史中{ckpt_path_str}。"
        "請待網路穩定後直接輸入「繼續」即可接續產出報告，無須重新搜尋。"
    )
