"""RHEL 服務狀態、Journald 摘要與行程探查工具群組（Command / Registrar Pattern）。"""

import json
import re
import shlex
from typing import Any

from mcp_servers._shared import CONSTANTS
from mcp_servers.rhel import security, ssh_client


def rhel_service_status(
    service_name: str = "",
    failed_only: bool = False,
    ssh_host: str = "",
    ssh_port: str = "",
    ssh_user: str = "",
    ssh_password: str = "",
    ssh_key_path: str = "",
) -> str:
    """查詢 systemd 服務狀態；未指定服務或 failed_only 時回傳前 50 筆結構化單元狀態與總數。

    指定 service_name 時回傳結構化屬性（含單元檔與工作目錄路徑、執行身分及裁剪後之 ExecStartPath，
    不含命令參數與環境變數）；支援以逗號或空白分隔一次傳入最多 10 個服務名稱。
    """
    if failed_only or not service_name.strip():
        state_flag = "--state=failed" if failed_only else "--type=service --state=running,failed"
        cmd = (
            f"systemctl list-units {state_flag} --no-pager --no-legend --plain "
            '| awk \'NR<=50 {u=$1; sub(/@[^.]+/, "@*", u); print u, $2, $3, $4} '
            'END {print "matching_units=" NR}\''
        )
        return ssh_client.run_remote(
            cmd, ssh_host, ssh_port, ssh_user, ssh_password, ssh_key_path, tool_name="rhel_service_status"
        )

    raw_units = [u for u in re.split(r"[\s,]+", service_name.strip()) if u]
    if len(raw_units) > CONSTANTS.rhel_max_batch_services:
        return ssh_client.audit_blocked(
            "rhel_service_status",
            f"service_name={service_name!r}",
            f"單次查詢的服務數量不得超過 {CONSTANTS.rhel_max_batch_services} 個。",
            ssh_host,
            ssh_port,
            ssh_user,
        )

    quoted_units: list[str] = []
    for unit_item in raw_units:
        try:
            safe_unit = security.validate_identifier(unit_item, "service_name")
        except ValueError as exc:
            return ssh_client.audit_blocked(
                "rhel_service_status",
                f"service_name={service_name!r}",
                str(exc),
                ssh_host,
                ssh_port,
                ssh_user,
                redact=True,
            )
        quoted_units.append(shlex.quote(safe_unit))

    joined_units = " ".join(quoted_units)
    props = (
        "Id,LoadState,ActiveState,SubState,UnitFileState,TriggeredBy,"
        "FragmentPath,DropInPaths,User,Group,WorkingDirectory,"
        "MainPID,ExecMainCode,ExecMainStatus,Result,NRestarts,"
        "ActiveEnterTimestamp,InactiveEnterTimestamp,ExecStart"
    )
    denied_csv = shlex.quote(security.denied_path_keywords_csv())
    safe_props_re = (
        "^(Id|LoadState|ActiveState|SubState|UnitFileState|TriggeredBy|"
        "User|Group|MainPID|ExecMainCode|ExecMainStatus|Result|NRestarts|"
        "ActiveEnterTimestamp|InactiveEnterTimestamp)="
    )
    path_props_re = "^(FragmentPath|DropInPaths|WorkingDirectory)="
    awk_script = (
        'BEGIN {dn = split(denied_csv, da, ",")} '
        "function is_denied(v,    low, i) { "
        "low = tolower(v); "
        'for (i = 1; i <= dn; i++) if (da[i] != "" && index(low, da[i]) > 0) return 1; '
        "return 0 "
        "} "
        "/^$/ {print; next} "
        "/^ExecStart=/ { "
        "if (match($0, /path=[^;}\\r\\n]+/)) { "
        "p = substr($0, RSTART + 5, RLENGTH - 5); "
        'gsub(/^[[:space:]]+|[[:space:]]+$/, "", p); '
        "if (p ~ /^\\/[a-zA-Z0-9_.\\/+\\-]+$/) { "
        'print "ExecStartPath=" (is_denied(p) ? "[REDACTED_PATH]" : p) '
        "} "
        "} "
        "next "
        "} "
        f"/{path_props_re}/ {{ "
        'eq = index($0, "="); k = substr($0, 1, eq - 1); v = substr($0, eq + 1); '
        'print (v != "" && is_denied(v)) ? (k "=[REDACTED_PATH]") : $0; '
        "next "
        "} "
        f"/{safe_props_re}/ {{print}}"
    )
    cmd = f"systemctl show {joined_units} --no-pager --property={props} | awk -v denied_csv={denied_csv} '{awk_script}'"
    result = ssh_client.run_remote(
        cmd, ssh_host, ssh_port, ssh_user, ssh_password, ssh_key_path, tool_name="rhel_service_status"
    )
    if ssh_client.is_transport_or_auth_error(result) or result.startswith("[ERROR]"):
        return result
    for line in result.splitlines():
        stripped = line.strip()
        if stripped.startswith(("ExecStart=", "Environment")):
            return "[ERROR] 服務屬性摘要包含未經裁剪的敏感執行欄位，已捨棄內容。"
    return result


def rhel_query_journal(
    unit: str = "",
    priority: str = "err",
    since: str = "1 hour ago",
    grep: str = "",
    lines: int = 50,
    ssh_host: str = "",
    ssh_port: str = "",
    ssh_user: str = "",
    ssh_password: str = "",
    ssh_key_path: str = "",
) -> str:
    """查詢有界 journald 等級計數；不回傳訊息原文。grep 暫不支援，lines 為樣本上限。"""
    if grep.strip():
        return ssh_client.audit_blocked(
            "rhel_query_journal",
            f"unit={unit!r} grep={grep!r}",
            "安全摘要模式不接受訊息關鍵字；請使用 unit、priority 與 since 篩選。",
            ssh_host,
            ssh_port,
            ssh_user,
        )

    parts = ["journalctl", "--no-pager", "--output=json", "--output-fields=PRIORITY", "--quiet"]
    if unit.strip():
        try:
            safe_unit = security.validate_identifier(unit, "unit")
        except ValueError as exc:
            return ssh_client.audit_blocked(
                "rhel_query_journal",
                f"unit={unit!r}",
                str(exc),
                ssh_host,
                ssh_port,
                ssh_user,
                redact=True,
            )
        parts.extend(["-u", shlex.quote(safe_unit)])

    prio_aliases = {"error": "err", "warn": "warning", "critical": "crit"}
    prio = prio_aliases.get(priority.strip().lower(), priority.strip().lower())
    if prio and prio not in ("all", "none"):
        if prio not in security.VALID_PRIORITIES:
            return ssh_client.audit_blocked(
                "rhel_query_journal",
                f"priority={priority!r}",
                f"非法的 priority 參數（允許值：{sorted(security.VALID_PRIORITIES)}）",
                ssh_host,
                ssh_port,
                ssh_user,
            )
        parts.extend(["-p", shlex.quote(prio)])

    since_clean = since.strip()
    if since_clean:
        try:
            since_clean = security.validate_since(since_clean)
        except ValueError:
            return ssh_client.audit_blocked(
                "rhel_query_journal",
                f"since={since!r}",
                "非法的 since 時間格式（僅允許安全字元集且限 40 字元以內）",
                ssh_host,
                ssh_port,
                ssh_user,
            )
        parts.extend(["--since", shlex.quote(since_clean)])

    safe_lines = max(1, min(int(lines or 50), 200))
    parts.extend(["-n", str(safe_lines)])
    result, was_truncated = ssh_client.run_remote_with_meta(
        " ".join(parts), ssh_host, ssh_port, ssh_user, ssh_password, ssh_key_path, tool_name="rhel_query_journal"
    )
    if ssh_client.is_transport_or_auth_error(result):
        return result
    if result.startswith("[ERROR]"):
        return "[ERROR] 日誌摘要查詢失敗；可能缺少權限或不支援指定的 journalctl 選項。"

    counts = {str(level): 0 for level in range(8)}
    raw_lines = [] if result == "(沒有輸出)" else result.splitlines()
    try:
        for line in raw_lines:
            stripped = line.strip()
            if not stripped:
                continue
            if was_truncated and (not stripped.startswith("{") or not stripped.endswith("}")):
                break
            record = json.loads(stripped)
            if not isinstance(record, dict):
                return "[ERROR] 日誌摘要格式不符，已捨棄。"
            level = record.get("PRIORITY")
            if isinstance(level, list) and level:
                level = level[0]
            if isinstance(level, int):
                level = str(level)
            if level is None and any(k in record for k in ("__CURSOR", "_BOOT_ID", "__REALTIME_TIMESTAMP")):
                continue
            if not isinstance(level, str) or level not in counts:
                return "[ERROR] 日誌摘要格式不符，已捨棄。"
            counts[level] += 1
    except ValueError, AttributeError:
        return "[ERROR] 日誌摘要格式不符，已捨棄。"
    return json.dumps(
        {
            "sample_limit": safe_lines,
            "sample_count": sum(counts.values()),
            "priorities": counts,
            "truncated": was_truncated,
        }
    )


_ENTRYPOINT_ALLOWED_KEYS = frozenset(
    {
        "argv0",
        "catalina_base",
        "catalina_home",
        "prefix_dir",
        "config_file",
        "jar_or_war",
        "module",
        "script",
        "main_class",
        "entrypoint",
    }
)
_ENTRYPOINT_SAFE_VAL_RE = re.compile(r"^(?:\[REDACTED_PATH\]|[a-zA-Z0-9_./+\-]+)$")


def _validate_process_entrypoint_section(output: str) -> str:
    """驗證行程入口摘要區段僅含白名單鍵值，異常時 fail-closed 拒收。"""
    in_section = False
    for line in output.splitlines():
        stripped = line.strip()
        if stripped == "=== Process Entrypoint Hints (Allowlisted) ===":
            in_section = True
            continue
        if stripped.startswith("=== "):
            in_section = False
            continue
        if not in_section or not stripped:
            continue
        if stripped in ("entrypoint=none", "entrypoint=unavailable (權限不足或行程已結束)"):
            continue
        if "=" not in stripped:
            return "[ERROR] 行程入口摘要包含非白名單欄位，已捨棄內容。"
        key, val = stripped.split("=", 1)
        if key not in _ENTRYPOINT_ALLOWED_KEYS or not _ENTRYPOINT_SAFE_VAL_RE.match(val) or ".." in val.split("/"):
            return "[ERROR] 行程入口摘要包含非白名單欄位，已捨棄內容。"
    return output


def rhel_process_inspect(
    pid: str = "",
    search: str = "",
    sort_by: str = "cpu",
    show_selinux: bool = False,
    max_lines: int = 50,
    ssh_host: str = "",
    ssh_port: str = "",
    ssh_user: str = "",
    ssh_password: str = "",
    ssh_key_path: str = "",
) -> str:
    """深度探查 RHEL 行程資訊：指定 PID 檢視狀態、exe/cwd 與白名單入口識別（不含原始參數與 environ），或搜尋／排序。"""
    safe_lines = max(5, min(int(max_lines or 50), 100))

    if pid.strip():
        try:
            safe_pid = security.validate_pid(pid)
        except ValueError as exc:
            return ssh_client.audit_blocked(
                "rhel_process_inspect",
                f"pid={pid!r}",
                str(exc),
                ssh_host,
                ssh_port,
                ssh_user,
                redact=True,
            )
        denied_pat = security.denied_path_glob_pattern()
        denied_csv = shlex.quote(security.denied_path_keywords_csv())
        entry_awk = (
            'BEGIN {dn = split(denied_csv, da, ","); emitted = 0; jars = 0; '
            'scripts = 0; confs = 0; prefixes = 0; prev = ""} '
            "function is_denied(v,    low, i) { "
            "low = tolower(v); "
            'for (i = 1; i <= dn; i++) if (da[i] != "" && index(low, da[i]) > 0) return 1; '
            "return 0 "
            "} "
            "function is_safe_path(v) { "
            'return (v ~ /^[a-zA-Z0-9_.\\/+\\-]+$/ && v !~ /^-/ && index(v, "..") == 0) '
            "} "
            "function is_safe_conf(v) { "
            "return (is_safe_path(v) && tolower(v) ~ /\\.(conf|cnf|ini|cfg)$/) "
            "} "
            "function emit(k, v) { "
            "if (emitted < 10) { "
            'print k "=" (is_denied(v) ? "[REDACTED_PATH]" : v); '
            "emitted++ "
            "} "
            "} "
            '{ if ($0 == "") next } '
            "NR == 1 { "
            "if ($0 ~ /^nginx:[[:space:]]+master[[:space:]]+process[[:space:]]+/) { "
            'sub(/^nginx:[[:space:]]+master[[:space:]]+process[[:space:]]+/, ""); '
            "n = split($0, tok, /[[:space:]]+/); "
            'if (n >= 1 && is_safe_path(tok[1])) emit("argv0", tok[1]); '
            "for (i = 2; i <= n; i++) { "
            'if (tok[i - 1] == "-p" && is_safe_path(tok[i]) && tok[i] ~ /^\\// && prefixes < 2) { '
            'emit("prefix_dir", tok[i]); prefixes++ '
            '} else if ((tok[i - 1] == "-c" || tok[i - 1] == "-f") && is_safe_conf(tok[i]) && confs < 3) { '
            'emit("config_file", tok[i]); confs++ '
            "} "
            "} "
            'prev = ""; next '
            "} "
            "if ($0 ~ /^nginx:[[:space:]]+(worker|cache)/) { "
            'emit("argv0", "nginx"); prev = ""; next '
            "} "
            'if (is_safe_path($0)) emit("argv0", $0); '
            "prev = $0; next "
            "} "
            "{ "
            "if ($0 ~ /^-Dcatalina\\.base=\\//) { "
            'v = substr($0, 17); if (is_safe_path(v)) emit("catalina_base", v) '
            "} else if ($0 ~ /^-Dcatalina\\.home=\\//) { "
            'v = substr($0, 17); if (is_safe_path(v)) emit("catalina_home", v) '
            '} else if (prev == "-m" && $0 ~ /^[a-zA-Z0-9_]+(\\.[a-zA-Z0-9_]+)*$/) { '
            'emit("module", $0) '
            '} else if ($0 == "org.apache.catalina.startup.Bootstrap") { '
            'emit("main_class", $0) '
            '} else if ((prev == "-c" || prev == "-f" || prev == "--config" || prev == "--defaults-file") '
            "&& is_safe_conf($0) && confs < 3) { "
            'emit("config_file", $0); confs++ '
            "} else if ($0 ~ /^--(config|defaults-file|defaults-extra-file)=/) { "
            'eq = index($0, "="); v = substr($0, eq + 1); '
            'if (is_safe_conf(v) && confs < 3) { emit("config_file", v); confs++ } '
            '} else if (prev == "-p" && is_safe_path($0) && $0 ~ /^\\// && prefixes < 2) { '
            'emit("prefix_dir", $0); prefixes++ '
            "} else if (is_safe_path($0) && tolower($0) ~ /\\.(jar|war)$/ && jars < 3) { "
            'emit("jar_or_war", $0); jars++ '
            "} else if (is_safe_path($0) && tolower($0) ~ /\\.(py|js|mjs|cjs|ts|sh)$/ && scripts < 2) { "
            'emit("script", $0); scripts++ '
            "} else if ($0 ~ /^\\// && is_safe_conf($0) && confs < 3) { "
            'emit("config_file", $0); confs++ '
            "} "
            "prev = $0 "
            "} "
            'END { if (emitted == 0) print "entrypoint=none" }'
        )
        cmd = (
            f"echo '=== Process Detail (PID: {safe_pid}) ===' && "
            f"ps -p {safe_pid} -o pid,ppid,user,stat,comm 2>/dev/null || echo '行程不存在或已終止'; "
            "echo '=== Process Status Summary ===' && "
            f"(cat /proc/{safe_pid}/status 2>/dev/null | "
            "grep -E '^(Name|State|Tgid|Pid|PPid|Uid|Gid|Threads|VmRSS|VmSize)' || true); "
            "echo '=== Process Runtime Paths ===' && "
            f'for k in exe cwd; do p=$(readlink -f "/proc/{safe_pid}/$k" 2>/dev/null || true); '
            'if [ -z "$p" ]; then echo "$k=unavailable (權限不足或行程已結束)"; '
            "else low=$(printf '%s' \"$p\" | LC_ALL=C tr '[:upper:]' '[:lower:]'); "
            f'case "$low" in {denied_pat}) echo "$k=[REDACTED_PATH]" ;; '
            '*) echo "$k=$p" ;; esac; fi; done; '
            "echo '=== Process Entrypoint Hints (Allowlisted) ===' && "
            f'if [ ! -r "/proc/{safe_pid}/cmdline" ]; then '
            "echo 'entrypoint=unavailable (權限不足或行程已結束)'; "
            f"else (tr '\\0' '\\n' < \"/proc/{safe_pid}/cmdline\" 2>/dev/null || true) | "
            f"awk -v denied_csv={denied_csv} '{entry_awk}'; fi; "
            "echo '=== Process SELinux Label ===' && "
            f"(ps -q {safe_pid} -o pid,user,label,comm 2>/dev/null || echo '無 SELinux 標籤資訊')"
        )
        result = ssh_client.run_remote(
            cmd, ssh_host, ssh_port, ssh_user, ssh_password, ssh_key_path, tool_name="rhel_process_inspect"
        )
        if ssh_client.is_transport_or_auth_error(result) or result.startswith("[ERROR]"):
            return result
        return _validate_process_entrypoint_section(result)

    cols = "pid,ppid,user,%cpu,%mem,stat,label,comm" if show_selinux else "pid,ppid,user,%cpu,%mem,stat,comm"

    if search.strip():
        try:
            safe_search = security.validate_search_pattern(search, "search")
        except ValueError as exc:
            return ssh_client.audit_blocked(
                "rhel_process_inspect",
                f"search={search!r}",
                str(exc),
                ssh_host,
                ssh_port,
                ssh_user,
                redact=True,
            )
        quoted_search = shlex.quote(safe_search)
        cmd = (
            f"echo '=== Search Processes matching {quoted_search} ===' && "
            f"ps -eo {cols} | awk -v q={quoted_search} -v lim={safe_lines} "
            "'NR==1 {hdr=$0; next} "
            "index(tolower($0), tolower(q)) > 0 { "
            "if (found == 0) print hdr; if (found < lim) print; found++ } "
            'END { if (found == 0) print "查無符合條件的行程" }\''
        )
        return ssh_client.run_remote(
            cmd, ssh_host, ssh_port, ssh_user, ssh_password, ssh_key_path, tool_name="rhel_process_inspect"
        )

    sort_clean = sort_by.strip().lower()
    if sort_clean not in security.VALID_SORT_KEYS:
        return ssh_client.audit_blocked(
            "rhel_process_inspect",
            f"sort_by={sort_by!r}",
            "非法的 sort_by 參數（僅允許 'cpu'、'mem' 或 'memory'）。",
            ssh_host,
            ssh_port,
            ssh_user,
        )

    sort_col = "-%mem" if sort_clean in ("mem", "memory") else "-%cpu"
    cmd = (
        f"echo '=== Top Processes (sorted by {sort_clean}) ===' && "
        f"ps -eo {cols} --sort={sort_col} | sed -n '1,{safe_lines}p'"
    )
    return ssh_client.run_remote(
        cmd, ssh_host, ssh_port, ssh_user, ssh_password, ssh_key_path, tool_name="rhel_process_inspect"
    )


def register(mcp: Any) -> None:
    """註冊 RHEL 服務、日誌與行程工具至 MCPServer。"""
    for fn in (rhel_service_status, rhel_query_journal, rhel_process_inspect):
        mcp.tool()(fn)
