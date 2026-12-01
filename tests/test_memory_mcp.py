"""Unit tests for hardened Memory MCP server."""

import json

import pytest

from mcp_servers import memory_mcp
from mcp_servers.memory import policy as mem_policy
from mcp_servers.memory import store as mem_store
from pocket_agent.system.i18n import set_locale


@pytest.fixture(autouse=True)
def _isolate_memory_env(monkeypatch, tmp_path):
    base_dir = tmp_path / "pa_home"
    ws_a = tmp_path / "workspace_alpha"
    ws_a.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MEMORY_BASE_DIR", str(base_dir))
    monkeypatch.setenv("MEMORY_WORKSPACE", str(ws_a))
    monkeypatch.setenv("POCKET_AGENT_LOG_FILE", str(tmp_path / "agent.log"))
    monkeypatch.delenv("MEMORY_ENABLED", raising=False)
    set_locale("zh_TW")


def test_memory_workspace_isolation_and_global_override(monkeypatch, tmp_path):
    ws_a = tmp_path / "workspace_alpha"
    ws_b = tmp_path / "workspace_beta"
    ws_b.mkdir(parents=True, exist_ok=True)

    out_ws = memory_mcp.memory_store_fact("build_cmd", "pytest tests/")
    assert "[workspace]" in out_ws

    out_global = memory_mcp.memory_store_fact("preferred_lang", "zh_TW", scope="global")
    assert "[global]" in out_global

    out_shared_a = memory_mcp.memory_store_fact("shared_key", "value_from_alpha", scope="workspace")
    assert "[workspace]" in out_shared_a
    memory_mcp.memory_store_fact("shared_key", "value_from_global", scope="global")

    # Workspace A 查詢 all 時，同名鍵由當前工作區優先覆蓋
    search_a = memory_mcp.memory_search("shared_key", scope="all")
    assert "[workspace] shared_key: value_from_alpha" in search_a
    assert "value_from_global" not in search_a

    # 切換到 Workspace B：Alpha 的工作區記憶完全不可見，僅能看見 global
    monkeypatch.setenv("MEMORY_WORKSPACE", str(ws_b))
    assert str(ws_a) != str(ws_b)
    ctx_b = memory_mcp.memory_retrieve_context(scope="workspace")
    assert "沒有任何紀錄" in ctx_b
    assert "build_cmd" not in ctx_b

    search_b_all = memory_mcp.memory_search("build_cmd", scope="all")
    assert "找不到相符的記憶項目" in search_b_all

    search_b_shared = memory_mcp.memory_search("shared_key", scope="all")
    assert "[global] shared_key: value_from_global" in search_b_shared
    assert "value_from_alpha" not in search_b_shared

    lang_b = memory_mcp.memory_search("preferred_lang", scope="all")
    assert "[global] preferred_lang: zh_TW" in lang_b


def test_memory_update_overwrites_old_value_and_delete(tmp_path):
    first = memory_mcp.memory_store_fact("api_version", "v1")
    assert "已成功儲存記憶" in first

    second = memory_mcp.memory_store_fact("api_version", "v2")
    assert "已更新記憶" in second

    search_res = memory_mcp.memory_search("api_version")
    assert "v2" in search_res
    assert "v1" not in search_res

    ctx_res = memory_mcp.memory_retrieve_context(scope="workspace")
    assert "v2" in ctx_res
    assert "v1" not in ctx_res

    del_ok = memory_mcp.memory_delete_fact("api_version")
    assert "已從記憶範圍「workspace」刪除記憶：api_version" in del_ok
    del_missing = memory_mcp.memory_delete_fact("api_version")
    assert "找不到記憶項目" in del_missing

    # 確認沒有殘留 .tmp 暫存檔
    base_dir = tmp_path / "pa_home"
    assert list(base_dir.rglob("*.tmp")) == []


@pytest.mark.parametrize("disabled_val", ["false", "0", "off", "NO"])
def test_memory_opt_out_disables_all_operations(monkeypatch, tmp_path, disabled_val):
    monkeypatch.setenv("MEMORY_ENABLED", disabled_val)

    for out in (
        memory_mcp.memory_store_fact("k", "v"),
        memory_mcp.memory_search("k"),
        memory_mcp.memory_retrieve_context(),
        memory_mcp.memory_delete_fact("k"),
    ):
        assert "MEMORY_ENABLED" in out

    assert not (tmp_path / "pa_home").exists()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("api_key", "normal_text_value"),
        ("db_password", "normal_text_value"),
        ("note", "token=ghp_1234567890abcdefghijklmnop"),
        ("note", "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA\n-----END RSA PRIVATE KEY-----"),
        ("note", "postgres://admin:SecretPass@10.0.0.5:5432/prod"),
    ],
)
def test_memory_blocks_secrets_on_write_and_audits(tmp_path, key, value):
    out = memory_mcp.memory_store_fact(key, value)
    assert out.startswith("[ERROR] 安全攔截")

    audit_text = (tmp_path / "agent.log").read_text(encoding="utf-8")
    assert "[AUDIT] [MCP:memory] tool=memory_store_fact status=BLOCKED" in audit_text
    assert "SecretPass" not in audit_text
    assert "ghp_1234567890" not in audit_text


def test_memory_audit_records_metadata_without_payload(monkeypatch, tmp_path):
    key = "private-memory-key"
    value = "private-memory-value"
    invalid_scope = "private-invalid-scope"
    error_detail = "private-storage-error"
    query = "private-search-query"

    assert memory_mcp.memory_store_fact(key, value).startswith("已成功")
    memory_mcp.memory_search(query)
    assert memory_mcp.memory_delete_fact(key, scope=invalid_scope).startswith("[ERROR]")

    def fail_put(*_args: object) -> bool:
        raise OSError(error_detail)

    monkeypatch.setattr(mem_store.JsonMemoryStore, "put", fail_put)
    assert memory_mcp.memory_store_fact(key, value).startswith("[ERROR]")

    audit_text = (tmp_path / "agent.log").read_text(encoding="utf-8")
    assert "tool=memory_store_fact status=OK target=workspace" in audit_text
    assert "tool=memory_store_fact status=ERROR" in audit_text
    assert "tool=memory_delete_fact status=ERROR" in audit_text
    assert "tool=memory_search status=OK target=all" in audit_text
    for payload in (key, value, invalid_scope, error_detail, query):
        assert payload not in audit_text


def test_memory_redacts_legacy_or_manual_secrets_on_read(tmp_path):
    ws_dir = tmp_path / "workspace_alpha"
    slug = mem_store.compute_workspace_slug(ws_dir)
    mem_file = tmp_path / "pa_home" / "workspaces" / slug / "memory.json"
    mem_file.parent.mkdir(parents=True, exist_ok=True)
    mem_file.write_text(
        json.dumps(
            {
                "version": 1,
                "entries": {
                    "leaked_note": {
                        "value": "use ghp_1234567890abcdefghijklmnop for auth",
                        "updated_at": "2026-12-01T00:00:00Z",
                    },
                },
            },
        ),
        encoding="utf-8",
    )

    search_out = memory_mcp.memory_search("auth")
    assert "ghp_1234567890" not in search_out
    assert "[REDACTED_TOKEN]" in search_out

    list_out = memory_mcp.memory_retrieve_context(scope="workspace")
    assert "ghp_1234567890" not in list_out
    assert "[REDACTED_TOKEN]" in list_out


def test_memory_limits_validation_corrupt_json_and_zero_hit_privacy(monkeypatch, tmp_path):
    monkeypatch.setattr(mem_policy, "MAX_ENTRIES_PER_SCOPE", 2)
    assert memory_mcp.memory_store_fact("k1", "v1").startswith("已成功")
    assert memory_mcp.memory_store_fact("k2", "v2").startswith("已成功")
    over = memory_mcp.memory_store_fact("k3", "v3")
    assert over.startswith("[ERROR]") and "2 筆" in over

    # 零命中搜尋不得回顯敏感查詢字串
    zero = memory_mcp.memory_search("SENSITIVE_QUERY_XYZ_999")
    assert "找不到相符的記憶項目" in zero
    assert "SENSITIVE_QUERY_XYZ_999" not in zero

    # 參數驗證邊界
    assert memory_mcp.memory_search("v1", top_k=0).startswith("[ERROR]")
    assert memory_mcp.memory_search("v1", top_k=99).startswith("[ERROR]")
    assert memory_mcp.memory_store_fact("k1", "v1", scope="other").startswith("[ERROR]")
    assert memory_mcp.memory_store_fact("bad\nkey", "v1").startswith("[ERROR]")

    # 截斷保護
    monkeypatch.setattr(mem_policy, "MAX_OUTPUT_CHARS", 80)
    memory_mcp.memory_store_fact("k1", "X" * 200)
    truncated = memory_mcp.memory_retrieve_context(scope="workspace")
    assert "輸出已截斷" in truncated

    # 損毀 JSON 容錯不崩潰
    ws_dir = tmp_path / "workspace_alpha"
    slug = mem_store.compute_workspace_slug(ws_dir)
    mem_file = tmp_path / "pa_home" / "workspaces" / slug / "memory.json"
    mem_file.write_text("{corrupt json", encoding="utf-8")
    assert "沒有任何紀錄" in memory_mcp.memory_retrieve_context(scope="workspace")


def test_memory_i18n_en_us_locale():
    set_locale("en_US")
    stored = memory_mcp.memory_store_fact("framework", "Click")
    assert stored == "Memory saved [workspace]: framework = Click"
    found = memory_mcp.memory_search("Click")
    assert "Found 1 most relevant memories in scope 'all':" in found
    deleted = memory_mcp.memory_delete_fact("framework")
    assert deleted == "Deleted memory from scope 'workspace': framework"
