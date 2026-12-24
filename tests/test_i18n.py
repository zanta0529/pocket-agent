"""Tests for pocket_agent.system.i18n module."""

import ast
import json
import logging
from pathlib import Path
from string import Formatter
from typing import Any

import pytest

from pocket_agent.system import i18n
from pocket_agent.system.i18n import clear_cache, get_locale, set_locale, t


@pytest.fixture(autouse=True)
def reset_i18n_state(monkeypatch):
    """確保每個測試案例都有乾淨的 i18n 狀態。"""
    clear_cache()
    set_locale("zh_TW")
    monkeypatch.delenv("POCKET_AGENT_LANG", raising=False)
    yield
    clear_cache()
    set_locale("zh_TW")
    monkeypatch.delenv("POCKET_AGENT_LANG", raising=False)


@pytest.mark.parametrize(("locale", "expected"), [("zh_TW", "停止要求已送出"), ("en_US", "Stop request sent")])
def test_t_basic_locales(locale: str, expected: str):
    """驗證繁體中文與英文查表。"""
    set_locale(locale)
    assert expected in t("cli.stopping")


def test_t_fallback_to_zh_tw():
    """驗證當指定語系缺少該 key 時，自動回退到 zh_TW。"""
    set_locale("en_US")
    # 假設故意查一個只有在未翻譯時會 fallback 的情況
    # 先注入快取模擬缺少某 key
    i18n._translations_cache["en_US"] = {"cli": {}}
    i18n._translations_cache["zh_TW"] = {"cli": {"only_in_zh": "僅在中文存在"}}

    res = t("cli.only_in_zh")
    assert res == "僅在中文存在"


def test_t_missing_key_fallback_to_default_or_key():
    """驗證無任何語系包含該 key 時，回退至 default 參數或 key 本身。"""
    res_default = t("non.existent.key", default="後備文字")
    assert res_default == "後備文字"

    res_key = t("non.existent.key")
    assert res_key == "non.existent.key"


def test_t_kwargs_formatting():
    """驗證帶有格式化參數的字串。"""
    set_locale("zh_TW")
    msg = t("wizard.completed", command="python main.py")
    assert "python main.py" in msg

    set_locale("en_US")
    msg_en = t("wizard.completed", command="python main.py")
    assert "Setup complete!" in msg_en
    assert "python main.py" in msg_en


def test_t_kwargs_formatting_error_handled():
    """驗證格式化參數缺失或型別錯誤時優雅降級，不拋出例外。"""
    set_locale("zh_TW")
    # wizard.completed 包含 {command}，但不傳 command 參數
    msg = t("wizard.completed")
    # 應回傳原始包含 {command} 的模板字串而不崩潰
    assert "{command}" in msg


def test_get_locale_precedence(monkeypatch):
    """驗證語系判斷優先權。"""
    from pocket_agent.system import config as config_mod

    # 隔離真實使用者的 ~/.pocket-agent/config.json
    monkeypatch.setattr(config_mod.config, "get", lambda key, default=None: None)

    # 1. 顯式設定優先
    set_locale("en_US")
    assert get_locale() == "en_US"

    # 2. 清除顯式設定後，環境變數優先
    i18n._current_locale = None
    monkeypatch.setenv("POCKET_AGENT_LANG", "en_US")
    assert get_locale() == "en_US"

    # 3. 清除環境變數後，讀取 config["locale"]，若無則回退至預設 zh_TW
    monkeypatch.delenv("POCKET_AGENT_LANG", raising=False)
    assert get_locale() == "zh_TW"

    monkeypatch.setattr(
        config_mod.config,
        "get",
        lambda key, default=None: "en_US" if key == "locale" else default,
    )
    assert get_locale() == "en_US"


def test_get_available_locales():
    """驗證動態掃描 locales 目錄。"""
    from pocket_agent.system.i18n import get_available_locales

    locales = get_available_locales()
    assert "zh_TW" in locales
    assert "en_US" in locales


def test_wizard_init_setup_locale(tmp_path, monkeypatch):
    """驗證 setup 精靈初始化語系規則：無設定時預設 en_US，有設定時依 config.json。"""
    import json

    from pocket_agent.system import config as config_mod
    from pocket_agent.system.wizard import _init_setup_locale

    fake_cfg = tmp_path / "config.json"
    monkeypatch.setattr(config_mod, "CONFIG_PATH", fake_cfg)

    # 1. config.json 不存在 -> 預設英文 en_US
    _init_setup_locale()
    assert get_locale() == "en_US"

    # 2. config.json 存在但無 locale 欄位 -> 預設英文 en_US
    fake_cfg.write_text(json.dumps({"active_provider": "openai"}), encoding="utf-8")
    _init_setup_locale()
    assert get_locale() == "en_US"

    # 3. config.json 存在且有 locale="zh_TW" -> 依設定採用 zh_TW
    fake_cfg.write_text(json.dumps({"locale": "zh_TW"}), encoding="utf-8")
    _init_setup_locale()
    assert get_locale() == "zh_TW"


def test_t_accepts_key_in_kwargs():
    """驗證格式化參數中包含 key=... 時不會與第一個位置參數衝突。"""
    set_locale("zh_TW")
    assert t("system_cmd.config_edit_normal", key="locale") == "編輯 locale: "
    set_locale("en_US")
    assert t("system_cmd.config_edit_normal", key="locale") == "Edit locale: "


_REPO_ROOT = Path(__file__).resolve().parent.parent
_LOCALES_DIR = _REPO_ROOT / "src" / "pocket_agent" / "locales"
_MCP_SERVERS_DIR = _REPO_ROOT / "mcp_servers"
_DYNAMIC_KEY_PREFIXES: tuple[str, ...] = (
    "commands.",
    "quota.rl_metric_",
    "quota.rl_window_",
    "system_cmd.reasoning_",
)


def _flatten_locale_keys(data: dict, prefix: str = "") -> dict[str, str]:
    flat: dict[str, str] = {}
    for k, v in data.items():
        full_key = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            flat.update(_flatten_locale_keys(v, full_key))
        else:
            flat[full_key] = str(v)
    return flat


def _extract_format_fields(template: str) -> set[str]:
    return {field_name for _, field_name, _, _ in Formatter().parse(template) if field_name is not None}


def _iter_json_relpaths(locale_dir: Path) -> list[str]:
    relpaths: list[str] = []
    for path in sorted(locale_dir.rglob("*.json")):
        if not path.is_file():
            continue
        rel = path.relative_to(locale_dir)
        if any(part.startswith(".") for part in rel.parts):
            continue
        relpaths.append(rel.as_posix())
    return relpaths


def _locale_dirs() -> list[Path]:
    return [
        entry
        for entry in sorted(_LOCALES_DIR.iterdir())
        if entry.is_dir() and not entry.name.startswith(".") and _iter_json_relpaths(entry)
    ]


def _load_locale_tree_strict(locale_dir: Path) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    seen_sources: dict[str, str] = {}
    for rel_path in _iter_json_relpaths(locale_dir):
        data = json.loads((locale_dir / rel_path).read_text(encoding="utf-8"))
        assert isinstance(data, dict), f"{locale_dir.name}/{rel_path} root must be a JSON object"
        for namespace, section in data.items():
            assert namespace not in seen_sources, (
                f"Duplicate top-level namespace '{namespace}' in {locale_dir.name}: "
                f"{rel_path} conflicts with {seen_sources[namespace]}"
            )
            seen_sources[namespace] = rel_path
            merged[namespace] = section
    return merged


def _iter_py_files_under(root_name: str) -> list[Path]:
    root = _REPO_ROOT / root_name
    if not root.is_dir():
        return []
    return [path for path in sorted(root.rglob("*.py")) if "__pycache__" not in path.parts]


def _iter_mcp_locale_dirs() -> list[Path]:
    return [path for path in sorted(_MCP_SERVERS_DIR.glob("*/locales")) if path.is_dir()]


def _load_mcp_locale_flat(lang: str) -> dict[str, str]:
    merged: dict[str, Any] = {}
    seen_sources: dict[str, str] = {}
    for locales_dir in _iter_mcp_locale_dirs():
        json_path = locales_dir / f"{lang}.json"
        if not json_path.is_file():
            continue
        data = json.loads(json_path.read_text(encoding="utf-8"))
        rel = json_path.relative_to(_REPO_ROOT).as_posix()
        assert isinstance(data, dict), f"{rel} root must be a JSON object"
        for namespace, section in data.items():
            assert namespace not in seen_sources, (
                f"Duplicate top-level MCP namespace '{namespace}' in {rel}: conflicts with {seen_sources[namespace]}"
            )
            seen_sources[namespace] = rel
            merged[namespace] = section
    return _flatten_locale_keys(merged)


def test_locale_directory_structure_symmetric():
    """驗證所有語系目錄結構與分檔相對路徑完全對稱。"""
    base_dir = _LOCALES_DIR / "zh_TW"
    assert base_dir.is_dir()
    base_relpaths = _iter_json_relpaths(base_dir)
    assert base_relpaths

    secondary_dirs = [d for d in _locale_dirs() if d.name != "zh_TW"]
    assert secondary_dirs, "Expected at least one secondary locale directory"

    for loc_dir in secondary_dirs:
        loc_relpaths = _iter_json_relpaths(loc_dir)
        assert loc_relpaths == base_relpaths, (
            f"{loc_dir.name} file layout mismatch: expected {base_relpaths}, got {loc_relpaths}"
        )


def test_locale_files_keys_and_placeholders_aligned():
    """驗證所有語系分檔與基準語系 zh_TW 的鍵值集合、分檔歸屬及格式化佔位符完全對齊。"""
    base_dir = _LOCALES_DIR / "zh_TW"
    assert base_dir.is_dir()
    base_relpaths = _iter_json_relpaths(base_dir)
    base_flat = _flatten_locale_keys(_load_locale_tree_strict(base_dir))

    secondary_dirs = [d for d in _locale_dirs() if d.name != "zh_TW"]
    assert secondary_dirs, "Expected at least one secondary locale directory"

    for loc_dir in secondary_dirs:
        loc_flat = _flatten_locale_keys(_load_locale_tree_strict(loc_dir))
        missing = sorted(set(base_flat) - set(loc_flat))
        extra = sorted(set(loc_flat) - set(base_flat))
        assert not missing, f"{loc_dir.name} missing keys: {missing}"
        assert not extra, f"{loc_dir.name} has extra keys: {extra}"

        for rel_path in base_relpaths:
            base_part = json.loads((base_dir / rel_path).read_text(encoding="utf-8"))
            loc_part = json.loads((loc_dir / rel_path).read_text(encoding="utf-8"))
            assert set(_flatten_locale_keys(base_part)) == set(_flatten_locale_keys(loc_part)), (
                f"{loc_dir.name}/{rel_path} keys differ from zh_TW/{rel_path}"
            )

        for key, base_val in base_flat.items():
            base_fields = _extract_format_fields(base_val)
            loc_fields = _extract_format_fields(loc_flat[key])
            assert base_fields == loc_fields, (
                f"{loc_dir.name} placeholder mismatch at '{key}': "
                f"expected {sorted(base_fields)}, got {sorted(loc_fields)}"
            )


def test_load_locale_merges_subdirs_and_warns_on_duplicate_namespace(tmp_path, monkeypatch, caplog):
    """驗證 load_locale 遞迴合併子目錄 JSON、忽略空目錄與頂層舊檔，並在命名空間重複時記錄警告。"""
    zh_dir = tmp_path / "zh_TW"
    (zh_dir / "sub").mkdir(parents=True)
    (tmp_path / "empty_dir").mkdir()
    (tmp_path / "legacy.json").write_text('{"legacy": {"k": "v"}}', encoding="utf-8")
    (zh_dir / "a.json").write_text('{"ns1": {"k1": "first"}}', encoding="utf-8")
    (zh_dir / "sub" / "b.json").write_text(
        '{"ns1": {"k1": "override"}, "ns2": {"k2": "ok"}}',
        encoding="utf-8",
    )

    monkeypatch.setattr(i18n, "_get_locales_dir", lambda: tmp_path)
    clear_cache()

    assert i18n.get_available_locales() == ["zh_TW"]

    with caplog.at_level(logging.WARNING, logger="pocket-agent"):
        loaded = i18n.load_locale("zh_TW")

    assert loaded["ns2"]["k2"] == "ok"
    assert any("Duplicate top-level namespace" in rec.message and "ns1" in rec.message for rec in caplog.records)


def test_mcp_locale_files_symmetric_and_placeholders_aligned():
    """驗證各 MCP 套件專屬 locales/{zh_TW,en_US}.json 完整對稱、佔位符一致，且主程式 mcp/ 已清空。"""
    mcp_locale_dirs = _iter_mcp_locale_dirs()
    assert mcp_locale_dirs, "Expected at least one mcp_servers/<domain>/locales directory"

    for locales_dir in mcp_locale_dirs:
        rel_dir = locales_dir.relative_to(_REPO_ROOT).as_posix()
        json_names = sorted(p.name for p in locales_dir.glob("*.json") if p.is_file())
        assert json_names == ["en_US.json", "zh_TW.json"], (
            f"{rel_dir} must contain only en_US.json and zh_TW.json, got {json_names}"
        )
        zh_flat = _flatten_locale_keys(json.loads((locales_dir / "zh_TW.json").read_text(encoding="utf-8")))
        en_flat = _flatten_locale_keys(json.loads((locales_dir / "en_US.json").read_text(encoding="utf-8")))
        assert set(zh_flat) == set(en_flat), (
            f"{rel_dir} key mismatch: missing={sorted(set(zh_flat) - set(en_flat))}, "
            f"extra={sorted(set(en_flat) - set(zh_flat))}"
        )
        for key, zh_val in zh_flat.items():
            assert _extract_format_fields(zh_val) == _extract_format_fields(en_flat[key]), (
                f"{rel_dir} placeholder mismatch at '{key}'"
            )

    for lang in ("zh_TW", "en_US"):
        legacy_mcp_dir = _LOCALES_DIR / lang / "mcp"
        if legacy_mcp_dir.is_dir():
            leftover = [p.name for p in legacy_mcp_dir.rglob("*.json")]
            assert not leftover, f"Legacy MCP locale files still exist under {legacy_mcp_dir}: {leftover}"


def test_all_literal_t_calls_exist_in_locales():
    """以 AST 分別掃描 src/ 與 mcp_servers/ 中所有字面 t('...') 呼叫，確保無缺鍵或拼寫錯誤。"""
    src_flat = _flatten_locale_keys(_load_locale_tree_strict(_LOCALES_DIR / "zh_TW"))
    mcp_flat = _load_mcp_locale_flat("zh_TW")
    missing_calls: list[str] = []

    for root_name, target_flat in (("src", src_flat), ("mcp_servers", mcp_flat)):
        for py_file in _iter_py_files_under(root_name):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            rel = py_file.relative_to(_REPO_ROOT).as_posix()
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                if not (isinstance(node.func, ast.Name) and node.func.id == "t"):
                    continue
                if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    key = node.args[0].value
                    if key not in target_flat:
                        missing_calls.append(f"{rel}:{node.lineno} -> {key}")

    assert not missing_calls, "Missing i18n keys referenced by t(...):\n" + "\n".join(missing_calls)


def test_no_orphan_locale_keys():
    """以 AST 分別掃描 src/ 與 mcp_servers/ 中的字串常數，偵測未被引用的孤兒語系鍵。"""
    src_flat = _flatten_locale_keys(_load_locale_tree_strict(_LOCALES_DIR / "zh_TW"))
    mcp_flat = _load_mcp_locale_flat("zh_TW")

    def _find_orphans(root_name: str, flat: dict[str, str]) -> list[str]:
        referenced: set[str] = set()
        for py_file in _iter_py_files_under(root_name):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in flat:
                    referenced.add(node.value)
        return sorted(k for k in flat if k not in referenced and not k.startswith(_DYNAMIC_KEY_PREFIXES))

    src_orphans = _find_orphans("src", src_flat)
    mcp_orphans = _find_orphans("mcp_servers", mcp_flat)
    assert not src_orphans, f"Orphan src locale keys found ({len(src_orphans)}): {src_orphans}"
    assert not mcp_orphans, f"Orphan MCP locale keys found ({len(mcp_orphans)}): {mcp_orphans}"


def test_config_exceptions_and_sys_commands_localized(tmp_path: Path):
    """驗證 ConfigManager 例外與 /config 用法訊息隨語系切換（對應 en_US 解鎖畫面）。"""
    from unittest.mock import patch

    from pocket_agent.system.config import (
        AuthException,
        ConfigManager,
        MissingKeyException,
        RequireMasterPasswordException,
    )
    from pocket_agent.system.constants import SECRET_PLACEHOLDER_ENCRYPTED
    from pocket_agent.system.sys_commands import sys_registry

    mgr = ConfigManager(
        config_path=tmp_path / "config.json",
        secrets_path=tmp_path / "secrets.json",
    )
    mgr.json_provider.set("providers.openrouter.api_key", SECRET_PLACEHOLDER_ENCRYPTED)
    mgr.json_provider.save()

    with (
        patch.object(mgr.keyring_provider, "get", return_value=None),
        patch.object(mgr.keyring_provider, "set", return_value=False),
    ):
        set_locale("zh_TW")
        with pytest.raises(AuthException, match="加密庫已鎖定"):
            mgr.get("providers.openrouter.api_key")
        with pytest.raises(MissingKeyException, match="找不到"):
            mgr.get("providers.cerebras.api_key")
        with pytest.raises(RequireMasterPasswordException, match="主密碼"):
            mgr.set_secret("mcp.demo.token", "tok")
        res_zh = sys_registry.execute("/config invalid", None)
        assert res_zh is not None and "用法：" in res_zh.message

        set_locale("en_US")
        with pytest.raises(AuthException, match="unlocking the encrypted vault"):
            mgr.get("providers.openrouter.api_key")
        with pytest.raises(MissingKeyException, match="was not found"):
            mgr.get("providers.cerebras.api_key")
        with pytest.raises(RequireMasterPasswordException, match="master password"):
            mgr.set_secret("mcp.demo.token", "tok")
        res_en = sys_registry.execute("/config invalid", None)
        assert res_en is not None and "Usage:" in res_en.message
