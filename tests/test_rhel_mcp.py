import asyncio
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from mcp_servers import rhel_mcp
from mcp_servers.rhel import ssh_client as rhel_ssh
from pocket_agent.extensions.mcp import MCPManager


@pytest.fixture(autouse=True)
def _clean_rhel_env_and_cache(monkeypatch, tmp_path):
    rhel_ssh.clear_creds_cache()
    monkeypatch.setenv("POCKET_AGENT_LOG_FILE", str(tmp_path / "agent.log"))
    for key in (
        "RHEL_HOST",
        "RHEL_SSH_PORT",
        "RHEL_SSH_USER",
        "RHEL_SSH_PASSWORD",
        "RHEL_SSH_KEY_PATH",
        "RHEL_SSH_KEY_PASSPHRASE",
        "RHEL_KNOWN_HOSTS_FILE",
        "RHEL_EXTRA_ALLOWED_PATHS",
    ):
        monkeypatch.delenv(key, raising=False)


def _set_full_creds(monkeypatch):
    monkeypatch.setenv("RHEL_HOST", "192.168.1.10")
    monkeypatch.setenv("RHEL_SSH_PORT", "22")
    monkeypatch.setenv("RHEL_SSH_USER", "mcp-inspector")
    monkeypatch.setenv("RHEL_SSH_PASSWORD", "SecretPass!123")


def test_missing_params_prompts_tty_and_rejects_empty_password(monkeypatch):
    monkeypatch.setenv("RHEL_HOST", "192.168.1.10")
    monkeypatch.setenv("RHEL_SSH_PORT", "22")
    monkeypatch.setenv("RHEL_SSH_USER", "admin")
    with patch("mcp_servers.rhel.ssh_client.tty_prompt_secret", return_value="") as mock_prompt:
        out = rhel_mcp.rhel_system_overview()
        assert out.startswith("[ERROR]")
        assert "連線參數" in out
        mock_prompt.assert_called_once()


def test_partial_config_prompts_only_missing_fields_and_caches(monkeypatch):
    monkeypatch.setenv("RHEL_HOST", "172.17.3.57")
    monkeypatch.setenv("RHEL_SSH_PORT", "")

    text_prompts = iter(["2222", "opsuser"])
    with (
        patch("mcp_servers.rhel.ssh_client.tty_prompt_text", side_effect=lambda *a, **kw: next(text_prompts)) as mock_t,
        patch("mcp_servers.rhel.ssh_client.tty_prompt_secret", return_value="MyPassword99") as mock_s,
    ):
        args, pw, timeout = rhel_ssh.build_ssh_args("uptime")
        assert mock_t.call_count == 2
        assert mock_s.call_count == 1
        assert pw == "MyPassword99"
        assert timeout == 10
        assert "BatchMode=no" in args
        assert "PubkeyAuthentication=no" in args
        assert "GSSAPIAuthentication=no" in args
        assert "IdentitiesOnly=yes" in args
        assert "IdentityAgent=none" in args
        assert "-i" not in args
        assert "-p" in args and "2222" in args
        assert args[-3:] == ["--", "opsuser@172.17.3.57", "uptime"]

        # 第二次呼叫應直接使用記憶體快取，不再觸發終端機詢問
        args2, pw2, _ = rhel_ssh.build_ssh_args("df -h")
        assert mock_t.call_count == 2
        assert mock_s.call_count == 1
        assert pw2 == "MyPassword99"
        assert args2[-2] == "opsuser@172.17.3.57"


@pytest.mark.parametrize(
    "bad_service",
    [
        "nginx; rm -rf /",
        "sshd && cat /etc/shadow",
        "$(reboot)",
        "-oProxyCommand=evil",
    ],
)
def test_service_status_blocks_command_injection(monkeypatch, bad_service):
    _set_full_creds(monkeypatch)
    with patch("mcp_servers.rhel.ssh_client.capture_ssh") as mock_run:
        res = rhel_mcp.rhel_service_status(service_name=bad_service)
        assert res.startswith("[ERROR]")
        mock_run.assert_not_called()


def test_query_journal_validation_and_clamping(monkeypatch):
    _set_full_creds(monkeypatch)

    with patch("mcp_servers.rhel.ssh_client.capture_ssh") as mock_run:
        res_bad_prio = rhel_mcp.rhel_query_journal(unit="sshd", priority="invalid_prio")
        assert res_bad_prio.startswith("[ERROR]")
        res_bad_since = rhel_mcp.rhel_query_journal(unit="sshd", since="1 hour ago; id")
        assert res_bad_since.startswith("[ERROR]")
        mock_run.assert_not_called()

    fake_proc = SimpleNamespace(returncode=0, stdout='{"PRIORITY":"4"}', stderr="")
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=fake_proc) as mock_run:
        out = rhel_mcp.rhel_query_journal(unit="sshd.service", priority="warning", since="2 hours ago", lines=999)
        assert '"sample_count": 1' in out
        assert "journal line" not in out
        called_args = mock_run.call_args.args[0]
        remote_cmd = shlex.split(called_args[-1])[2]
        assert "--no-pager" in remote_cmd
        assert "-u sshd.service" in remote_cmd
        assert "-p warning" in remote_cmd
        assert "-n 200" in remote_cmd

    # 驗證超過 MAX_OUTPUT_CHARS 截斷以及含無 PRIORITY / list PRIORITY 的 journalctl JSON 容錯
    long_line = '{"__CURSOR":"' + ("a" * 220) + '","PRIORITY":"4"}\n'
    mixed_lines = '{"__CURSOR":"c1","PRIORITY":["3"]}\n{"__CURSOR":"c2","_BOOT_ID":"b1"}\n' + (long_line * 60)
    fake_long_proc = SimpleNamespace(returncode=0, stdout=mixed_lines, stderr="")
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=fake_long_proc):
        out_long = rhel_mcp.rhel_query_journal(unit="insights-client.service", priority="warning", lines=100)
        assert not out_long.startswith("[ERROR]")
        assert '"3": 1' in out_long


@pytest.mark.parametrize(
    "blocked_path",
    [
        "etc/nginx/nginx.conf",
        "/etc/../root/.bashrc",
        "/etc/shadow",
        "/etc/gshadow",
        "/etc/sudoers",
        "/etc/security/opasswd",
        "/etc/pki/tls/private/server.key",
        "/etc/myapp/.env",
        "/etc/kubernetes/admin.conf",
        "/home/admin/config.yaml",
        "/usr/bin/bash",
        "/usr/share/nginx/nginx.conf",
        "/opt/myapp/app.conf",
        "/srv/web/config.ini",
        "/var/log/nginx/access.log",
        "/var/log/secure",
        "/var/log/audit/audit.log",
        "/var/log/wtmp",
    ],
)
def test_read_config_blocks_sensitive_and_unallowed_paths(monkeypatch, blocked_path):
    _set_full_creds(monkeypatch)
    with patch("mcp_servers.rhel.ssh_client.capture_ssh") as mock_run:
        res = rhel_mcp.rhel_read_config(file_path=blocked_path)
        assert res.startswith("[ERROR]")
        mock_run.assert_not_called()


def test_remote_timeout_and_truncation(monkeypatch):
    _set_full_creds(monkeypatch)
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", side_effect=subprocess.TimeoutExpired(cmd="ssh", timeout=15)):
        res = rhel_mcp.rhel_storage_and_fs()
        assert "逾時" in res

    long_stdout = "A" * (rhel_mcp.MAX_OUTPUT_CHARS + 500)
    fake_proc = SimpleNamespace(returncode=0, stdout=long_stdout, stderr="")
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=fake_proc):
        res2 = rhel_mcp.rhel_network_status()
        assert "輸出過長已截斷" in res2
        assert len(res2) < len(long_stdout)


def test_mcp_manager_strips_ssh_params_and_prompts_only_missing():
    manager = MCPManager()
    manager._server_envs["rhel_ops"] = {
        "RHEL_HOST": "172.17.3.57",
        "RHEL_SSH_PORT": "",
    }
    fake_tools = [
        SimpleNamespace(
            name="rhel_system_overview",
            description="overview",
            inputSchema={
                "type": "object",
                "properties": {
                    "ssh_host": {"type": "string"},
                    "ssh_port": {"type": "string"},
                    "ssh_user": {"type": "string"},
                    "ssh_password": {"type": "string"},
                },
            },
        ),
    ]
    fake_session = SimpleNamespace(
        list_tools=AsyncMock(return_value=SimpleNamespace(tools=fake_tools)),
        call_tool=AsyncMock(return_value=MagicMock(content=[MagicMock(text="OS OK")])),
    )
    asyncio.run(
        manager._register_tools(
            "rhel_ops",
            fake_session,
            inject={},
            safe_read_tools=["rhel_system_overview"],
        )
    )
    schemas = {s["name"]: s for s in manager.openai_tools()}
    assert schemas["mcp__rhel_ops__rhel_system_overview"].get("_is_safe_read") is True
    assert schemas["mcp__rhel_ops__rhel_system_overview"]["parameters"]["properties"] == {}

    prompt_calls = []

    def fake_prompt(server_name, missing_keys):
        prompt_calls.append((server_name, missing_keys))
        return {
            "RHEL_SSH_PORT": "22",
            "RHEL_SSH_USER": "root",
            "RHEL_SSH_PASSWORD": "pw123",
        }

    manager.on_prompt_conn = fake_prompt
    asyncio.run(manager.call("rhel_system_overview", {}))

    # RHEL_HOST 已在設定檔提供，僅應詢問缺少的 PORT、USER、PASSWORD
    assert prompt_calls == [("rhel_ops", ["RHEL_SSH_PORT", "RHEL_SSH_USER", "RHEL_SSH_PASSWORD"])]
    _, sent_args = fake_session.call_tool.call_args.args
    assert sent_args == {
        "ssh_host": "172.17.3.57",
        "ssh_port": "22",
        "ssh_user": "root",
        "ssh_password": "pw123",
    }

    # 第二次呼叫直接沿用記憶體快取，不再呼叫 on_prompt_conn
    asyncio.run(manager.call("rhel_system_overview", {}))
    assert len(prompt_calls) == 1

    # 一般工具錯誤（如檔案不存在或查詢條件錯誤）不應清除記憶體帳密快取
    fake_session.call_tool = AsyncMock(return_value=MagicMock(content=[MagicMock(text="[ERROR] 檔案不存在或無法存取")]))
    asyncio.run(manager.call("rhel_system_overview", {}))
    fake_session.call_tool = AsyncMock(return_value=MagicMock(content=[MagicMock(text="OS OK")]))
    asyncio.run(manager.call("rhel_system_overview", {}))
    assert len(prompt_calls) == 1

    # 唯有發生連線或認證失敗 ([CONN_AUTH] / exit 255) 時，才會清除快取並於下次重新詢問
    auth_err_msg = "[ERROR] [CONN_AUTH] 遠端連線或認證失敗 (exit 255): Permission denied"
    fake_session.call_tool = AsyncMock(return_value=MagicMock(content=[MagicMock(text=auth_err_msg)]))
    asyncio.run(manager.call("rhel_system_overview", {}))
    fake_session.call_tool = AsyncMock(return_value=MagicMock(content=[MagicMock(text="OS OK")]))
    asyncio.run(manager.call("rhel_system_overview", {}))
    assert len(prompt_calls) == 2


def test_resolve_stdio_params_from_external_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    manager = MCPManager()
    params = manager._resolve_stdio_params(
        {
            "command": "python",
            "args": ["mcp_servers/rhel_mcp.py"],
            "env": {"RHEL_HOST": "192.168.1.100", "RHEL_SSH_PORT": 22},
        }
    )
    assert params.command == sys.executable
    assert Path(params.args[0]).is_absolute()
    assert Path(params.args[0]).name == "rhel_mcp.py"
    assert params.env["RHEL_SSH_PORT"] == "22"
    assert params.env["PYTHONUTF8"] == "1"

    with patch("pocket_agent.extensions.mcp.is_frozen", return_value=True):
        frozen_params = manager._resolve_stdio_params(
            {
                "command": "python",
                "args": ["mcp_servers/rhel_mcp.py"],
            }
        )
        assert frozen_params.command == sys.executable
        assert frozen_params.args[0] == "--internal-mcp-server"
        assert Path(frozen_params.args[1]).name == "rhel_mcp.py"


def test_list_directory_and_selinux_context(monkeypatch):
    _set_full_creds(monkeypatch)
    fake_proc = SimpleNamespace(returncode=0, stdout="drwxr-xr-x file.conf", stderr="")

    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=fake_proc) as mock_run:
        # 目錄列舉停止提供，且不得建立連線。
        out = rhel_mcp.rhel_list_directory("/etc/systemd/system", show_selinux=True)
        assert out.startswith("[ERROR]")
        mock_run.assert_not_called()

        # 測試 SELinux context 查詢（含遠端 realpath -e 守衛）
        out_ctx = rhel_mcp.rhel_selinux_context("/srv/web/index.html")
        assert out_ctx == "drwxr-xr-x file.conf"
        called_cmd_ctx = shlex.split(mock_run.call_args.args[0][-1])[2]
        assert "realpath -e -- /srv/web/index.html" in called_cmd_ctx
        assert 'ls -dZ -- "$real"' in called_cmd_ctx
        assert 'matchpathcon -- "$real"' in called_cmd_ctx


def test_process_inspect_and_validation(monkeypatch):
    _set_full_creds(monkeypatch)
    fake_proc = SimpleNamespace(returncode=0, stdout="1234 root python", stderr="")

    # PID 查詢與注入防禦
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=fake_proc) as mock_run:
        out = rhel_mcp.rhel_process_inspect(pid="1234")
        assert out == "1234 root python"
        called_cmd = shlex.split(mock_run.call_args.args[0][-1])[2]
        assert "ps -p 1234 -o pid,ppid,user,stat,comm" in called_cmd
        assert "ps -fp" not in called_cmd

    with patch("mcp_servers.rhel.ssh_client.capture_ssh") as mock_run:
        bad_pid = rhel_mcp.rhel_process_inspect(pid="1234; reboot")
        assert bad_pid.startswith("[ERROR]")
        mock_run.assert_not_called()

    # 關鍵字搜尋與注入防禦（awk 固定字串比對並保留表頭）
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=fake_proc) as mock_run:
        out_search = rhel_mcp.rhel_process_inspect(search="nginx", show_selinux=True)
        assert out_search == "1234 root python"
        called_cmd_search = shlex.split(mock_run.call_args.args[0][-1])[2]
        assert "label" in called_cmd_search
        assert "awk -v q=nginx" in called_cmd_search
        assert "index(tolower($0), tolower(q)) > 0" in called_cmd_search
        assert "查無符合條件的行程" in called_cmd_search

    with patch("mcp_servers.rhel.ssh_client.capture_ssh") as mock_run:
        bad_search = rhel_mcp.rhel_process_inspect(search="nginx && cat /etc/shadow")
        assert bad_search.startswith("[ERROR]")
        mock_run.assert_not_called()

    # 排序欄位白名單與指令注入防禦
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=fake_proc) as mock_run:
        out_sort_mem = rhel_mcp.rhel_process_inspect(sort_by="mem")
        assert out_sort_mem == "1234 root python"
        called_cmd_mem = shlex.split(mock_run.call_args.args[0][-1])[2]
        assert "--sort=-%mem" in called_cmd_mem
        assert "sorted by mem" in called_cmd_mem

    with patch("mcp_servers.rhel.ssh_client.capture_ssh") as mock_run:
        bad_sort = rhel_mcp.rhel_process_inspect(sort_by="cpu' && reboot && echo '")
        assert bad_sort.startswith("[ERROR]")
        assert "非法的 sort_by" in bad_sort
        mock_run.assert_not_called()


def test_network_connections_and_validation(monkeypatch):
    _set_full_creds(monkeypatch)
    fake_proc = SimpleNamespace(returncode=0, stdout="tcp ESTAB 0 0", stderr="")

    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=fake_proc) as mock_run:
        out = rhel_mcp.rhel_network_connections(protocol="tcp", state="established", port="443")
        assert out == "tcp ESTAB 0 0"
        called_cmd = shlex.split(mock_run.call_args.args[0][-1])[2]
        assert "ss -tan -p state established" in called_cmd
        assert "\\( sport = :443 or dport = :443 \\)" in called_cmd

    with patch("mcp_servers.rhel.ssh_client.capture_ssh") as mock_run:
        bad_state = rhel_mcp.rhel_network_connections(state="invalid_state")
        assert bad_state.startswith("[ERROR]")
        bad_port = rhel_mcp.rhel_network_connections(port="999999")
        assert bad_port.startswith("[ERROR]")
        mock_run.assert_not_called()


def test_package_and_journal_grep(monkeypatch):
    _set_full_creds(monkeypatch)
    fake_proc = SimpleNamespace(returncode=0, stdout="OK", stderr="")

    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=fake_proc) as mock_run:
        out_pkg = rhel_mcp.rhel_package_info("nginx", verify_integrity=True)
        assert out_pkg == "OK"
        called_pkg_cmd = shlex.split(mock_run.call_args.args[0][-1])[2]
        assert "rpm -V --noscripts nginx" in called_pkg_cmd
        assert "rpm -ql" not in called_pkg_cmd

        mock_run.reset_mock()
        out_j = rhel_mcp.rhel_query_journal(unit="sshd", grep="Failed password")
        assert out_j.startswith("[ERROR]")
        mock_run.assert_not_called()

    with patch("mcp_servers.rhel.ssh_client.capture_ssh") as mock_run:
        bad_pkg = rhel_mcp.rhel_package_info("nginx; id")
        assert bad_pkg.startswith("[ERROR]")
        bad_grep = rhel_mcp.rhel_query_journal(grep="pass; rm -rf /")
        assert bad_grep.startswith("[ERROR]")
        mock_run.assert_not_called()


def test_run_with_askpass_zero_disk_leak(monkeypatch):
    fake_proc = SimpleNamespace(returncode=0, stdout="pong", stderr="")
    captured_env = {}

    def fake_subprocess_run(cmd, **kwargs):
        captured_env.update(kwargs.get("env", {}))
        # 驗證執行期 temp 目錄中不存在任何 pw.txt 明文密碼檔，且存在獨立的 askpass.py
        askpass_path = Path(kwargs["env"]["SSH_ASKPASS"])
        assert not (askpass_path.parent / "pw.txt").exists()
        assert (askpass_path.parent / "askpass.py").exists()
        script_content = askpass_path.read_text(encoding="utf-8")
        assert "--internal-mcp-server" not in script_content
        return fake_proc

    with patch("mcp_servers.rhel.ssh_client.capture_ssh", side_effect=fake_subprocess_run):
        res = rhel_ssh.run_with_askpass(["ssh", "-V"], "SuperSecret!Pw", timeout=5, creationflags=0)
        assert res.stdout == "pong"
        assert captured_env.get("RHEL_SSH_ASKPASS_PW") == "SuperSecret!Pw"
        assert captured_env.get("SSH_ASKPASS_REQUIRE") == "force"


def test_run_with_askpass_frozen_pocket_agent(monkeypatch):
    fake_proc = SimpleNamespace(returncode=0, stdout="pong", stderr="")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", r"C:\app\pocket-agent.exe")

    def fake_subprocess_run(cmd, **kwargs):
        askpass_path = Path(kwargs["env"]["SSH_ASKPASS"])
        script_content = askpass_path.read_text(encoding="utf-8")
        assert "--internal-mcp-server" in script_content
        assert r"C:\app\pocket-agent.exe" in script_content
        return fake_proc

    with patch("mcp_servers.rhel.ssh_client.capture_ssh", side_effect=fake_subprocess_run):
        res = rhel_ssh.run_with_askpass(["ssh", "-V"], "SuperSecret!Pw", timeout=5, creationflags=0)
        assert res.stdout == "pong"


def test_cross_host_credentials_not_leaked(monkeypatch):
    rhel_ssh.CREDS_CACHE.update(
        {
            "RHEL_HOST": "192.168.1.10",
            "RHEL_SSH_PORT": "22",
            "RHEL_SSH_USER": "admin",
        }
    )
    rhel_ssh.CREDS_CACHE.set_secret("RHEL_SSH_PASSWORD", "OldHostPassword!123")

    # 目標主機變更為不同主機時，禁止沿用舊主機密碼快取
    prompts = iter(["NewHostPass!456"])
    with patch("mcp_servers.rhel.ssh_client.tty_prompt_secret", side_effect=lambda *a, **kw: next(prompts)) as mock_s:
        host, port, user, pw, key = rhel_ssh.resolve_connection_params(ssh_host="192.168.1.20")
        assert host == "192.168.1.20"
        assert pw == "NewHostPass!456"
        assert key == ""
        assert mock_s.call_count == 1
        assert "密碼" in mock_s.call_args_list[0].args[0]


def test_key_mode_generates_pubkey_ssh_args(tmp_path, monkeypatch):
    key_file = tmp_path / "id_ed25519"
    key_file.write_text("dummy-private-key-data", encoding="utf-8")

    monkeypatch.setenv("RHEL_HOST", "192.168.1.50")
    monkeypatch.setenv("RHEL_SSH_PORT", "22")
    monkeypatch.setenv("RHEL_SSH_USER", "opsuser")
    monkeypatch.setenv("RHEL_SSH_KEY_PATH", str(key_file))

    args, pw, timeout = rhel_ssh.build_ssh_args("uname -a")
    assert "PubkeyAuthentication=yes" in args
    assert "PubkeyAuthentication=no" not in args
    assert "IdentitiesOnly=yes" in args
    assert "IdentityAgent=none" in args
    assert "-i" in args
    assert str(key_file.resolve()) in args
    assert "PreferredAuthentications=keyboard-interactive,password" not in args


def test_key_mode_invalid_path_raises_error(monkeypatch):
    monkeypatch.setenv("RHEL_HOST", "192.168.1.50")
    monkeypatch.setenv("RHEL_SSH_PORT", "22")
    monkeypatch.setenv("RHEL_SSH_USER", "opsuser")
    monkeypatch.setenv("RHEL_SSH_KEY_PATH", "/non/existent/id_ed25519")

    with pytest.raises(ValueError, match="指定的 SSH 私鑰檔案不存在或無法存取"):
        rhel_ssh.build_ssh_args("id")


def test_key_mode_passphrase_passed_via_askpass(tmp_path, monkeypatch):
    key_file = tmp_path / "id_ed25519"
    key_file.write_text("dummy-key", encoding="utf-8")

    monkeypatch.setenv("RHEL_HOST", "192.168.1.50")
    monkeypatch.setenv("RHEL_SSH_PORT", "22")
    monkeypatch.setenv("RHEL_SSH_USER", "opsuser")
    monkeypatch.setenv("RHEL_SSH_KEY_PATH", str(key_file))
    monkeypatch.setenv("RHEL_SSH_KEY_PASSPHRASE", "MyPassphrase!99")

    args, pw, timeout = rhel_ssh.build_ssh_args("uptime")
    assert pw == "MyPassphrase!99"
    assert "PubkeyAuthentication=yes" in args


def test_mcp_manager_maps_ssh_key_path():
    from pocket_agent.extensions.mcp import _CONN_PARAM_MAP

    assert _CONN_PARAM_MAP.get("ssh_key_path") == "RHEL_SSH_KEY_PATH"


def test_mcp_manager_does_not_prompt_for_optional_key_path():
    manager = MCPManager()
    manager._server_envs["rhel_ops"] = {
        "RHEL_HOST": "192.168.1.10",
        "RHEL_SSH_PORT": "22",
        "RHEL_SSH_USER": "admin",
    }
    fake_tools = [
        SimpleNamespace(
            name="rhel_system_overview",
            description="overview",
            inputSchema={
                "type": "object",
                "properties": {
                    "ssh_host": {"type": "string"},
                    "ssh_port": {"type": "string"},
                    "ssh_user": {"type": "string"},
                    "ssh_password": {"type": "string"},
                    "ssh_key_path": {"type": "string"},
                },
            },
        ),
    ]
    fake_session = SimpleNamespace(
        list_tools=AsyncMock(return_value=SimpleNamespace(tools=fake_tools)),
        call_tool=AsyncMock(return_value=MagicMock(content=[MagicMock(text="OK")])),
    )
    asyncio.run(
        manager._register_tools(
            "rhel_ops",
            fake_session,
            inject={},
            safe_read_tools=["rhel_system_overview"],
        )
    )
    prompt_calls = []

    def fake_prompt(server_name, missing_keys):
        prompt_calls.append((server_name, missing_keys))
        return {"RHEL_SSH_PASSWORD": "mypassword"}

    manager.on_prompt_conn = fake_prompt
    asyncio.run(manager.call("rhel_system_overview", {}))

    # 關鍵驗證：未配置金鑰時，絕不詢問 RHEL_SSH_KEY_PATH，僅詢問 RHEL_SSH_PASSWORD
    assert prompt_calls == [("rhel_ops", ["RHEL_SSH_PASSWORD"])]


def test_mcp_logs_metadata_without_arguments_or_results(caplog):
    manager = MCPManager()
    fake_session = SimpleNamespace(
        list_tools=AsyncMock(
            return_value=SimpleNamespace(
                tools=[
                    SimpleNamespace(
                        name="rhel_summary",
                        description="summary",
                        inputSchema={"type": "object", "properties": {}},
                    )
                ]
            )
        ),
        call_tool=AsyncMock(return_value=SimpleNamespace(content=[SimpleNamespace(text="synthetic-result-value")])),
    )
    asyncio.run(manager._register_tools("rhel_ops", fake_session, inject={}, safe_read_tools=[]))
    with caplog.at_level("DEBUG"):
        result = asyncio.run(manager.call("rhel_summary", {"query": "synthetic-argument-value"}))
    assert "synthetic-result-value" in result
    assert "synthetic-result-value" not in caplog.text
    assert "synthetic-argument-value" not in caplog.text
    assert "rhel_summary" in caplog.text


def test_rhel_audit_log_records_commands_and_blocks_without_leaking_password(monkeypatch, tmp_path):
    """驗證 rhel_mcp.py 將執行的遠端指令與攔截事件寫入集中化 agent.log，且絕不洩漏密碼。"""
    _set_full_creds(monkeypatch)
    log_file = tmp_path / "agent.log"
    fake_proc = SimpleNamespace(returncode=0, stdout="Linux 5.14", stderr="")

    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=fake_proc):
        rhel_mcp.rhel_system_overview()
        rhel_mcp.rhel_read_config("/etc/shadow")

    content = log_file.read_text(encoding="utf-8")
    assert "[AUDIT] [MCP:rhel-ops] tool=rhel_system_overview status=OK" in content
    assert "target=mcp-inspector@192.168.1.10:22" in content
    assert "uname -srm" in content
    assert "[AUDIT] [MCP:rhel-ops] tool=rhel_read_config status=BLOCKED" in content
    assert "/etc/shadow" in content
    assert "SecretPass!123" not in content


def test_run_remote_preserves_capture_ssh_quota_and_decode_errors(monkeypatch, tmp_path):
    """驗證 _capture_ssh 的位元組超限與解碼失敗訊息能完整傳遞至回傳值與稽核日誌。"""
    _set_full_creds(monkeypatch)
    log_file = tmp_path / "agent.log"

    quota_proc = subprocess.CompletedProcess(["ssh"], 1, "", "輸出超過安全位元組上限，已中止並捨棄內容。")
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=quota_proc):
        res_quota = rhel_mcp.rhel_system_overview()
    assert res_quota == "[ERROR] 輸出超過安全位元組上限，已中止並捨棄內容。"

    decode_proc = subprocess.CompletedProcess(["ssh"], 1, "", "輸出無法安全解碼，已捨棄內容。")
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=decode_proc):
        res_decode = rhel_mcp.rhel_network_status()
    assert res_decode == "[ERROR] 輸出無法安全解碼，已捨棄內容。"

    log_content = log_file.read_text(encoding="utf-8")
    assert "輸出超過安全位元組上限" in log_content
    assert "輸出無法安全解碼" in log_content


def test_service_status_structured_list_and_multi_service_batch(monkeypatch):
    """驗證 rhel_service_status 結構化清單（遮罩 @instance、不含 DESCRIPTION）與多服務批次查詢。"""
    _set_full_creds(monkeypatch)
    fake_out = "kdump.service loaded failed failed\nmatching_units=1"
    fake_proc = SimpleNamespace(returncode=0, stdout=fake_out, stderr="")

    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=fake_proc) as mock_run:
        out_failed = rhel_mcp.rhel_service_status(failed_only=True)
        assert "kdump.service" in out_failed
        assert "matching_units=1" in out_failed
        called_cmd = shlex.split(mock_run.call_args.args[0][-1])[2]
        assert "--state=failed" in called_cmd
        assert 'sub(/@[^.]+/, "@*", u)' in called_cmd
        assert "print u, $2, $3, $4" in called_cmd

    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=fake_proc) as mock_run:
        rhel_mcp.rhel_service_status(service_name="sshd, chronyd auditd")
        called_multi = shlex.split(mock_run.call_args.args[0][-1])[2]
        assert "systemctl show sshd chronyd auditd --no-pager" in called_multi
        assert "Id,LoadState,ActiveState,SubState,UnitFileState,TriggeredBy" in called_multi
        assert "ActiveEnterTimestamp,InactiveEnterTimestamp" in called_multi
    assert "支援以逗號或空白分隔" in (rhel_mcp.rhel_service_status.__doc__ or "")

    with patch("mcp_servers.rhel.ssh_client.capture_ssh") as mock_run:
        res_bad = rhel_mcp.rhel_service_status(service_name="sshd, nginx;id")
        assert res_bad.startswith("[ERROR]")
        too_many = ",".join(f"svc{i}" for i in range(11))
        res_many = rhel_mcp.rhel_service_status(service_name=too_many)
        assert res_many.startswith("[ERROR]")
        assert "10" in res_many
        mock_run.assert_not_called()


def test_diagnostic_commands_enriched_sections(monkeypatch):
    """驗證巡檢工具新增之時間同步、掛載安全選項、監聽埠行程關聯、防火牆區域與無結果容錯。"""
    _set_full_creds(monkeypatch)
    fake_proc = SimpleNamespace(returncode=0, stdout="OK", stderr="")

    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=fake_proc) as mock_run:
        rhel_mcp.rhel_system_overview()
        cmd_overview = shlex.split(mock_run.call_args.args[0][-1])[2]
        assert "rpm -q kernel --last" in cmd_overview
        assert "grubby --default-kernel" in cmd_overview
        assert "timedatectl show --property=NTPSynchronized,NTP,Timezone" in cmd_overview
        assert "chronyc tracking" in cmd_overview
        assert "tuned-adm active" in cmd_overview
        assert "vmstat -w" in cmd_overview
        assert "/proc/pressure/cpu" in cmd_overview

        rhel_mcp.rhel_storage_and_fs()
        cmd_storage = shlex.split(mock_run.call_args.args[0][-1])[2]
        assert "findmnt -no TARGET,SOURCE,FSTYPE,OPTIONS --list" in cmd_storage
        assert "/dev/shm" in cmd_storage
        assert "vgs --noheadings" in cmd_storage
        assert "data_percent,metadata_percent" in cmd_storage
        assert "/proc/mdstat" in cmd_storage

        rhel_mcp.rhel_network_status()
        cmd_net = shlex.split(mock_run.call_args.args[0][-1])[2]
        assert "ss -tulnp" in cmd_net
        assert "ip -6 route" in cmd_net
        assert "ip -s -br link" in cmd_net

        rhel_mcp.rhel_security_status()
        cmd_sec = shlex.split(mock_run.call_args.args[0][-1])[2]
        assert "firewall-cmd --get-default-zone" in cmd_sec
        assert "firewall-cmd --get-active-zones" in cmd_sec
        assert "firewall-cmd --permanent --list-all" in cmd_sec

        rhel_mcp.rhel_cron_and_timers()
        cmd_timers = shlex.split(mock_run.call_args.args[0][-1])[2]
        assert "systemctl list-timers --all --no-pager --no-legend" in cmd_timers
        assert "systemctl list-unit-files --type=timer --no-pager --no-legend" in cmd_timers
        assert 'gsub(/@[^.[:space:]]+/, "@*")' in cmd_timers
        assert "loaded_timers=" in cmd_timers
        assert "system_crontab_entries=" in cmd_timers


def test_ipv6_env_host_matches_password_and_known_hosts_prefix_safety(monkeypatch, tmp_path):
    """驗證 IPv6 環境變數正規化比對，以及 known_hosts 前綴重疊時仍能精確同步且不黏行。"""
    monkeypatch.setenv("RHEL_HOST", "fe80::1")
    monkeypatch.setenv("RHEL_SSH_PORT", "22")
    monkeypatch.setenv("RHEL_SSH_USER", "opsuser")
    monkeypatch.setenv("RHEL_SSH_PASSWORD", "Ipv6Secret!99")

    with (
        patch("mcp_servers.rhel.ssh_client.tty_prompt_text") as mock_text,
        patch("mcp_servers.rhel.ssh_client.tty_prompt_secret") as mock_secret,
    ):
        host, port, user, pw, _ = rhel_ssh.resolve_connection_params()
        assert host == "[fe80::1]"
        assert pw == "Ipv6Secret!99"
        mock_text.assert_not_called()
        mock_secret.assert_not_called()

    rhel_ssh.CREDS_CACHE.clear()
    _set_full_creds(monkeypatch)
    monkeypatch.setenv("RHEL_HOST", "172.17.3.57")

    fake_home = tmp_path / "home"
    ssh_dir = fake_home / ".ssh"
    ssh_dir.mkdir(parents=True)
    (ssh_dir / "known_hosts").write_text("172.17.3.57 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5\n", encoding="utf-8")

    custom_kh = tmp_path / "rhel_known_hosts"
    custom_kh.write_text("172.17.3.570 ssh-ed25519 EXISTINGKEY", encoding="utf-8")
    monkeypatch.setenv("RHEL_KNOWN_HOSTS_FILE", str(custom_kh))

    with patch.object(rhel_ssh.Path, "home", return_value=fake_home):
        rhel_ssh.build_ssh_args("uptime")

    kh_lines = custom_kh.read_text(encoding="utf-8").splitlines()
    assert kh_lines == [
        "172.17.3.570 ssh-ed25519 EXISTINGKEY",
        "172.17.3.57 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5",
    ]


def test_rhel_query_journal_and_read_config_preserve_conn_auth_error(monkeypatch):
    """CR-002 & CR-004: 認證／連線錯誤不得被摘要錯誤覆寫，且設定檔路徑應忽略前後空白。"""
    _set_full_creds(monkeypatch)
    auth_fail = SimpleNamespace(returncode=255, stdout="", stderr="Permission denied (publickey,password).")
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=auth_fail):
        res_journal = rhel_mcp.rhel_query_journal()
        assert "[CONN_AUTH]" in res_journal

    _set_full_creds(monkeypatch)
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=auth_fail):
        res_cfg = rhel_mcp.rhel_read_config(" /etc/selinux/config ")
        assert "[CONN_AUTH]" in res_cfg

    _set_full_creds(monkeypatch)
    ok_cfg = SimpleNamespace(returncode=0, stdout="SELINUX=enforcing\n", stderr="")
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=ok_cfg) as mock_run:
        assert rhel_mcp.rhel_read_config(" /etc/selinux/config ") == "SELINUX=enforcing"
        remote_cmd = shlex.split(mock_run.call_args.args[0][-1])[2]
        assert "awk -F= --" in remote_cmd
        assert '\' -- "$real"' not in remote_cmd
        assert "head -c" not in remote_cmd


def test_rhel_parallel_resolve_connection_params_prompts_once(monkeypatch):
    """CR-001: 多執行緒同時解析連線參數時應序列化詢問並共用快取，不可重複提示。"""
    import concurrent.futures
    import time

    rhel_ssh.clear_creds_cache()
    for env_key in ("RHEL_HOST", "RHEL_SSH_PORT", "RHEL_SSH_USER", "RHEL_SSH_PASSWORD", "RHEL_SSH_KEY_PATH"):
        monkeypatch.delenv(env_key, raising=False)

    prompt_log = []

    def fake_tty_prompt(prompt_text, *, is_password=False):
        time.sleep(0.01)
        prompt_log.append(prompt_text)
        if "RHEL_HOST" in prompt_text:
            return "10.0.0.20"
        if "RHEL_SSH_PORT" in prompt_text:
            return "22"
        if "RHEL_SSH_USER" in prompt_text:
            return "admin"
        return "pw!"

    with (
        patch("mcp_servers.rhel.ssh_client.tty_prompt_text", side_effect=fake_tty_prompt),
        patch("mcp_servers.rhel.ssh_client.tty_prompt_secret", side_effect=fake_tty_prompt),
    ):
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(rhel_ssh.resolve_connection_params) for _ in range(4)]
            results = [f.result() for f in futures]

    assert all(r == ("10.0.0.20", "22", "admin", "pw!", "") for r in results)
    assert len(prompt_log) == 4


def test_ipv6_ssh_target_strips_brackets_and_known_hosts_port_matching(monkeypatch, tmp_path):
    """驗證 IPv6 傳給 OpenSSH CLI 時剝除方括號，且 known_hosts 精確區分 Port 與多主機列。"""
    monkeypatch.setenv("RHEL_HOST", "fe80::1")
    monkeypatch.setenv("RHEL_SSH_PORT", "2222")
    monkeypatch.setenv("RHEL_SSH_USER", "opsuser")
    monkeypatch.setenv("RHEL_SSH_PASSWORD", "Ipv6Secret!99")

    fake_home = tmp_path / "home"
    ssh_dir = fake_home / ".ssh"
    ssh_dir.mkdir(parents=True)
    (ssh_dir / "known_hosts").write_text(
        "[fe80::1]:22 ssh-ed25519 KEY22\nalias.local,[fe80::1]:2222 ssh-ed25519 KEY2222\n",
        encoding="utf-8",
    )
    custom_kh = tmp_path / "rhel_known_hosts"
    custom_kh.write_text("[fe80::1]:22 ssh-ed25519 KEY22\n", encoding="utf-8")
    monkeypatch.setenv("RHEL_KNOWN_HOSTS_FILE", str(custom_kh))

    with patch.object(rhel_ssh.Path, "home", return_value=fake_home):
        args, _, _ = rhel_ssh.build_ssh_args("uptime")

    assert args[-2] == "opsuser@fe80::1"
    kh_lines = custom_kh.read_text(encoding="utf-8").splitlines()
    assert "alias.local,[fe80::1]:2222 ssh-ed25519 KEY2222" in kh_lines


def _make_openssh_key_bytes(cipher: bytes) -> bytes:
    import base64
    import struct

    payload = b"openssh-key-v1\x00" + struct.pack(">I", len(cipher)) + cipher + b"\x00\x00\x00\x00"
    b64 = base64.b64encode(payload)
    return b"-----BEGIN OPENSSH PRIVATE KEY-----\n" + b64 + b"\n-----END OPENSSH PRIVATE KEY-----\n"


def test_is_encrypted_private_key_and_passphrase_prompt(tmp_path, monkeypatch):
    """驗證加密私鑰偵測（PKCS#8/PEM/OpenSSH）與未設 Passphrase 時觸發互動詢問。"""
    enc_pem = tmp_path / "enc_pem"
    enc_pem.write_text("-----BEGIN RSA PRIVATE KEY-----\nProc-Type: 4,ENCRYPTED\n", encoding="utf-8")
    enc_pkcs8 = tmp_path / "enc_pkcs8"
    enc_pkcs8.write_text("-----BEGIN ENCRYPTED PRIVATE KEY-----\nAAA\n", encoding="utf-8")
    enc_ossh = tmp_path / "enc_ossh"
    enc_ossh.write_bytes(_make_openssh_key_bytes(b"aes256-ctr"))
    plain_ossh = tmp_path / "plain_ossh"
    plain_ossh.write_bytes(_make_openssh_key_bytes(b"none"))

    assert rhel_ssh.is_encrypted_private_key(str(enc_pem)) is True
    assert rhel_ssh.is_encrypted_private_key(str(enc_pkcs8)) is True
    assert rhel_ssh.is_encrypted_private_key(str(enc_ossh)) is True
    assert rhel_ssh.is_encrypted_private_key(str(plain_ossh)) is False

    monkeypatch.setenv("RHEL_HOST", "192.168.1.50")
    monkeypatch.setenv("RHEL_SSH_PORT", "22")
    monkeypatch.setenv("RHEL_SSH_USER", "opsuser")
    monkeypatch.setenv("RHEL_SSH_KEY_PATH", str(enc_ossh))

    with patch("mcp_servers.rhel.ssh_client.tty_prompt_secret", return_value="KeyPass!99") as mock_sec:
        _, _, _, pw, key = rhel_ssh.resolve_connection_params()
    assert key == str(enc_ossh.resolve())
    assert pw == "KeyPass!99"
    mock_sec.assert_called_once()


def test_mcp_manager_prompts_passphrase_for_encrypted_key(tmp_path):
    """驗證 MCPManager 於加密私鑰模式自動詢問 RHEL_SSH_KEY_PASSPHRASE 並注入 ssh_password。"""
    enc_ossh = tmp_path / "id_ed25519_enc"
    enc_ossh.write_bytes(_make_openssh_key_bytes(b"aes256-gcm@openssh.com"))

    manager = MCPManager()
    manager._server_envs["rhel_ops"] = {
        "RHEL_HOST": "192.168.1.50",
        "RHEL_SSH_PORT": "22",
        "RHEL_SSH_USER": "opsuser",
        "RHEL_SSH_KEY_PATH": str(enc_ossh),
    }
    fake_tools = [
        SimpleNamespace(
            name="rhel_system_overview",
            description="overview",
            inputSchema={
                "type": "object",
                "properties": {
                    "ssh_host": {"type": "string"},
                    "ssh_port": {"type": "string"},
                    "ssh_user": {"type": "string"},
                    "ssh_password": {"type": "string"},
                    "ssh_key_path": {"type": "string"},
                },
            },
        ),
    ]
    fake_session = SimpleNamespace(
        list_tools=AsyncMock(return_value=SimpleNamespace(tools=fake_tools)),
        call_tool=AsyncMock(return_value=MagicMock(content=[MagicMock(text="OK")])),
    )
    asyncio.run(manager._register_tools("rhel_ops", fake_session, inject={}, safe_read_tools=["rhel_system_overview"]))

    prompt_calls = []

    def fake_prompt(server_name, missing_keys):
        prompt_calls.append((server_name, missing_keys))
        return {"RHEL_SSH_KEY_PASSPHRASE": "UnlockKey!77"}

    manager.on_prompt_conn = fake_prompt
    asyncio.run(manager.call("rhel_system_overview", {}))

    assert prompt_calls == [("rhel_ops", ["RHEL_SSH_KEY_PASSPHRASE"])]
    _, sent_args = fake_session.call_tool.call_args.args
    assert sent_args["ssh_password"] == "UnlockKey!77"


def test_run_remote_conn_fail_clears_cache_and_cmd_timeout_clamping(monkeypatch):
    """驗證 exit 255 CONN_FAIL 清除快取，且 RHEL_CMD_TIMEOUT 獨立夾緊於 5~120 秒。"""
    _set_full_creds(monkeypatch)
    rhel_ssh.CREDS_CACHE.set("RHEL_HOST", "192.168.1.10")
    conn_fail = SimpleNamespace(
        returncode=255, stdout="", stderr="ssh: connect to host 192.168.1.10: Connection refused"
    )
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=conn_fail):
        res = rhel_mcp.rhel_system_overview(ssh_host="192.168.1.10")
    assert "[CONN_AUTH]" in res
    assert rhel_ssh.CREDS_CACHE.get("RHEL_HOST") == ""

    monkeypatch.setenv("RHEL_CMD_TIMEOUT", "999")
    assert rhel_ssh._resolve_cmd_timeout(10) == 120
    monkeypatch.setenv("RHEL_CMD_TIMEOUT", "1")
    assert rhel_ssh._resolve_cmd_timeout(10) == 5
    monkeypatch.delenv("RHEL_CMD_TIMEOUT", raising=False)
    assert rhel_ssh._resolve_cmd_timeout(10) == 25


def test_cron_missing_crontab_and_journal_truncated_flag(monkeypatch):
    """驗證 /etc/crontab 缺檔容錯，以及 rhel_query_journal 輸出 truncated 布林欄位。"""
    _set_full_creds(monkeypatch)
    fake_proc = SimpleNamespace(returncode=0, stdout="system_crontab_entries=0", stderr="")
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=fake_proc) as mock_run:
        rhel_mcp.rhel_cron_and_timers()
        cmd = shlex.split(mock_run.call_args.args[0][-1])[2]
        assert "[ -r /etc/crontab ]" in cmd

    long_line = '{"__CURSOR":"' + ("a" * 220) + '","PRIORITY":"4"}\n'
    long_proc = SimpleNamespace(returncode=0, stdout=long_line * 60, stderr="")
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=long_proc):
        out_trunc = rhel_mcp.rhel_query_journal(lines=100)
        assert '"truncated": true' in out_trunc

    short_proc = SimpleNamespace(returncode=0, stdout='{"PRIORITY":"3"}', stderr="")
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=short_proc):
        out_ok = rhel_mcp.rhel_query_journal(lines=10)
        assert '"truncated": false' in out_ok


def test_read_config_allowlist_strategies_and_fstab_redaction(monkeypatch):
    """驗證白名單設定檔結構化策略與 /etc/fstab 敏感掛載選項遮罩。"""
    _set_full_creds(monkeypatch)

    sshd_ok = SimpleNamespace(returncode=0, stdout="Port 22\nPermitRootLogin no\n", stderr="")
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=sshd_ok):
        out = rhel_mcp.rhel_read_config("/etc/ssh/sshd_config")
        assert "Port 22" in out
        assert "PermitRootLogin no" in out

    sshd_bad = SimpleNamespace(returncode=0, stdout="AuthorizedKeysFile .ssh/authorized_keys\n", stderr="")
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=sshd_bad):
        assert rhel_mcp.rhel_read_config("/etc/ssh/sshd_config").startswith("[ERROR]")

    sysctl_ok = SimpleNamespace(returncode=0, stdout="vm.swappiness=10\n", stderr="")
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=sysctl_ok):
        assert rhel_mcp.rhel_read_config("/etc/sysctl.conf") == "vm.swappiness=10"

    limits_ok = SimpleNamespace(returncode=0, stdout="* soft nofile 65536\n", stderr="")
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=limits_ok):
        assert rhel_mcp.rhel_read_config("/etc/security/limits.conf") == "* soft nofile 65536"

    from mcp_servers.rhel.config_parsers import FstabConfigStrategy

    local_fstab = FstabConfigStrategy().validate_output(
        "[device-omitted] /mnt/share cifs username=alice,password=TopSecret,rw 0 0",
        120,
    )
    assert "TopSecret" not in local_fstab
    assert "alice" not in local_fstab
    assert "[REDACTED_OPT],[REDACTED_OPT],rw" in local_fstab

    fstab_raw = SimpleNamespace(
        returncode=0,
        stdout="[device-omitted] /mnt/share cifs username=alice,password=TopSecret,rw 0 0\n",
        stderr="",
    )
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=fstab_raw) as mock_run:
        out_fstab = rhel_mcp.rhel_read_config("/etc/fstab")
        assert "TopSecret" not in out_fstab
        assert "alice" not in out_fstab
        assert "[REDACTED" in out_fstab
        remote_cmd = shlex.split(mock_run.call_args.args[0][-1])[2]
        assert "[REDACTED_OPT]" in remote_cmd


def test_package_info_extended_modes_and_network_summary_only(monkeypatch):
    """驗證 rhel_package_info 近期套件／搜尋模式，與 rhel_network_connections summary_only。"""
    _set_full_creds(monkeypatch)
    fake_proc = SimpleNamespace(returncode=0, stdout="openssl-3.0.7\n", stderr="")

    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=fake_proc) as mock_run:
        out_recent = rhel_mcp.rhel_package_info(recent_count=10)
        assert "openssl-3.0.7" in out_recent
        cmd_recent = shlex.split(mock_run.call_args.args[0][-1])[2]
        assert "rpm -qa --last" in cmd_recent

        out_search = rhel_mcp.rhel_package_info(search="openssl")
        assert "openssl-3.0.7" in out_search
        cmd_search = shlex.split(mock_run.call_args.args[0][-1])[2]
        assert "rpm -qa --qf" in cmd_search

        out_ss = rhel_mcp.rhel_network_connections(summary_only=True)
        assert "openssl-3.0.7" in out_ss
        assert "ss -s" in shlex.split(mock_run.call_args.args[0][-1])[2]

    with patch("mcp_servers.rhel.ssh_client.capture_ssh") as mock_run:
        assert rhel_mcp.rhel_package_info().startswith("[ERROR]")
        mock_run.assert_not_called()


def test_diagnostics_tools_and_mcp_registration(monkeypatch):
    """驗證綜合健檢、核心健康解碼、憑證到期巡檢與 MCP 工具註冊清單。"""
    from mcp_servers.rhel.tools.diagnostics import decode_kernel_taint

    assert decode_kernel_taint(0) == []
    assert "proprietary_module" in decode_kernel_taint(1)
    assert "out_of_tree_module" in decode_kernel_taint(1 << 12)

    _set_full_creds(monkeypatch)
    kernel_out = "tainted=4096\noom_kill=2\nfile_nr=1200\t0\t100000\nthreads_max=64000\npriority_3=1"
    with patch(
        "mcp_servers.rhel.ssh_client.capture_ssh",
        return_value=SimpleNamespace(returncode=0, stdout=kernel_out, stderr=""),
    ):
        res_k = rhel_mcp.rhel_kernel_health()
        assert "tainted_decoded=out_of_tree_module" in res_k
        assert "oom_kill=2" in res_k

    with patch(
        "mcp_servers.rhel.ssh_client.capture_ssh",
        return_value=SimpleNamespace(returncode=0, stdout="OK", stderr=""),
    ) as mock_run:
        rhel_mcp.rhel_health_snapshot()
        snap_cmd = shlex.split(mock_run.call_args.args[0][-1])[2]
        assert "recent_err_sample_count=" in snap_cmd
        assert "--output-fields=PRIORITY" in snap_cmd

        rhel_mcp.rhel_cert_expiry("/etc/pki/tls/certs")
        cert_cmd = shlex.split(mock_run.call_args.args[0][-1])[2]
        assert "openssl x509 -noout -subject -issuer -enddate" in cert_cmd
        assert "PRIVATE KEY" in cert_cmd

    registered_names = {tool.name for tool in asyncio.run(rhel_mcp.mcp.list_tools())}
    assert "rhel_health_snapshot" in registered_names
    assert "rhel_kernel_health" in registered_names
    assert "rhel_cert_expiry" in registered_names
    assert "rhel_check_paths" in registered_names
    assert "rhel_list_directory" not in registered_names


def test_known_hosts_empty_env_fallback_and_blocks_null_device_or_dir(monkeypatch, tmp_path):
    """CR-001: RHEL_KNOWN_HOSTS_FILE 為空字串應回退預設路徑，並拒絕空裝置或目錄。"""
    _set_full_creds(monkeypatch)
    fake_home = tmp_path / "home"
    monkeypatch.setenv("RHEL_KNOWN_HOSTS_FILE", "")
    with patch.object(rhel_ssh.Path, "home", return_value=fake_home):
        args, _, _ = rhel_ssh.build_ssh_args("uptime")
    kh_arg = next(a for a in args if a.startswith("UserKnownHostsFile="))
    kh_val = kh_arg.split("=", 1)[1]
    assert kh_val.endswith("rhel_known_hosts")

    for bad_kh in ("/dev/null", "NUL", str(tmp_path)):
        monkeypatch.setenv("RHEL_KNOWN_HOSTS_FILE", bad_kh)
        with pytest.raises(ValueError, match="RHEL_KNOWN_HOSTS_FILE"):
            rhel_ssh.build_ssh_args("uptime")


def test_sshd_config_preserves_password_auth_booleans_and_rejects_secrets(monkeypatch):
    """CR-002: sshd_config 白名單布林／列舉指令不得被誤遮罩，異常值仍須遮罩拒收。"""
    _set_full_creds(monkeypatch)
    sshd_realistic = SimpleNamespace(
        returncode=0,
        stdout=("Port 22\nPermitRootLogin prohibit-password\nPasswordAuthentication no\nPermitEmptyPasswords no\n"),
        stderr="",
    )
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=sshd_realistic):
        out = rhel_mcp.rhel_read_config("/etc/ssh/sshd_config")
    assert "PermitRootLogin prohibit-password" in out
    assert "PasswordAuthentication no" in out
    assert "PermitEmptyPasswords no" in out

    sshd_secret = SimpleNamespace(
        returncode=0,
        stdout="PasswordAuthentication synthetic-secret\n",
        stderr="",
    )
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=sshd_secret):
        out_bad = rhel_mcp.rhel_read_config("/etc/ssh/sshd_config")
    assert out_bad.startswith("[ERROR]")
    assert "synthetic-secret" not in out_bad


def test_cert_expiry_and_kernel_health_hardening(monkeypatch):
    """CR-003/004/005: 路徑字元白名單、安全讀取憑證與 RHEL 8 journald JSON 格式相容。"""
    _set_full_creds(monkeypatch)
    with patch("mcp_servers.rhel.ssh_client.capture_ssh") as mock_run:
        assert rhel_mcp.rhel_cert_expiry("/etc/pki/tls/certs/'; id; echo '").startswith("[ERROR]")
        assert rhel_mcp.rhel_selinux_context("/etc/selinux/config;id").startswith("[ERROR]")
        mock_run.assert_not_called()

    fake_proc = SimpleNamespace(returncode=0, stdout="scanned_certs=0", stderr="")
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=fake_proc) as mock_run:
        rhel_mcp.rhel_cert_expiry("/etc/pki/tls/certs")
        cert_cmd = shlex.split(mock_run.call_args.args[0][-1])[2]
        assert "while IFS= read -r f" in cert_cmd
        assert "-size -2M" in cert_cmd
        assert "grep -Fq -- 'PRIVATE KEY'" in cert_cmd
        assert "grep -Fq -- 'BEGIN CERTIFICATE'" in cert_cmd
        assert "head -n 5" not in cert_cmd
        assert "for f in $(find" not in cert_cmd

        rhel_mcp.rhel_kernel_health()
        kernel_cmd = shlex.split(mock_run.call_args.args[0][-1])[2]
        assert r"\"PRIORITY\"[[:space:]]*:[[:space:]]*" in kernel_cmd


def test_ipv6_auth_fail_clears_cache_and_err_trap_propagates(monkeypatch, tmp_path):
    """CR-006/007: IPv6 認證失敗正確清除快取，且 ERR trap 前段失敗訊號不得遺失。"""
    monkeypatch.setenv("RHEL_HOST", "fe80::1")
    monkeypatch.setenv("RHEL_SSH_PORT", "22")
    monkeypatch.setenv("RHEL_SSH_USER", "opsuser")
    monkeypatch.setenv("RHEL_SSH_PASSWORD", "Ipv6Secret!99")
    rhel_ssh.resolve_connection_params()
    assert rhel_ssh.CREDS_CACHE.get("RHEL_HOST") == "[fe80::1]"

    auth_fail = SimpleNamespace(returncode=255, stdout="", stderr="Permission denied (publickey,password).")
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=auth_fail):
        res_auth = rhel_mcp.rhel_system_overview(ssh_host="fe80::1")
    assert "[CONN_AUTH]" in res_auth
    assert rhel_ssh.CREDS_CACHE.get("RHEL_HOST") == ""
    assert rhel_ssh.CREDS_CACHE.get_secret("RHEL_SSH_PASSWORD") == ""

    _set_full_creds(monkeypatch)
    partial_proc = SimpleNamespace(
        returncode=0,
        stdout="partial ok",
        stderr="[ERROR] 查詢區段失敗 (exit 1)\nraw-secret-stderr",
    )
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=partial_proc):
        res_partial = rhel_mcp.rhel_system_overview()
    assert res_partial.startswith("[ERROR]")
    assert "partial ok" in res_partial
    assert "raw-secret-stderr" not in res_partial
    log_text = (tmp_path / "agent.log").read_text(encoding="utf-8")
    assert "status=PARTIAL_ERROR" in log_text


def test_read_config_extended_allowlist_strategies(monkeypatch):
    """驗證 login.defs、pwquality.conf、nginx.conf 與 MariaDB 設定檔白名單策略。"""
    _set_full_creds(monkeypatch)

    cases = [
        ("/etc/login.defs", "PASS_MIN_LEN 12\nENCRYPT_METHOD SHA512\n", "PASS_MIN_LEN 12"),
        ("/etc/security/pwquality.conf", "minlen=12\ndcredit=-1\n", "minlen=12"),
        (
            "/etc/nginx/nginx.conf",
            "worker_processes auto\ninclude /etc/nginx/conf.d/*.conf\n",
            "worker_processes auto",
        ),
        ("/usr/local/nginx/conf/nginx.conf", "listen 8080\n", "listen 8080"),
        ("/opt/openresty/nginx/conf/nginx.conf", "server_name billing.local\n", "server_name billing.local"),
        ("/etc/my.cnf", "!includedir /etc/my.cnf.d\n", "!includedir /etc/my.cnf.d"),
        ("/etc/my.cnf.d/mariadb-server.cnf", "port=3306\nbind-address=127.0.0.1\n", "bind-address=127.0.0.1"),
    ]
    for path, raw_stdout, expected in cases:
        fake_proc = SimpleNamespace(returncode=0, stdout=raw_stdout, stderr="")
        with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=fake_proc):
            out = rhel_mcp.rhel_read_config(path)
        assert expected in out

    bad_pwq = SimpleNamespace(returncode=0, stdout="minlen=abc\n", stderr="")
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=bad_pwq):
        assert rhel_mcp.rhel_read_config("/etc/security/pwquality.conf").startswith("[ERROR]")


def test_package_info_list_config_files(monkeypatch):
    """驗證 rhel_package_info list_config_files=True 使用 rpm -qc 並限制筆數。"""
    _set_full_creds(monkeypatch)
    fake_proc = SimpleNamespace(returncode=0, stdout="/etc/nginx/nginx.conf\nconfig_files=1", stderr="")
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=fake_proc) as mock_run:
        out = rhel_mcp.rhel_package_info("nginx", list_config_files=True)
    assert "/etc/nginx/nginx.conf" in out
    cmd = shlex.split(mock_run.call_args.args[0][-1])[2]
    assert "rpm -qc nginx" in cmd
    assert "lim=50" in cmd


def test_check_paths_batch_and_mixed_policy(monkeypatch):
    """驗證 rhel_check_paths 批次探測、混合政策攔截、數量上限與空輸入拒收。"""
    _set_full_creds(monkeypatch)

    with patch("mcp_servers.rhel.ssh_client.capture_ssh") as mock_run:
        assert rhel_mcp.rhel_check_paths("").startswith("[ERROR]")
        too_many = ",".join(f"/etc/f{i}.conf" for i in range(16))
        assert rhel_mcp.rhel_check_paths(too_many).startswith("[ERROR]")
        mock_run.assert_not_called()

    fake_proc = SimpleNamespace(
        returncode=0,
        stdout=(
            "=== Path Metadata Check ===\n/etc/nginx/nginx.conf | status=exists | type=file | owner=root:root mode=644"
        ),
        stderr="",
    )
    with patch("mcp_servers.rhel.ssh_client.capture_ssh", return_value=fake_proc) as mock_run:
        out = rhel_mcp.rhel_check_paths("/etc/nginx/nginx.conf\n/usr/local/nginx/conf/nginx.conf\n/etc/shadow")
    assert "/etc/nginx/nginx.conf | status=exists" in out
    assert "/etc/shadow | status=blocked | reason=policy_denied" in out
    cmd = shlex.split(mock_run.call_args.args[0][-1])[2]
    assert "/usr/local/nginx/conf/nginx.conf" in cmd
    assert "/etc/shadow" not in cmd


def test_service_status_metadata_and_process_runtime_paths(monkeypatch):
    """驗證 rhel_service_status 路徑與身分屬性及 rhel_process_inspect Runtime Paths 區段。"""
    _set_full_creds(monkeypatch)

    svc_out = (
        "Id=tomcat.service\n"
        "FragmentPath=/etc/systemd/system/tomcat.service\n"
        "User=tomcat\n"
        "ExecStartPath=/opt/tomcat/bin/startup.sh"
    )
    with patch(
        "mcp_servers.rhel.ssh_client.capture_ssh",
        return_value=SimpleNamespace(returncode=0, stdout=svc_out, stderr=""),
    ) as mock_run:
        out_svc = rhel_mcp.rhel_service_status("tomcat.service")
    assert "ExecStartPath=/opt/tomcat/bin/startup.sh" in out_svc
    cmd_svc = shlex.split(mock_run.call_args.args[0][-1])[2]
    assert "FragmentPath,DropInPaths,User,Group,WorkingDirectory" in cmd_svc

    proc_stdout = (
        "exe=/usr/bin/java\n"
        "cwd=/opt/tomcat\n"
        "=== Process Entrypoint Hints (Allowlisted) ===\n"
        "argv0=/usr/bin/java\n"
        "catalina_base=/opt/tomcat\n"
        "jar_or_war=/opt/billing/app.jar"
    )
    with patch(
        "mcp_servers.rhel.ssh_client.capture_ssh",
        return_value=SimpleNamespace(returncode=0, stdout=proc_stdout, stderr=""),
    ) as mock_run:
        out_proc = rhel_mcp.rhel_process_inspect(pid="4321")
    assert "exe=/usr/bin/java" in out_proc
    assert "catalina_base=/opt/tomcat" in out_proc
    assert "jar_or_war=/opt/billing/app.jar" in out_proc
    cmd_proc = shlex.split(mock_run.call_args.args[0][-1])[2]
    assert "Process Runtime Paths" in cmd_proc
    assert "Process Entrypoint Hints (Allowlisted)" in cmd_proc
    assert "readlink -f" in cmd_proc


def test_container_status_podman_sections_and_extra_allowed_paths(monkeypatch):
    """驗證 rhel_container_status 涵蓋無 socket Podman 與 conmon，以及 RHEL_EXTRA_ALLOWED_PATHS 整合。"""
    _set_full_creds(monkeypatch)
    with patch(
        "mcp_servers.rhel.ssh_client.capture_ssh",
        return_value=SimpleNamespace(returncode=0, stdout="conmon_owner=appuser count=1", stderr=""),
    ) as mock_run:
        out_c = rhel_mcp.rhel_container_status()
    assert "conmon_owner=appuser count=1" in out_c
    cmd_c = shlex.split(mock_run.call_args.args[0][-1])[2]
    assert "Podman Containers (System / Rootful)" in cmd_c
    assert "Podman Containers (Current User Rootless, Existing Storage Only)" in cmd_c
    assert "Rootless Podman Activity & User Units" in cmd_c

    monkeypatch.setenv("RHEL_EXTRA_ALLOWED_PATHS", "/home/billing/app")
    with patch(
        "mcp_servers.rhel.ssh_client.capture_ssh",
        return_value=SimpleNamespace(
            returncode=0,
            stdout="=== Path Metadata Check ===\n/home/billing/app/server.py | status=exists | type=file",
            stderr="",
        ),
    ) as mock_run:
        out_p = rhel_mcp.rhel_check_paths("/home/billing/app/server.py\n/home/billing/.bash_history")
    assert "/home/billing/app/server.py | status=exists" in out_p
    assert "/home/billing/.bash_history | status=blocked | reason=policy_denied" in out_p
    cmd_p = shlex.split(mock_run.call_args.args[0][-1])[2]
    assert "/home/billing/app" in cmd_p
