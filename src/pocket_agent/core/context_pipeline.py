"""送出前上下文預算縮減管線（Chain of Responsibility）。"""

import logging
from dataclasses import dataclass
from typing import Callable

from pocket_agent.core.context_budget import ContextBudget, is_image_part
from pocket_agent.engines.base import BaseEngine
from pocket_agent.system.i18n import t

log = logging.getLogger("pocket-agent")
_SLIDING_TRUNCATE_NOTICE = "[System] 中間的對話歷史已被系統自動截斷以避免 Context Overflow。"
_OVERFLOW_TRUNCATE_NOTICE = "[System] 較早的對話歷史已被系統自動截斷以避免 Context Overflow。"
_TRUNCATE_NOTICES = frozenset({_SLIDING_TRUNCATE_NOTICE, _OVERFLOW_TRUNCATE_NOTICE})


@dataclass
class ContextPrepareResult:
    """上下文管線處理結果。"""

    input_items: list
    estimated_tokens: int
    overflow_error: str | None = None
    history_mutated: bool = False


class ContextPipeline:
    """依序執行：清除舊工具輸出 → LLM 歷史摘要 → 安全滑動視窗 → 預算超限防護。"""

    def __init__(self, budget: ContextBudget, engine: BaseEngine) -> None:
        self.budget = budget
        self.engine = engine

    async def prepare(
        self,
        input_items: list,
        history: list[dict],
        instructions: str,
        tools: list,
        *,
        cancel_check: Callable[[], bool],
        activity: object | None = None,
        keep_recent_outputs: int | None = None,
    ) -> ContextPrepareResult:
        mutated = False

        # 1. 優先清除較舊的工具輸出 (Tool Compact)，並直接複用該次估算結果
        cleared_outputs, estimated_tokens = self.budget.compact_and_estimate(
            input_items,
            instructions,
            tools,
            keep_recent_outputs=keep_recent_outputs,
        )
        if cleared_outputs > 0:
            self._sync_cleared_outputs(input_items, history)
            mutated = True

        # 2. 若清除工具輸出後仍超限，嘗試以專用 Compactor 進行 LLM 歷史摘要
        if estimated_tokens > self.budget.compact_threshold and len(input_items) > 8:
            from pocket_agent.core.compaction import CompactionStatus, HistoryCompactor

            compactor = HistoryCompactor(self.engine)
            new_items, status = await compactor.compact_history(
                input_items,
                cancel_check=cancel_check,
                activity=activity,
            )
            if status is CompactionStatus.SUCCESS:
                input_items = new_items
                history[:] = list(new_items)
                estimated_tokens = self.budget.estimate_items(input_items, instructions, tools)
                mutated = True

        # 3. 若摘要後仍超限且歷史輪次過長，才安全滑動視窗裁減中間對話
        if estimated_tokens > self.budget.compact_threshold and len(input_items) > 14:
            log.warning(
                "Context overflow predicted (est. %d tokens). Truncating history safely.",
                estimated_tokens,
            )
            from pocket_agent.core.compaction import ensure_paired_tool_calls

            head_msgs = [m for m in input_items[:2] if m.get("role") == "user"]
            notice = {
                "role": "system",
                "content": _SLIDING_TRUNCATE_NOTICE,
            }
            tail_msgs = input_items[-10:]
            input_items = head_msgs + [notice] + ensure_paired_tool_calls(tail_msgs)
            history[:] = list(input_items)
            estimated_tokens = self.budget.estimate_items(input_items, instructions, tools)
            mutated = True

        # 3.5 若仍超出可用輸入預算（例如少訊息但含大型舊圖片或超長舊訊息），執行漸進救援縮減
        if estimated_tokens > self.budget.effective_input_budget:
            rescued_items, rescued_tokens, rescued = self._rescue_over_budget(
                input_items,
                instructions,
                tools,
                estimated_tokens,
            )
            if rescued:
                input_items = rescued_items
                estimated_tokens = rescued_tokens
                if estimated_tokens <= self.budget.effective_input_budget:
                    history[:] = list(input_items)
                    mutated = True

        # 4. 若經過上述所有縮減策略後，Payload 總量依然超過可用輸入預算，明確終止送出
        if estimated_tokens > self.budget.effective_input_budget:
            log.error(
                "Payload 估算 tokens (%d) 仍超出可用輸入預算 (%d)，終止當輪送出。",
                estimated_tokens,
                self.budget.effective_input_budget,
            )
            return ContextPrepareResult(
                input_items=input_items,
                estimated_tokens=estimated_tokens,
                overflow_error=t(
                    "context_usage.budget_overflow_guard",
                    estimated=estimated_tokens,
                    budget=self.budget.effective_input_budget,
                ),
                history_mutated=mutated,
            )

        return ContextPrepareResult(
            input_items=input_items,
            estimated_tokens=estimated_tokens,
            history_mutated=mutated,
        )

    def _rescue_over_budget(
        self,
        input_items: list,
        instructions: str,
        tools: list,
        estimated_tokens: int,
    ) -> tuple[list, int, bool]:
        """當 Stage 1~3 後仍超出有效輸入預算時，依序剝除歷史舊圖、縮減超長純文字，最後再裁減最舊訊息。"""
        from pocket_agent.core.compaction import ensure_paired_tool_calls

        budget_limit = self.budget.effective_input_budget
        items = list(input_items)
        changed = False

        def _protected_tail_start(seq: list) -> int:
            for idx in range(len(seq) - 1, -1, -1):
                if isinstance(seq[idx], dict) and seq[idx].get("role") == "user":
                    return idx
            return max(0, len(seq) - 1)

        # Pass A：先剝除最後一則 user 訊息之前的歷史圖片，保留純文字脈絡
        tail_idx = _protected_tail_start(items)
        for idx in range(tail_idx):
            msg = items[idx]
            if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
                continue
            parts = msg["content"]
            if not any(isinstance(p, dict) and is_image_part(p) for p in parts):
                continue
            new_parts = [
                {"type": "input_text", "text": "[較早對話之圖片附件已清除以節省上下文]"}
                if isinstance(p, dict) and is_image_part(p)
                else p
                for p in parts
            ]
            updated = dict(msg)
            updated["content"] = new_parts
            items[idx] = updated
            changed = True

        if changed:
            estimated_tokens = self.budget.estimate_items(items, instructions, tools)
            if estimated_tokens <= budget_limit:
                return items, estimated_tokens, True

        # Pass B：縮減最後一則 user 之前的超長純文字訊息，優先保留脈絡
        text_limit = max(2_000, self.budget.max_tool_output_chars // 2)
        tail_idx = _protected_tail_start(items)
        for idx in range(tail_idx):
            if estimated_tokens <= budget_limit:
                break
            msg = items[idx]
            if not isinstance(msg, dict) or not isinstance(msg.get("content"), str):
                continue
            content = msg["content"]
            if len(content) <= text_limit or content in _TRUNCATE_NOTICES:
                continue
            omitted = len(content) - 1_600
            updated = dict(msg)
            updated["content"] = f"{content[:800]}\n\n... [中間已截斷 {omitted:,} 字元] ...\n\n{content[-800:]}"
            items[idx] = updated
            changed = True
            estimated_tokens = self.budget.estimate_items(items, instructions, tools)

        if estimated_tokens <= budget_limit:
            return items, estimated_tokens, changed

        # Pass C：若仍超限，迭代移除最後一則 user 之前的舊訊息，同時維護 tool_call/output 成對完整性
        added_notice = any(
            isinstance(m, dict) and m.get("role") == "system" and m.get("content") in _TRUNCATE_NOTICES for m in items
        )
        while estimated_tokens > budget_limit:
            tail_idx = _protected_tail_start(items)
            drop_idx = next(
                (
                    i
                    for i in range(tail_idx)
                    if not (
                        isinstance(items[i], dict)
                        and items[i].get("role") == "system"
                        and items[i].get("content") in _TRUNCATE_NOTICES
                    )
                ),
                None,
            )
            if drop_idx is None:
                break
            del items[drop_idx]
            items = ensure_paired_tool_calls(items)
            if not added_notice:
                items.insert(0, {"role": "system", "content": _OVERFLOW_TRUNCATE_NOTICE})
                added_notice = True
            changed = True
            estimated_tokens = self.budget.estimate_items(items, instructions, tools)

        return items, estimated_tokens, changed

    @staticmethod
    def _sync_cleared_outputs(input_items: list, history: list[dict]) -> None:
        compacted_by_call_id = {
            m["call_id"]: m["output"]
            for m in input_items
            if isinstance(m, dict)
            and m.get("type") == "function_call_output"
            and isinstance(m.get("output"), str)
            and m["output"].startswith("[舊工具輸出已清除")
        }
        for hist_item in history:
            if (
                isinstance(hist_item, dict)
                and hist_item.get("type") == "function_call_output"
                and hist_item.get("call_id") in compacted_by_call_id
            ):
                hist_item["output"] = compacted_by_call_id[hist_item["call_id"]]
