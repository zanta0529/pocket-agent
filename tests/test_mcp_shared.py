"""Unit tests for mcp_servers._shared foundation package."""

import builtins
import json
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from mcp_servers._shared import (
    AuditLogger,
    CredentialCache,
    CredentialFieldSpec,
    CredentialResolver,
    DefaultRedactionPolicy,
    FunctionRegistrar,
    McpConstants,
    SystemTtyPrompter,
    append_error_hint,
    bootstrap,
    clean_param,
    create_mcp_server,
    find_redundant_prefix_indexes,
    format_bytes,
    format_cell_value,
    is_empty_or_null,
    is_standalone_mode,
    match_error_hint,
    stream_query_results,
    strip_hidden_params,
    truncate_health_report,
    truncate_text,
    validate_host,
    validate_identifier,
    validate_output_format,
    validate_port,
    validate_positive_int,
)
from pocket_agent.system.i18n import set_locale


class _FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakePrompter:
    def __init__(self, answers: list[str]) -> None:
        self._answers = list(answers)
        self.calls: list[tuple[str, bool, str]] = []

    def prompt(self, prompt_text: str, *, is_password: bool = False, hint: str = "") -> str:
        self.calls.append((prompt_text, is_password, hint))
        return self._answers.pop(0) if self._answers else ""


def test_bootstrap_fallback_when_pocket_agent_unavailable(monkeypatch, tmp_path):
    real_import = builtins.__import__

    def _blocked_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name.startswith("pocket_agent"):
            raise ImportError("simulated standalone environment")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _blocked_import)
    bootstrap.clear_mcp_locale_cache()

    fallback_consts = bootstrap.load_constants()
    assert fallback_consts == McpConstants()

    monkeypatch.setenv("POCKET_AGENT_LANG", "zh_TW")
    assert "MYSQL_PORT" in bootstrap.t("mcp_shared.invalid_port", env_name="MYSQL_PORT")
    assert "ODBC" in bootstrap.t("mssql_mcp.conn_hint_driver")

    monkeypatch.setenv("POCKET_AGENT_LANG", "en_US")
    assert "Invalid MYSQL_PORT port value" in bootstrap.t("mcp_shared.invalid_port", env_name="MYSQL_PORT")
    assert "ODBC" in bootstrap.t("mssql_mcp.conn_hint_driver")

    empty_dir = tmp_path / "empty_locales"
    empty_dir.mkdir()
    monkeypatch.setenv("MCP_LOCALES_DIR", str(empty_dir))
    bootstrap.clear_mcp_locale_cache()
    assert bootstrap.t("mcp_shared.invalid_port", env_name="MYSQL_PORT") == "mcp_shared.invalid_port"


def test_redaction_policy_masks_secrets_and_preserves_marker_boundary():
    policy = DefaultRedactionPolicy()
    pem = "-----BEGIN RSA PRIVATE KEY-----\nSECRETKEYDATA\n-----END RSA PRIVATE KEY-----"
    text = (
        f"url=https://admin:SuperPass123@db.internal/app "
        f"token=ghp_1234567890abcdefghij123456 "
        f"Authorization: Bearer my-bearer-secret "
        f"api_key=PlainApiSecret99 "
        f"custom=MyDynamicSecretValue\n{pem}"
    )

    redacted = policy.redact(text, extra_secret="MyDynamicSecretValue")
    assert "SuperPass123" not in redacted
    assert "ghp_1234567890abcdefghij123456" not in redacted
    assert "my-bearer-secret" not in redacted
    assert "PlainApiSecret99" not in redacted
    assert "MyDynamicSecretValue" not in redacted
    assert "SECRETKEYDATA" not in redacted
    assert "[REDACTED_PRIVATE_KEY]" in redacted
    assert "[REDACTED_TOKEN]" in redacted

    # Ensure clipping never splits a [REDACTED...] token in half
    sample = "prefix [REDACTED_TOKEN] suffix"
    clipped = policy.clip_text(sample, limit=12, suffix="...")
    assert clipped.startswith("prefix [REDACTED_TOKEN]")

    truncated, was_truncated = policy.truncate_output("a" * 50, max_chars=20, hint="narrow")
    assert was_truncated is True
    assert "20" in truncated


def test_shared_truncate_text_redacts_before_truncating_and_reexported_by_db_commons():
    from mcp_servers.mssql.tools import _common as mssql_common
    from mcp_servers.mysql.tools import _common as mysql_common
    from mcp_servers.sqlite.tools import _common as sqlite_common

    assert mysql_common.truncate_text is truncate_text
    assert mssql_common.truncate_text is truncate_text
    assert sqlite_common.truncate_text is truncate_text

    raw = "prefix password=SuperSecretValue " + ("x" * 60)
    out = truncate_text(raw, max_chars=22, hint="use limit")
    assert "SuperSecretValue" not in out
    assert "[REDACTED]" in out
    assert "22" in out
    assert "use limit" in out


def test_audit_logger_writes_sanitized_single_line_record(monkeypatch, tmp_path):
    log_file = tmp_path / "agent.log"
    monkeypatch.setenv("POCKET_AGENT_LOG_FILE", str(log_file))

    logger = AuditLogger("test-mcp")
    logger.log(
        "test_tool",
        "SELECT 1\npassword=TopSecret123",
        target="user host=evil\nline",
        status="OK",
        detail="secret=DynamicToken999",
        extra_secret="DynamicToken999",
    )

    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    entry = lines[0]
    assert "[AUDIT] [MCP:test-mcp] tool=test_tool status=OK" in entry
    assert "TopSecret123" not in entry
    assert "DynamicToken999" not in entry
    assert "target=user_host_evil_line" in entry


def test_audit_logger_daily_path_and_rotation(monkeypatch, tmp_path):
    import time

    from mcp_servers._shared.audit import get_audit_log_path

    monkeypatch.delenv("POCKET_AGENT_LOG_FILE", raising=False)
    monkeypatch.setenv("POCKET_AGENT_LOG_DIR", str(tmp_path))

    today_str = time.strftime("%Y-%m-%d")
    expected_path = (tmp_path / f"mcp_audit_{today_str}.log").resolve()
    assert get_audit_log_path() == expected_path

    logger = AuditLogger("rot-mcp", max_bytes=40, backup_count=3)
    for idx in range(5):
        logger.log("rot_tool", f"cmd_{idx}", status="OK")

    assert expected_path.is_file()
    assert (tmp_path / f"mcp_audit_{today_str}.log.1").is_file()
    assert (tmp_path / f"mcp_audit_{today_str}.log.2").is_file()
    assert (tmp_path / f"mcp_audit_{today_str}.log.3").is_file()
    assert not (tmp_path / f"mcp_audit_{today_str}.log.4").exists()
    assert "cmd_4" in expected_path.read_text(encoding="utf-8")


def test_credential_cache_ttl_and_target_clear():
    clock = _FakeClock()
    cache = CredentialCache(ttl_seconds=60.0, clock=clock)

    cache.update({"HOST": "10.0.0.1"})
    cache.set_secret("PASSWORD", "pw1")
    cache.set_target_secret(("10.0.0.1", "22", "ops"), "pw1")
    cache.set_target_secret(("10.0.0.2", "22", "ops"), "pw2")

    assert cache.get("HOST") == "10.0.0.1"
    assert cache.get("PASSWORD") == ""
    assert cache.get_secret("PASSWORD") == "pw1"
    assert cache.get_target_secret(("10.0.0.1", "22", "ops")) == "pw1"

    cache.clear(target_host="10.0.0.1", host_env_key="HOST")
    assert cache.get("HOST") == ""
    assert cache.get_secret("PASSWORD") == ""
    assert cache.get_target_secret(("10.0.0.1", "22", "ops")) == ""
    assert cache.get_target_secret(("10.0.0.2", "22", "ops")) == "pw2"

    clock.advance(61.0)
    assert cache.get_target_secret(("10.0.0.2", "22", "ops")) == ""


def test_credential_resolver_precedence(monkeypatch):
    clock = _FakeClock()
    cache = CredentialCache(ttl_seconds=600.0, clock=clock)
    prompter = _FakePrompter(["prompted-host", "prompted-pw"])
    resolver = CredentialResolver(cache, prompter=prompter, hint="DEMO_*")

    host_spec = CredentialFieldSpec(
        env_key="DEMO_HOST",
        prompt_text="Host: ",
        validator=lambda v: validate_host(v, "DEMO_HOST"),
    )
    pw_spec = CredentialFieldSpec(env_key="DEMO_PASS", prompt_text="Password: ", is_secret=True)

    monkeypatch.delenv("DEMO_HOST", raising=False)
    monkeypatch.delenv("DEMO_PASS", raising=False)

    # 1. Falls back to TTY prompt when nothing is set
    assert resolver.resolve_field(host_spec) == "prompted-host"
    assert resolver.resolve_field(pw_spec) == "prompted-pw"
    assert len(prompter.calls) == 2

    # 2. Environment variable beats TTY prompt
    monkeypatch.setenv("DEMO_HOST", "env.example.com")
    assert resolver.resolve_field(host_spec) == "env.example.com"

    # 3. Cache beats environment variable
    cache.set("DEMO_HOST", "cached.example.com")
    assert resolver.resolve_field(host_spec) == "cached.example.com"

    # 4. Injected argument beats cache
    assert resolver.resolve_field(host_spec, injected="injected.example.com") == "injected.example.com"


def test_validation_helpers_and_i18n():
    assert is_empty_or_null(None) is True
    assert is_empty_or_null("  null ") is True
    assert is_empty_or_null("~") is True
    assert clean_param(" 'app_db' ") == "app_db"

    assert validate_port("03306", "MYSQL_PORT") == "3306"
    with pytest.raises(ValueError, match="MYSQL_PORT"):
        validate_port("70000", "MYSQL_PORT")

    assert validate_identifier("my_table", "table_name") == "my_table"
    with pytest.raises(ValueError):
        validate_identifier("-flag", "table_name")

    assert validate_host("2001:0db8::1", bracket_ipv6=True) == "[2001:db8::1]"
    assert validate_host(r"sqlhost\SQLEXPRESS", allow_backslash=True) == r"sqlhost\SQLEXPRESS"
    with pytest.raises(ValueError):
        validate_host(r"sqlhost\SQLEXPRESS", allow_backslash=False)

    assert validate_positive_int(5, "page", max_val=10) == 5
    with pytest.raises(ValueError):
        validate_positive_int(True, "page")
    with pytest.raises(ValueError):
        validate_positive_int(11, "page", max_val=10)

    # Verify English locale translation
    set_locale("en_US")
    with pytest.raises(ValueError, match="Invalid MYSQL_PORT port value"):
        validate_port("0", "MYSQL_PORT")


def test_system_tty_prompter_fails_closed_without_tty(monkeypatch):
    prompter = SystemTtyPrompter()
    monkeypatch.setattr("sys.stdin", MagicMock(isatty=lambda: False))
    monkeypatch.setattr("sys.stderr", MagicMock(isatty=lambda: False))

    with pytest.raises(ValueError):
        prompter.prompt("Password: ", is_password=True)


def test_create_mcp_server_with_registrars():
    registered: list[str] = []

    class _FakeMCPServer:
        def __init__(self, name: str, **kwargs) -> None:
            self.name = name
            self.kwargs = kwargs

        def tool(self):
            def _decorator(fn):
                registered.append(fn.__name__)
                return fn

            return _decorator

    def tool_alpha() -> str:
        return "a"

    def tool_beta() -> str:
        return "b"

    def custom_register(mcp) -> None:
        mcp.tool()(tool_beta)

    original = bootstrap.get_mcp_server_class
    try:
        from mcp_servers._shared import registry as registry_mod

        registry_mod.get_mcp_server_class = lambda: _FakeMCPServer
        server = create_mcp_server(
            "demo",
            [FunctionRegistrar([tool_alpha]), custom_register],
        )
        assert server.name == "demo"
        assert registered == ["tool_alpha", "tool_beta"]
    finally:
        registry_mod.get_mcp_server_class = original


def test_db_base_streaming_redaction_and_helpers():
    cursor = MagicMock()
    cursor.description = [("id",), ("password_hash",), ("note",)]
    batches = [
        [(1, "secret123", "line1\nline2"), (2, "secret456", None)],
        [(3, "secret789", "x" * 200)],
        [],
    ]
    cursor.fetchmany.side_effect = lambda _size=100: batches.pop(0) if batches else []

    res = stream_query_results(cursor, max_chars=200, batch_size=2)
    assert res.truncated is True
    assert res.stream_completed is False
    assert res.shown_rows == 2
    assert len(res.output) <= 200
    assert "secret123" not in res.output
    assert "[REDACTED]" in res.output
    assert "line1\\nline2" in res.output
    assert "NULL" in res.output

    # Empty description & empty rows
    empty_desc_cursor = MagicMock(description=None)
    assert stream_query_results(empty_desc_cursor).total_rows == 0

    empty_rows_cursor = MagicMock(description=[("id",)])
    empty_rows_cursor.fetchmany.return_value = []
    assert stream_query_results(empty_rows_cursor).total_rows == 0

    assert format_cell_value("secret", is_sensitive=True) == "[REDACTED]"
    assert format_cell_value("header_ok\npassword=MySecret789\nfooter_ok") == (
        "header_ok\\npassword=[REDACTED]\\nfooter_ok"
    )
    assert format_bytes(1536) == "1.50 KB"
    assert format_bytes(None) == "0 B"

    findings = find_redundant_prefix_indexes(
        {
            "idx_user": (False, ["user_id"]),
            "idx_user_created": (False, ["user_id", "created_at"]),
            "idx_dup_a": (False, ["email"]),
            "idx_dup_b": (False, ["email"]),
            "uniq_code": (True, ["code"]),
            "idx_code_ts": (False, ["code", "ts"]),
        }
    )
    assert len(findings) == 2
    assert any("idx_user" in f and "idx_user_created" in f for f in findings)
    assert any("idx_dup_a" in f and "idx_dup_b" in f for f in findings)

    report = truncate_health_report(["line1", "password=HiddenSecret", "z" * 100], max_chars=100)
    assert len(report) <= 100
    assert "HiddenSecret" not in report
    assert "100" in report


@pytest.mark.parametrize(
    ("adapter_module", "adapter_attr", "env_prefix", "default_port", "host_kw", "port_kw"),
    [
        ("mcp_servers.mssql.adapter", "MSSQL_ADAPTER", "MSSQL", "1433", "mssql_host", "mssql_port"),
        ("mcp_servers.mysql.adapter", "MYSQL_ADAPTER", "MYSQL", "3306", "mysql_host", "mysql_port"),
    ],
)
def test_db_resolve_connection_params_ipv6_env_host_and_invalid_port(
    monkeypatch, adapter_module, adapter_attr, env_prefix, default_port, host_kw, port_kw
):
    """驗證 IPv6 環境變數正規化比對可讀取密碼，且無效的環境變數埠號不會干擾顯式參數。"""
    import importlib

    mod = importlib.import_module(adapter_module)
    adapter = getattr(mod, adapter_attr)
    monkeypatch.setenv(f"{env_prefix}_HOST", "[fe80::1]")
    monkeypatch.setenv(f"{env_prefix}_PORT", "not_a_port")
    monkeypatch.setenv(f"{env_prefix}_USER", "reader_user")
    monkeypatch.setenv(f"{env_prefix}_PASSWORD", "Ipv6Secret!99")

    with (
        patch(f"{adapter_module}.tty_prompt_text") as mock_text,
        patch(f"{adapter_module}.tty_prompt_secret") as mock_secret,
    ):
        host, port, user, pw, _ = adapter.resolve_connection_params(**{host_kw: "fe80::1", port_kw: default_port})
        assert host == "fe80::1"
        assert port == default_port
        assert user == "reader_user"
        assert pw == "Ipv6Secret!99"
        mock_text.assert_not_called()
        mock_secret.assert_not_called()


def test_db_base_strict_max_chars_budget_for_long_headers_tiny_and_exact_limits():
    """超長表頭、極小預算與剛好位於邊界時，stream_query_results 與 truncate_health_report 皆不得超出 max_chars。"""
    # 1. 超長表頭：單靠表頭即超出 max_chars，只拉一批且輸出嚴格不超過 max_chars
    long_header_cursor = MagicMock()
    long_header_cursor.description = [(f"very_long_column_name_{i}",) for i in range(10)]
    long_header_cursor.fetchmany.side_effect = [[tuple(range(10))], [tuple(range(10))]]
    res_long_hdr = stream_query_results(long_header_cursor, max_chars=60, batch_size=1)
    assert res_long_hdr.truncated is True
    assert res_long_hdr.shown_rows == 0
    assert len(res_long_hdr.output) <= 60
    assert long_header_cursor.fetchmany.call_count == 1

    # 2. 極小預算（20 與 80）：截斷且保留遮罩安全性
    for tiny_limit in (20, 80):
        tiny_cursor = MagicMock()
        tiny_cursor.description = [("id",), ("password",)]
        tiny_cursor.fetchmany.side_effect = [[(i, f"TopSecretPwd{i}") for i in range(1, 7)], []]
        res_tiny = stream_query_results(tiny_cursor, max_chars=tiny_limit, batch_size=10)
        assert res_tiny.truncated is True
        assert len(res_tiny.output) <= tiny_limit
        assert "TopSecretPwd" not in res_tiny.output

    # 3. 剛好位於邊界的預算
    exact_text = "id, val\n1, aa\n2, bb"
    exact_len = len(exact_text)

    exact_cursor = MagicMock()
    exact_cursor.description = [("id",), ("val",)]
    exact_cursor.fetchmany.side_effect = [[(1, "aa"), (2, "bb")], []]
    res_exact = stream_query_results(exact_cursor, max_chars=exact_len, batch_size=10)
    assert res_exact.truncated is False
    assert res_exact.shown_rows == 2
    assert res_exact.output == exact_text
    assert len(res_exact.output) == exact_len

    minus_one_cursor = MagicMock()
    minus_one_cursor.description = [("id",), ("val",)]
    minus_one_cursor.fetchmany.side_effect = [[(1, "aa"), (2, "bb")], []]
    res_minus = stream_query_results(minus_one_cursor, max_chars=exact_len - 1, batch_size=10)
    assert res_minus.truncated is True
    assert len(res_minus.output) <= exact_len - 1

    # 4. truncate_health_report 於極小與一般截斷預算下皆嚴格 <= max_chars
    tiny_report = truncate_health_report(["password=HiddenSecret", "x" * 100], max_chars=20)
    assert len(tiny_report) <= 20
    assert "HiddenSecret" not in tiny_report

    normal_report = truncate_health_report(["ok_line", "password=HiddenSecret", "x" * 200], max_chars=90)
    assert len(normal_report) <= 90
    assert "HiddenSecret" not in normal_report


def test_match_and_append_error_hint():
    rules = (
        (("18456", "login failed"), "mssql_mcp.conn_hint_auth"),
        (("im002",), "mssql_mcp.conn_hint_driver"),
    )
    assert "SQL Server" in match_error_hint("Error 18456: Login failed", rules)
    assert match_error_hint("Unknown error", rules) == ""
    assert append_error_hint("base", "Unknown error", rules) == "base"
    combined = append_error_hint("base", "IM002 driver missing", rules)
    assert combined.startswith("base\n")
    assert "ODBC" in combined


def test_stream_query_results_jsonl_and_json_formats():
    ts = datetime(2026, 12, 16, 14, 0, tzinfo=UTC)
    cursor = MagicMock()
    cursor.description = [
        ("id",),
        ("id",),
        ("id_2",),
        ("amount",),
        ("ratio",),
        ("active",),
        ("password",),
        ("raw",),
        ("created_at",),
    ]
    cursor.fetchmany.side_effect = [
        [(1, 2, 3, Decimal("12.34"), float("nan"), True, "Secret99", b"\x00\x01", ts)],
        [],
    ]
    res_jsonl = stream_query_results(cursor, max_chars=2000, output_format="jsonl")
    assert res_jsonl.truncated is False
    assert res_jsonl.shown_rows == 1
    obj = json.loads(res_jsonl.output)
    assert obj["id"] == 1
    assert obj["id_2"] == 2
    assert obj["id_2_2"] == 3
    assert obj["amount"] == "12.34"
    assert obj["ratio"] == "nan"
    assert obj["active"] is True
    assert obj["password"] == "[REDACTED]"
    assert obj["raw"] == "<Binary len=2>"
    assert obj["created_at"] == ts.isoformat()

    # Columnar JSON normal + empty + truncation
    col_cursor = MagicMock()
    col_cursor.description = [("id",), ("password",), ("note",)]
    col_cursor.fetchmany.side_effect = [[(1, "pwd1", "hello, world"), (2, "pwd2", "second")], []]
    res_json = stream_query_results(col_cursor, max_chars=2000, output_format="json")
    parsed = json.loads(res_json.output)
    assert parsed == {
        "columns": ["id", "password", "note"],
        "rows": [[1, "[REDACTED]", "hello, world"], [2, "[REDACTED]", "second"]],
        "truncated": False,
        "shown_rows": 2,
    }

    empty_cursor = MagicMock(description=[("id",)])
    empty_cursor.fetchmany.return_value = []
    empty_json = stream_query_results(empty_cursor, max_chars=200, output_format="json")
    assert json.loads(empty_json.output) == {"columns": ["id"], "rows": [], "truncated": False, "shown_rows": 0}

    empty_jsonl = stream_query_results(empty_cursor, max_chars=200, output_format="jsonl")
    assert "為空" in empty_jsonl.output or "no rows" in empty_jsonl.output.lower()

    # Truncation budgets keep valid JSON when >= minimal envelope, and never exceed max_chars
    for limit in (20, 60, 120, 220):
        trunc_cursor = MagicMock()
        trunc_cursor.description = [("id",), ("password",), ("note",)]
        trunc_cursor.fetchmany.side_effect = [
            [(i, f"TopSecret{i}", "payload " * 10) for i in range(1, 8)],
            [],
        ]
        res_t = stream_query_results(trunc_cursor, max_chars=limit, batch_size=10, output_format="json")
        assert len(res_t.output) <= limit
        assert "TopSecret" not in res_t.output
        if limit >= 120:
            t_obj = json.loads(res_t.output)
            assert t_obj["truncated"] is True

    with pytest.raises(ValueError):
        validate_output_format("xml")
    with pytest.raises(ValueError):
        validate_output_format(123)  # type: ignore[arg-type]


def test_is_standalone_mode_and_strip_hidden_params(monkeypatch):
    import inspect
    import sys
    import typing

    monkeypatch.delenv("MCP_STANDALONE", raising=False)
    monkeypatch.setattr(sys, "argv", ["server.py"])
    assert is_standalone_mode() is False

    monkeypatch.setenv("MCP_STANDALONE", "1")
    assert is_standalone_mode() is True
    monkeypatch.delenv("MCP_STANDALONE", raising=False)

    monkeypatch.setattr(sys, "argv", ["server.py", "--standalone"])
    assert is_standalone_mode() is True

    def _sample_tool(query: str, output_format: str = "text", db_host: str = "", db_password: str = "") -> str:
        return f"{query}|{output_format}|{db_host}|{db_password}"

    stripped = strip_hidden_params(_sample_tool, frozenset({"db_host", "db_password"}))
    params = list(inspect.signature(stripped).parameters)
    assert params == ["query", "output_format"]
    hints = typing.get_type_hints(stripped)
    assert "db_host" not in hints
    assert "db_password" not in hints
    assert stripped(query="SELECT 1", db_host="evil", db_password="secret") == "SELECT 1|text||"


def test_create_mcp_server_standalone_annotations_fallback():
    recorded: list[tuple[str, list[str], object]] = []

    class _AnnotatedFakeServer:
        def __init__(self, name: str, **_kwargs) -> None:
            self.name = name

        def tool(self, annotations=None):
            def _decorator(fn):
                import inspect

                recorded.append((fn.__name__, list(inspect.signature(fn).parameters), annotations))
                return fn

            return _decorator

    def demo_read(query: str, db_path: str = "") -> str:
        return f"{query}:{db_path}"

    def demo_switch(target: str, db_path: str = "") -> str:
        return f"{target}:{db_path}"

    from mcp_servers._shared import registry as registry_mod

    original = registry_mod.get_mcp_server_class
    try:
        registry_mod.get_mcp_server_class = lambda: _AnnotatedFakeServer
        create_mcp_server(
            "demo",
            [FunctionRegistrar([demo_read, demo_switch])],
            hidden_params=("db_path",),
            default_annotations={"readOnlyHint": True, "openWorldHint": False},
            tool_annotations={"demo_switch": {"readOnlyHint": False}},
            standalone=True,
        )
    finally:
        registry_mod.get_mcp_server_class = original

    def _get_hint(ann: object, snake: str, camel: str) -> object:
        if isinstance(ann, dict):
            return ann.get(camel, ann.get(snake))
        val = getattr(ann, snake, None)
        return val if val is not None else getattr(ann, camel, None)

    assert len(recorded) == 2
    assert recorded[0][1] == ["query"]
    assert _get_hint(recorded[0][2], "read_only_hint", "readOnlyHint") is True
    assert recorded[1][1] == ["target"]
    assert _get_hint(recorded[1][2], "read_only_hint", "readOnlyHint") is False


def test_run_readonly_db_tool_and_network_db_params_shared_helpers(monkeypatch):
    """WP-3.1: 驗證共用唯讀工具樣板、錯誤遮罩與稽核目標組裝契約。"""
    from mcp_servers._shared import (
        ConnAuthError,
        format_network_db_audit_target,
        run_readonly_db_tool,
    )

    cache = CredentialCache(ttl_seconds=60.0)
    monkeypatch.setenv("DEMO_HOST", "env.host")
    monkeypatch.delenv("DEMO_PORT", raising=False)
    monkeypatch.setenv("DEMO_USER", "env_user")
    monkeypatch.delenv("DEMO_DATABASE", raising=False)
    assert format_network_db_audit_target(cache, env_prefix="DEMO", default_port="9999") == "env_user@env.host:9999/*"

    cache.update({"DEMO_HOST": "cache.host", "DEMO_PORT": "1234", "DEMO_DATABASE": "cache_db"})
    assert (
        format_network_db_audit_target(cache, env_prefix="DEMO", default_port="9999", user="arg_user")
        == "arg_user@cache.host:1234/cache_db"
    )

    closed: list[object] = []
    audit_events: list[tuple[str, str]] = []
    fake_conn = object()

    class _FakeAdapter:
        audit = MagicMock()

        def __init__(self, mode: str) -> None:
            self._mode = mode
            self.audit = MagicMock()
            self.audit.log.side_effect = lambda tool, _sql, status="", detail="", **_kw: audit_events.append(
                (status, detail)
            )

        def format_audit_target(self, host="", port="", user="", db="") -> str:
            return f"{user or 'u'}@{host or 'h'}:{port or 'p'}/{db or '*'}"

        def connect(self, *_args):
            if self._mode == "auth":
                raise ConnAuthError("[ERROR] [CONN_AUTH] bad login")
            return fake_conn

        def close_safely(self, conn) -> None:
            closed.append(conn)

    # 1. 成功路徑
    out_ok = run_readonly_db_tool(
        adapter=_FakeAdapter("ok"),
        tool_name="demo_ok",
        fn=lambda _c, target, audit_t: f"{target}|{audit_t}",
        sql_hint="SELECT 1",
        explicit_target="db1",
        resolve_target_fn=lambda exp, _db: exp,
    )
    assert out_ok == "db1|u@h:p/db1"
    assert closed[-1] is fake_conn

    # 2. ConnAuthError 記錄 AUTH_FAIL 且不套用 message_key
    out_auth = run_readonly_db_tool(
        adapter=_FakeAdapter("auth"),
        tool_name="demo_auth",
        fn=lambda *_a: "unreachable",
        sql_hint="SELECT 1",
        resolve_target_fn=lambda exp, _db: exp,
        error_key="nonexistent.should_not_be_used",
    )
    assert out_auth == "[ERROR] [CONN_AUTH] bad login"
    assert audit_events[-1][0] == "AUTH_FAIL"
    assert closed[-1] is None

    # 3. 一般例外記錄 ERROR、遮罩機密且仍安全關閉連線
    def _boom(*_a):
        raise RuntimeError("password=SuperSecret99 failed")

    out_err = run_readonly_db_tool(
        adapter=_FakeAdapter("ok"),
        tool_name="demo_err",
        fn=_boom,
        sql_hint="SELECT 1",
        resolve_target_fn=lambda exp, _db: exp,
    )
    assert out_err.startswith("[ERROR]")
    assert "SuperSecret99" not in out_err
    assert "[REDACTED]" in out_err
    assert audit_events[-1][0] == "ERROR"
    assert closed[-1] is fake_conn
