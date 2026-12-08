"""靜態架構分層守衛測試（Architectural Fitness Function）。

確保底層模組不反向依賴高層 UI 或非預期跨層模組，維持單向依賴與可維護性。
"""

import ast
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_PKG = _REPO_ROOT / "src" / "pocket_agent"

# 各層禁止直接匯入（含函式內延遲匯入）之目標層級
LAYER_BANS: dict[str, frozenset[str]] = {
    "system": frozenset({"frontend", "core", "engines", "extensions", "tools"}),
    "tools": frozenset({"frontend", "engines", "extensions"}),
    "engines": frozenset({"frontend", "core", "extensions", "tools"}),
    "extensions": frozenset({"frontend", "engines"}),
    "core": frozenset({"frontend"}),
}

# 已審查並記錄原因之跨層匯入例外：(相對於 pocket_agent/ 的路徑, 目標模組前綴) -> 理由
ALLOWED_EXCEPTIONS: dict[tuple[str, str], str] = {
    ("system/auth.py", "core.cancellation"): "OAuth 登入與憑證作業需支援取消檢查",
    ("system/housekeeping.py", "tools.fs_backup"): "管家清理需共用心跳鎖與備份映射原子寫入",
    ("system/housekeeping.py", "tools.search_index"): "管家清理需維護工作區 FTS5 索引資料庫配額",
    ("system/wizard.py", "core.routing"): "設定精靈需讀寫 Auto-Route 組態",
    ("system/wizard.py", "engines.factory"): "設定精靈需查詢供應商是否支援 reasoning_effort",
    ("system/wizard.py", "extensions.mcp"): "設定精靈需解析 MCP 伺服器預設模式",
    ("system/updater.py", "core.cancellation"): "更新下載與執行需支援非同步取消橋接",
    ("tools/fs.py", "extensions.skills"): "read_file 需回退解析技能附屬參考檔案路徑",
    ("tools/image.py", "engines.openai_engine"): "hosted 生圖需複用 OpenAI 回應端點輔助邏輯",
    ("engines/base.py", "core.compaction"): "BaseEngine.sanitize_input_items 需複用成對工具呼叫清理邏輯",
    ("engines/openai_engine.py", "tools.image"): "OpenAI 回應端點拒絕 image model 參數時停用該參數",
}


def _is_type_checking_if(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


def _resolve_relative_module(file_rel: Path, level: int, module: str | None) -> str | None:
    """將相對匯入解析為相對於 pocket_agent 的模組路徑。"""
    parts = list(file_rel.parts[:-1])
    if level - 1 > len(parts):
        return None
    base_parts = parts[: len(parts) - (level - 1)]
    if module:
        base_parts.extend(module.split("."))
    return ".".join(base_parts) if base_parts else None


def _collect_runtime_imports(py_file: Path, file_rel: Path) -> list[tuple[int, str]]:
    """收集單一檔案所有非 TYPE_CHECKING 區塊內對 pocket_agent.* 的匯入。"""
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    found: list[tuple[int, str]] = []

    def _visit(node: ast.AST, in_type_checking: bool) -> None:
        if isinstance(node, ast.If) and _is_type_checking_if(node):
            for child in node.body:
                _visit(child, True)
            for child in node.orelse:
                _visit(child, in_type_checking)
            return

        if not in_type_checking:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("pocket_agent."):
                        found.append((node.lineno, alias.name.removeprefix("pocket_agent.")))
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module and node.module.startswith("pocket_agent."):
                    found.append((node.lineno, node.module.removeprefix("pocket_agent.")))
                elif node.level > 0:
                    resolved = _resolve_relative_module(file_rel, node.level, node.module)
                    if resolved:
                        found.append((node.lineno, resolved))

        for child in ast.iter_child_nodes(node):
            _visit(child, in_type_checking)

    _visit(tree, False)
    return found


def _matches_exception(file_posix: str, target_mod: str) -> tuple[str, str] | None:
    for exc_file, exc_prefix in ALLOWED_EXCEPTIONS:
        if file_posix == exc_file and (target_mod == exc_prefix or target_mod.startswith(f"{exc_prefix}.")):
            return (exc_file, exc_prefix)
    return None


def test_architecture_layering_boundaries():
    """驗證 pocket_agent 各層級之間不存在未登記的反向或跨層相依。"""
    assert _SRC_PKG.is_dir(), f"Source package directory not found: {_SRC_PKG}"

    violations: list[str] = []
    used_exceptions: set[tuple[str, str]] = set()

    for py_file in sorted(_SRC_PKG.rglob("*.py")):
        if "__pycache__" in py_file.parts:
            continue
        rel = py_file.relative_to(_SRC_PKG)
        if len(rel.parts) < 2:
            continue
        src_layer = rel.parts[0]
        banned_targets = LAYER_BANS.get(src_layer)
        if not banned_targets:
            continue

        file_posix = rel.as_posix()
        for lineno, target_mod in _collect_runtime_imports(py_file, rel):
            target_layer = target_mod.split(".", 1)[0]
            if target_layer not in banned_targets:
                continue
            exc_key = _matches_exception(file_posix, target_mod)
            if exc_key is not None:
                used_exceptions.add(exc_key)
                continue
            violations.append(
                f"{file_posix}:{lineno} imports pocket_agent.{target_mod} "
                f"(layer '{src_layer}' cannot import '{target_layer}')"
            )

    assert not violations, "Architecture layering violations detected:\n" + "\n".join(violations)

    stale = sorted(set(ALLOWED_EXCEPTIONS) - used_exceptions)
    assert not stale, f"Stale entries in ALLOWED_EXCEPTIONS (no longer imported): {stale}"


@pytest.mark.parametrize("layer", sorted(LAYER_BANS))
def test_layer_bans_include_frontend(layer: str):
    """確保所有核心與基礎設施層級一律禁止依賴 frontend。"""
    assert "frontend" in LAYER_BANS[layer]
