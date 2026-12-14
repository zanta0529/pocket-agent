"""RHEL 行為邊界回歸；不連線，也不使用真實憑證。"""

import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from mcp_servers import rhel_mcp
from mcp_servers.rhel import security as rhel_security
from mcp_servers.rhel import ssh_client as rhel_ssh


@pytest.mark.parametrize(
    "content",
    [
        "psk=synthetic-value",
        "password: |\n  synthetic-value\npublic: yes",
        'password: "synthetic-value\ncontinued',
        "password\nsynthetic-value",
        "password: first-part\n  synthetic-value",
        "-----BEGIN PRIVATE KEY-----\nsynthetic-value",
        "https://user:synthetic-value@example.invalid/",
    ],
)
def test_sensitive_values_never_leave_output(content: str) -> None:
    assert "synthetic-value" not in rhel_security.redact_and_truncate(content)


@pytest.mark.parametrize("content", ["public\x00value", "public\ufffdvalue", "public\x1bvalue"])
def test_non_text_output_is_discarded(content: str) -> None:
    result = rhel_security.redact_and_truncate(content)
    assert result.startswith("[ERROR]")
    assert "public" not in result


def test_closed_quoted_value_does_not_discard_public_fields() -> None:
    result = rhel_security.redact_and_truncate('host=example\npassword="synthetic-value"\nport=22')
    assert "host=example" in result
    assert "port=22" in result
    assert "synthetic-value" not in result


def test_same_path_policy_for_file_and_directory() -> None:
    file_guard = rhel_security.remote_path_guard("/srv/app/config", directory=False)
    dir_guard = rhel_security.remote_path_guard("/srv/app", directory=True)
    for guard in (file_guard, dir_guard):
        assert 'case "$lower"' in guard
        assert "LC_ALL=C tr" in guard
        assert "*secret*" in guard
        assert 'case "$real"' in guard
    assert '[ -f "$real" ]' in file_guard
    assert '[ -d "$real" ]' in dir_guard


def test_netrc_rejected_before_connection() -> None:
    with patch.object(rhel_ssh, "run_remote") as remote:
        assert rhel_mcp.rhel_read_config("/srv/app/.netrc").startswith("[ERROR]")
    remote.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    ["credential = synthetic-value", "redis-cli -a synthetic-value", "SELINUX=synthetic-value"],
)
def test_config_summary_rejects_unapproved_output(payload: str) -> None:
    with patch.object(rhel_ssh, "run_remote", return_value=payload):
        result = rhel_mcp.rhel_read_config("/etc/selinux/config", max_lines=1)
    assert result.startswith("[ERROR]")
    assert "synthetic-value" not in result


def test_permission_denied_preserves_credentials() -> None:
    try:
        rhel_ssh.CREDS_CACHE.set("RHEL_SSH_PASSWORD", "synthetic-value")
        with (
            patch.object(rhel_ssh, "build_ssh_args", return_value=(["ssh"], "", 3)),
            patch.object(
                rhel_ssh,
                "run_with_askpass",
                return_value=subprocess.CompletedProcess([], 1, "", "Permission denied"),
            ),
        ):
            result = rhel_ssh.run_remote("query")
        assert "CONN_AUTH" not in result
        assert rhel_ssh.CREDS_CACHE.get("RHEL_SSH_PASSWORD") == "synthetic-value"
    finally:
        rhel_ssh.clear_creds_cache()


def test_unexpected_exception_does_not_echo_raw_payload() -> None:
    with patch.object(rhel_ssh, "build_ssh_args", side_effect=RuntimeError("synthetic-value")):
        assert "synthetic-value" not in rhel_ssh.run_remote("query")


def test_diagnostic_wrapper_drains_instead_of_early_pipe_close() -> None:
    with patch.object(rhel_ssh, "run_remote", return_value="OK") as remote:
        rhel_mcp.rhel_network_connections()
    script = shlex.split(rhel_security.diagnostic_command(remote.call_args.args[0]))[2]
    assert "set -E -o pipefail" in script
    assert "sed -n '1,60p'" in script
    assert "head -n" not in script
    assert "trap " in script
    assert " ERR;" in script


@pytest.mark.skipif(os.name == "nt" or shutil.which("bash") is None, reason="需 POSIX Bash")
def test_shell_pipeline_failure_is_reported_even_if_last_section_succeeds() -> None:
    command = rhel_security.diagnostic_command("false | sed -n '1,20p'; printf public")
    result = subprocess.run(shlex.split(command), capture_output=True, text=True, timeout=3)
    assert result.stdout == "public"
    assert "[ERROR]" in result.stderr


@pytest.mark.skipif(os.name == "nt" or shutil.which("bash") is None, reason="需 POSIX Bash")
def test_real_path_guard_rejects_uppercase_sensitive_symlink(tmp_path: Path, monkeypatch) -> None:
    sensitive = tmp_path / "SECRET"
    sensitive.mkdir()
    (sensitive / "config").write_text("synthetic-value", encoding="utf-8")
    alias = tmp_path / "public.conf"
    alias.symlink_to(sensitive / "config")
    monkeypatch.setattr(rhel_security, "_ALLOWED_CONFIG_PREFIXES", (str(tmp_path) + "/",))
    command = rhel_security.remote_path_guard(str(alias), directory=False) + 'cat -- "$real"'
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=3)
    assert result.returncode != 0
    assert "synthetic-value" not in result.stdout


@pytest.mark.skipif(
    os.name == "nt" or not hasattr(os, "mkfifo") or shutil.which("bash") is None,
    reason="需 POSIX FIFO 與 Bash",
)
def test_real_path_guard_rejects_fifo_before_open(tmp_path: Path, monkeypatch) -> None:
    fifo = tmp_path / "stream"
    os.mkfifo(fifo)
    monkeypatch.setattr(rhel_security, "_ALLOWED_CONFIG_PREFIXES", (str(tmp_path) + "/",))
    command = rhel_security.remote_path_guard(str(fifo), directory=False) + 'cat -- "$real"'
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=3)
    assert result.returncode != 0
    assert "不支援的檔案類型" in result.stdout


@pytest.mark.parametrize(
    "payload",
    [
        '{"PRIORITY":"3","MESSAGE":"synthetic-value"}',
        '{"PRIORITY":"3","EXTRA":"synthetic-value"}',
    ],
)
def test_journal_only_returns_counts(payload: str) -> None:
    with patch.object(rhel_ssh, "run_remote_with_meta", return_value=(payload, False)) as remote:
        result = rhel_mcp.rhel_query_journal()
    assert "synthetic-value" not in result
    assert '"sample_count": 1' in result
    assert "--output-fields=PRIORITY" in remote.call_args.args[0]


@pytest.mark.parametrize("payload", ["synthetic-value", "[]", '{"PRIORITY":[]}', "[ERROR] synthetic-value"])
def test_journal_rejects_invalid_output_without_echo(payload: str) -> None:
    with patch.object(rhel_ssh, "run_remote_with_meta", return_value=(payload, False)):
        result = rhel_mcp.rhel_query_journal()
    assert result.startswith("[ERROR]")
    assert "synthetic-value" not in result


def test_service_command_excludes_logs_and_execution_properties() -> None:
    with patch.object(rhel_ssh, "run_remote", return_value="ActiveState=active") as remote:
        rhel_mcp.rhel_service_status("sshd.service")
    command = remote.call_args.args[0]
    assert "systemctl show" in command
    assert "systemctl status" not in command
    assert "ExecStart" not in command
    assert "Environment" not in command


def test_cron_and_security_commands_do_not_return_raw_sources() -> None:
    with patch.object(rhel_ssh, "run_remote", return_value="OK") as remote:
        rhel_mcp.rhel_cron_and_timers()
        cron_command = remote.call_args.args[0]
        rhel_mcp.rhel_security_status()
        security_command = remote.call_args.args[0]
    assert "cat /etc/crontab" not in cron_command
    assert "system_crontab_entries=" in cron_command
    assert "ls -la" not in cron_command
    assert "ausearch" not in security_command
    assert "journalctl -t" not in security_command
    assert "dnf updateinfo" not in security_command
    assert "[UNSUPPORTED] 安全更新查詢已停用" in security_command


def test_rpm_verification_never_executes_scripts_or_returns_paths() -> None:
    with patch.object(rhel_ssh, "run_remote", return_value="OK") as remote:
        rhel_mcp.rhel_package_info("synthetic-package", verify_integrity=True)
    command = remote.call_args.args[0]
    assert "rpm -V --noscripts synthetic-package" in command
    assert "rpm -ql" not in command
    assert "if rpm -V" in command


def test_empty_journal_has_zero_sample_count() -> None:
    with patch.object(rhel_ssh, "run_remote_with_meta", return_value=("(沒有輸出)", False)):
        result = rhel_mcp.rhel_query_journal()
    assert '"sample_count": 0' in result


def test_directory_listing_is_rejected_before_connection() -> None:
    with patch.object(rhel_ssh, "run_remote") as remote:
        result = rhel_mcp.rhel_list_directory("/etc", show_selinux=True)
    assert result.startswith("[ERROR]")
    remote.assert_not_called()


def test_container_status_safe_readonly_guards_and_fields() -> None:
    with patch.object(rhel_ssh, "run_remote", return_value="OK") as remote:
        result = rhel_mcp.rhel_container_status()
    assert result == "OK"
    command = remote.call_args.args[0]
    assert "systemctl is-active --quiet docker.service" in command
    assert "/run/podman/podman.sock" in command
    assert "--format 'table {{.ID}}\\t{{.Image}}\\t{{.State}}\\t{{.Status}}\\t{{.Ports}}'" in command
    assert "docker inspect" not in command
    assert "podman inspect" not in command
    assert "{{.Command}}" not in command


def test_selinux_context_and_cert_expiry_security_guards() -> None:
    with patch.object(rhel_ssh, "run_remote", return_value="OK") as remote:
        rhel_mcp.rhel_selinux_context("/etc/selinux/config")
    cmd = remote.call_args.args[0]
    assert "realpath -e -- /etc/selinux/config" in cmd
    assert 'ls -dZ -- "$real"' in cmd

    with patch.object(rhel_ssh, "run_remote") as remote:
        assert rhel_mcp.rhel_cert_expiry("/etc/pki/tls/private").startswith("[ERROR]")
        assert rhel_mcp.rhel_cert_expiry("/etc/pki/tls/certs/../private").startswith("[ERROR]")
        assert rhel_mcp.rhel_cert_expiry("/home/admin/certs").startswith("[ERROR]")
    remote.assert_not_called()


def test_package_info_excludes_dnf_fallback() -> None:
    with patch.object(rhel_ssh, "run_remote", return_value="OK") as remote:
        rhel_mcp.rhel_package_info("nginx", verify_integrity=False)
    command = remote.call_args.args[0]
    assert "dnf" not in command
    assert "rpm -qi" in command


def test_ssh_args_enforces_strict_host_key_and_dedicated_known_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    args, _, _ = rhel_ssh.build_ssh_args(
        "uptime",
        ssh_host="192.168.1.50",
        ssh_port="22",
        ssh_user="testuser",
        ssh_password="password",
    )
    assert "StrictHostKeyChecking=accept-new" in args
    assert any("UserKnownHostsFile=" in a for a in args)
    assert "StrictHostKeyChecking=no" not in args

    # 驗證透過環境變數可切換為 yes
    monkeypatch.setenv("RHEL_STRICT_HOST_KEY", "yes")
    strict_args, _, _ = rhel_ssh.build_ssh_args(
        "uptime",
        ssh_host="192.168.1.50",
        ssh_port="22",
        ssh_user="testuser",
        ssh_password="password",
    )
    assert "StrictHostKeyChecking=yes" in strict_args


def test_host_validation_supports_ipv6_and_rejects_options() -> None:
    assert rhel_security.validate_host("192.168.1.1") == "192.168.1.1"
    assert rhel_security.validate_host("2001:db8::1") == "[2001:db8::1]"
    assert rhel_security.validate_host("[::1]") == "[::1]"
    assert rhel_security.validate_host("rhel.example.com") == "rhel.example.com"
    with pytest.raises(ValueError):
        rhel_security.validate_host("-oProxyCommand=calc")


def test_credentials_ttl_clears_after_timeout() -> None:
    now = [100.0]
    from mcp_servers._shared import CredentialCache

    cache = CredentialCache(ttl_seconds=600.0, clock=lambda: now[0])
    cache.set("RHEL_HOST", "192.168.1.1")
    now[0] = 800.0
    assert cache.get("RHEL_HOST") == ""


def _process() -> MagicMock:
    process = MagicMock()
    process.stdout.fileno.return_value = 10
    process.stderr.fileno.return_value = 11
    process.poll.return_value = 0
    process.returncode = 0
    return process


def test_exited_parent_without_pipe_eof_still_times_out() -> None:
    process = _process()
    with (
        patch.object(rhel_ssh.subprocess, "Popen", return_value=process),
        patch.object(rhel_ssh.os, "set_blocking"),
        patch.object(rhel_ssh.os, "read", side_effect=BlockingIOError),
        patch.object(rhel_ssh.time, "monotonic", side_effect=[0, 0, 0, 2]),
        patch.object(rhel_ssh.time, "sleep"),
    ):
        with pytest.raises(subprocess.TimeoutExpired):
            rhel_ssh.capture_ssh(["ssh"], timeout=1, creationflags=0, env={})
    process.wait.assert_called_once_with(timeout=1)
    process.stdout.close.assert_called_once()
    process.stderr.close.assert_called_once()


def test_capture_preserves_both_streams() -> None:
    process = _process()
    with (
        patch.object(rhel_ssh.subprocess, "Popen", return_value=process),
        patch.object(rhel_ssh.os, "set_blocking") as blocking,
        patch.object(rhel_ssh.os, "read", side_effect=[b"public", b"diagnostic", b"", b""]),
    ):
        result = rhel_ssh.capture_ssh(["ssh"], timeout=1, creationflags=0, env={})
    assert result.stdout == "public"
    assert result.stderr == "diagnostic"
    assert blocking.call_count == 2


def test_decode_error_discards_all_content() -> None:
    process = _process()
    with (
        patch.object(rhel_ssh.subprocess, "Popen", return_value=process),
        patch.object(rhel_ssh.os, "set_blocking"),
        patch.object(rhel_ssh.os, "read", side_effect=[b"synthetic-value\xff", b"", b""]),
    ):
        result = rhel_ssh.capture_ssh(["ssh"], timeout=1, creationflags=0, env={})
    assert result.returncode == 1
    assert result.stdout == ""
    assert "synthetic-value" not in result.stderr


def test_nonblocking_setup_failure_cleans_up_without_fallback() -> None:
    process = _process()
    process.poll.return_value = None
    with (
        patch.object(rhel_ssh.subprocess, "Popen", return_value=process),
        patch.object(rhel_ssh.os, "set_blocking", side_effect=OSError("unsupported")),
        patch.object(rhel_ssh.os, "read") as read,
    ):
        with pytest.raises(OSError):
            rhel_ssh.capture_ssh(["ssh"], timeout=1, creationflags=0, env={})
    read.assert_not_called()
    process.kill.assert_called_once()
    process.wait.assert_called_once_with(timeout=1)


def test_read_failure_never_returns_partial_output() -> None:
    process = _process()
    with (
        patch.object(rhel_ssh.subprocess, "Popen", return_value=process),
        patch.object(rhel_ssh.os, "set_blocking"),
        patch.object(rhel_ssh.os, "read", side_effect=[b"synthetic-value", OSError("read failure")]),
    ):
        with pytest.raises(OSError):
            rhel_ssh.capture_ssh(["ssh"], timeout=1, creationflags=0, env={})
    process.stdout.close.assert_called_once()
    process.stderr.close.assert_called_once()


def test_capture_ssh_exceeded_quota_kills_process() -> None:
    """驗證當 stdout/stderr 串流累積超過 MAX_CAPTURE_BYTES (1MB) 時，觸發 proc.kill 並回傳中止訊息"""
    with (
        patch("subprocess.Popen") as mock_popen,
        patch.object(rhel_ssh.os, "set_blocking"),
        patch.object(rhel_ssh.os, "read", return_value=b"X" * 4096),
    ):
        mock_proc = MagicMock()
        mock_proc.stdout.fileno.return_value = 10
        mock_proc.stderr.fileno.return_value = 11
        mock_proc.poll.return_value = None
        mock_popen.return_value = mock_proc
        res = rhel_ssh.capture_ssh(["ssh", "test"], timeout=5, creationflags=0, env={})
        mock_proc.kill.assert_called_once()
        assert res.returncode == 1
        assert "輸出超過安全位元組上限" in res.stderr


@pytest.mark.parametrize("payload", ["public", "X" * 4096])
def test_real_local_process_capture(payload: str) -> None:
    """由使用者執行測試時驗證真實平台管線，不使用 SSH 或檔案。"""
    result = rhel_ssh.capture_ssh(
        [sys.executable, "-c", "import sys; sys.stdout.write(sys.argv[1])", payload],
        timeout=5,
        creationflags=0,
        env=dict(os.environ),
    )
    assert result.returncode == 0
    assert result.stdout == payload


def test_real_child_holding_pipe_has_bounded_capture() -> None:
    """孫行程自然結束；測試證明有界返回，不宣稱已清除後代行程。"""
    script = "import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(2)'])"
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        rhel_ssh.capture_ssh([sys.executable, "-c", script], timeout=0.2, creationflags=0, env=dict(os.environ))
    assert time.monotonic() - started < 1.8


def test_askpass_environment_whitelist_filters_sensitive_vars(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-synthetic-secret-12345")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "synthetic-aws-secret")
    monkeypatch.setenv("SYSTEMROOT", os.environ.get("SYSTEMROOT", "C:\\Windows"))
    with patch.object(rhel_ssh, "capture_ssh") as mock_capture:
        mock_capture.return_value = subprocess.CompletedProcess([], 0, "OK", "")
        rhel_ssh.run_with_askpass(["ssh"], "testpw", timeout=5, creationflags=0)
    passed_env = mock_capture.call_args.kwargs.get("env", {})
    assert "OPENAI_API_KEY" not in passed_env
    assert "AWS_SECRET_ACCESS_KEY" not in passed_env
    assert passed_env.get("RHEL_SSH_ASKPASS_PW") == "testpw"
    assert "SSH_ASKPASS" in passed_env


def test_capture_ssh_windows_taskkill_nonzero_falls_back_to_proc_kill(monkeypatch) -> None:
    """CR-007: Windows 上 taskkill 回傳非 0 時仍須降級呼叫 proc.kill()。"""
    process = _process()
    process.poll.return_value = None
    monkeypatch.setattr(rhel_ssh.os, "name", "nt", raising=False)
    monkeypatch.setattr(rhel_ssh.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    with (
        patch.object(rhel_ssh.subprocess, "Popen", return_value=process),
        patch.object(rhel_ssh.os, "set_blocking"),
        patch.object(rhel_ssh.os, "read", side_effect=BlockingIOError),
        patch.object(rhel_ssh.time, "monotonic", side_effect=[0, 0, 0, 2]),
        patch.object(rhel_ssh.time, "sleep"),
        patch.object(
            rhel_ssh.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["taskkill"], 1, "", ""),
        ),
    ):
        with pytest.raises(subprocess.TimeoutExpired):
            rhel_ssh.capture_ssh(["ssh"], timeout=1, creationflags=0, env={})
    process.kill.assert_called_once()
