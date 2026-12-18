"""Agent 編輯確認策略、不可信外部內容污染世代與計畫目標檔案檢查模組。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pocket_agent.system.config import config
from pocket_agent.system.constants import (
    DEFAULT_UNTRUSTED_CONTENT_ESCALATE,
    UNTRUSTED_CONTENT_MAX_SOURCES,
)
from pocket_agent.system.permissions import normalize_edit_policy


def effective_edit_policy(agent: Any) -> str:
    """回傳目前實際生效之編輯確認策略（相容直接賦值 agent.accept_edits 的測試替身）。"""
    raw_policy = getattr(agent, "edit_policy", None)
    if raw_policy == "strict":
        return "strict"
    if getattr(agent, "accept_edits", False) is True:
        return "auto"
    return "ask"


def set_edit_policy(agent: Any, policy: str) -> str:
    """統一設定主代理與所有執行中子代理的檔案編輯確認策略。"""
    normalized = normalize_edit_policy(policy)
    agent.edit_policy = normalized
    agent.accept_edits = normalized == "auto"
    for sub in list(getattr(agent, "active_subagents", [])):
        sub_setter = getattr(sub, "set_edit_policy", None)
        if callable(sub_setter):
            sub_setter(normalized)
        else:
            sub.edit_policy = normalized
            sub.accept_edits = normalized == "auto"
    return normalized


def set_accept_edits(agent: Any, enabled: bool) -> None:
    """統一設定主代理與所有執行中子代理的 Accept-edits 模式。"""
    setter = getattr(agent, "set_edit_policy", None)
    if bool(enabled):
        if callable(setter):
            setter("auto")
        else:
            set_edit_policy(agent, "auto")
        return
    if getattr(agent, "edit_policy", None) == "strict":
        agent.accept_edits = False
        for sub in list(getattr(agent, "active_subagents", [])):
            sub.accept_edits = False
        return
    if callable(setter):
        setter("ask")
    else:
        set_edit_policy(agent, "ask")


def reset_untrusted_state(agent: Any) -> None:
    """重設會話的不可信外部內容旗標、來源清單與污染世代計數。"""
    agent.has_untrusted_content = False
    sources = getattr(agent, "untrusted_content_sources", None)
    if isinstance(sources, list):
        sources.clear()
    else:
        agent.untrusted_content_sources = []
    source_set = getattr(agent, "_untrusted_source_set", None)
    if isinstance(source_set, set):
        source_set.clear()
    else:
        agent._untrusted_source_set = set()
    agent.untrusted_epoch = 0
    agent._acknowledged_untrusted_epoch = 0


def mark_untrusted_content(agent: Any, source: str) -> None:
    """標記目前會話已讀入不可信外部內容並推進污染世代，用於動態升級後續寫入／執行確認。"""
    agent.has_untrusted_content = True
    agent.untrusted_epoch = int(getattr(agent, "untrusted_epoch", 0) or 0) + 1
    clean = str(source or "").strip() or "external_content"
    sources = getattr(agent, "untrusted_content_sources", None)
    if not isinstance(sources, list):
        sources = []
        agent.untrusted_content_sources = sources
    if clean in sources:
        sources.remove(clean)
    sources.append(clean)
    if len(sources) > UNTRUSTED_CONTENT_MAX_SOURCES:
        del sources[:-UNTRUSTED_CONTENT_MAX_SOURCES]
    source_set = getattr(agent, "_untrusted_source_set", None)
    if not isinstance(source_set, set):
        source_set = set(sources)
        agent._untrusted_source_set = source_set
    source_set.add(clean)


def acknowledge_untrusted_content(agent: Any) -> None:
    """將目前污染世代標記為已由使用者確認過，並同步至進行中之子代理。"""
    epoch = int(getattr(agent, "untrusted_epoch", 0) or 0)
    agent._acknowledged_untrusted_epoch = epoch
    for sub in list(getattr(agent, "active_subagents", [])):
        sub._acknowledged_untrusted_epoch = epoch


def is_untrusted_escalation_active(agent: Any) -> bool:
    """目前會話是否因接觸不可信外部內容而啟用安全升級保護。"""
    if not getattr(agent, "has_untrusted_content", False):
        return False
    raw = config.get("system.untrusted_content_escalate", DEFAULT_UNTRUSTED_CONTENT_ESCALATE)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() not in ("0", "false", "no", "off")
    return bool(raw)


def should_escalate_confirmation(agent: Any, *, for_fs_edit: bool = False) -> bool:
    """是否因已接觸不可信外部內容而須強制升級為人工確認。"""
    if not agent.is_untrusted_escalation_active():
        return False
    if for_fs_edit:
        if agent.effective_edit_policy() == "strict":
            return True
        return int(getattr(agent, "untrusted_epoch", 0) or 0) > int(
            getattr(agent, "_acknowledged_untrusted_epoch", 0) or 0
        )
    return True


def is_target_file_in_active_plan(agent: Any, target: Path | str) -> bool | None:
    """在 Auto-Route Executor 階段檢查目標檔案是否屬於交棒計畫之 target_files。"""
    if getattr(agent, "_active_phase", None) != "executor":
        return None
    plan_files = getattr(agent, "_active_target_files", ()) or ()
    if not plan_files:
        return None
    target_keys = agent._normalize_target_keys(str(target))
    if not target_keys:
        return None
    plan_keys: set[str] = set()
    for item in plan_files:
        plan_keys.update(agent._normalize_target_keys(str(item)))
    return bool(target_keys & plan_keys)


def untrusted_source_summary(agent: Any) -> str:
    """回傳最近接觸之不可信外部來源簡短摘要，供確認面板提示。"""
    sources = getattr(agent, "untrusted_content_sources", None) or []
    return ", ".join(sources[-3:]) or "external_content"


def untrusted_source_set(agent: Any) -> frozenset[str]:
    """回傳本會話累積接觸的所有不可信外部來源集合（不受摘要截斷影響）。"""
    raw_set = getattr(agent, "_untrusted_source_set", None)
    if isinstance(raw_set, set):
        return frozenset(str(s) for s in raw_set if str(s).strip())
    sources = getattr(agent, "untrusted_content_sources", None) or []
    if isinstance(sources, (list, tuple, set, frozenset)):
        return frozenset(str(s).strip() for s in sources if str(s).strip())
    return frozenset()


def inherit_security_state(parent: Any, child: Any) -> None:
    """將父代理的編輯確認策略、污染世代與計畫目標檔案邊界繼承至子代理。"""
    child.edit_policy = parent.effective_edit_policy()
    child.accept_edits = getattr(parent, "accept_edits", False)
    child.has_untrusted_content = bool(getattr(parent, "has_untrusted_content", False))
    child.untrusted_content_sources = list(getattr(parent, "untrusted_content_sources", []) or [])
    child._untrusted_source_set = set(untrusted_source_set(parent))
    child.untrusted_epoch = int(getattr(parent, "untrusted_epoch", 0) or 0)
    child._acknowledged_untrusted_epoch = int(getattr(parent, "_acknowledged_untrusted_epoch", 0) or 0)
    child._active_target_files = tuple(getattr(parent, "_active_target_files", ()) or ())
