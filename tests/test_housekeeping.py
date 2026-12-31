"""Housekeeper 自動管家維護單元測試。"""

import asyncio
import json
import os
import sqlite3
import time
from unittest.mock import Mock, patch

import pytest

from pocket_agent.frontend.cli.commands import CommandHandler
from pocket_agent.frontend.cli.state import CliState
from pocket_agent.system.housekeeping import Housekeeper
from pocket_agent.tools import fs
from pocket_agent.tools.search_index import WorkspaceSearchIndex


def test_housekeeper_clean_legacy_root_logs(tmp_path):
    fake_cwd = tmp_path / "repo"
    fake_cwd.mkdir()
    fake_root_log = fake_cwd / "agent.log"
    fake_root_log.write_text("old root log", encoding="utf-8")

    fake_log_dir = tmp_path / "agents_logs"
    fake_log_dir.mkdir()
    active_log = fake_log_dir / "agent.log"
    active_log.write_text("active log", encoding="utf-8")

    hk = Housekeeper(
        target_log_dir=fake_log_dir,
        target_scratch_dir=tmp_path / "scratch",
        cwd=fake_cwd,
    )
    cleaned = hk.clean_legacy_root_logs()
    assert cleaned == 1
    assert not fake_root_log.exists()
    assert active_log.exists()


def test_housekeeper_clean_scratch_outputs_ttl_and_whitelist(tmp_path):
    scratch_dir = tmp_path / "scratch"
    outputs_dir = scratch_dir / "outputs"
    outputs_dir.mkdir(parents=True)

    now = time.time()
    ten_days_ago = now - (10 * 86400)

    # 1. 過期落盤日誌 (應刪除)
    old_log = outputs_dir / "tool_old_123.log"
    old_log.write_text("old output", encoding="utf-8")
    os.utime(old_log, (ten_days_ago, ten_days_ago))

    # 2. 新落盤日誌 (應保留)
    new_log = outputs_dir / "tool_new_456.log"
    new_log.write_text("new output", encoding="utf-8")

    # 3. 受保護筆記 (應保留)
    notes_file = outputs_dir / "notes.md"
    notes_file.write_text("my notes", encoding="utf-8")
    os.utime(notes_file, (ten_days_ago, ten_days_ago))

    # 4. .keep 標記檔案 (應保留)
    keep_file = outputs_dir / "archive.keep"
    keep_file.write_text("important data", encoding="utf-8")
    os.utime(keep_file, (ten_days_ago, ten_days_ago))

    hk = Housekeeper(
        target_log_dir=tmp_path / "logs",
        target_scratch_dir=scratch_dir,
    )
    count, freed = hk.clean_scratch_outputs(ttl_days=7)

    assert count == 1
    assert freed > 0
    assert not old_log.exists()
    assert new_log.exists()
    assert notes_file.exists()
    assert keep_file.exists()


def test_housekeeper_clean_scratch_outputs_max_files(tmp_path):
    scratch_dir = tmp_path / "scratch"
    outputs_dir = scratch_dir / "outputs"
    outputs_dir.mkdir(parents=True)

    now = time.time()
    created_files = []
    for i in range(15):
        f = outputs_dir / f"output_{i:02d}.log"
        f.write_text(f"content {i}", encoding="utf-8")
        file_time = now - (15 - i) * 60  # 每檔間隔 1 分鐘
        os.utime(f, (file_time, file_time))
        created_files.append(f)

    hk = Housekeeper(
        target_log_dir=tmp_path / "logs",
        target_scratch_dir=scratch_dir,
    )
    # TTL 設很大，但上限只保留 10 檔
    count, _freed = hk.clean_scratch_outputs(ttl_days=30, max_files=10)

    assert count == 5
    surviving = list(outputs_dir.glob("*.log"))
    assert len(surviving) == 10
    # 最舊的 5 個應被刪除 (output_00 ~ output_04)
    for i in range(5):
        assert not created_files[i].exists()
    # 最新的 10 個保留 (output_05 ~ output_14)
    for i in range(5, 15):
        assert created_files[i].exists()


@pytest.mark.parametrize(
    ("protected_template", "expired_name"),
    [
        ("agent_{today}.log", "agent.log"),
        ("agent_{today}.log.1", "agent.log.1"),
        ("mcp_stdio_{today}.log", "mcp_stdio.log"),
        ("mcp_stdio_{today}.log.1", "mcp_stdio_2020-01-01.log"),
        ("mcp_audit_{today}.log", "mcp_audit_2020-01-01.log"),
        ("mcp_audit_{today}.log.1", "agent_2020-01-01.log"),
    ],
)
def test_housekeeper_clean_logs_preserves_protected_logs(tmp_path, protected_template: str, expired_name: str):
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True)

    twenty_days_ago = time.time() - (20 * 86400)
    today_str = time.strftime("%Y-%m-%d")
    protected_name = protected_template.format(today=today_str)

    protected_log = log_dir / protected_name
    protected_log.write_text("protected", encoding="utf-8")
    os.utime(protected_log, (twenty_days_ago, twenty_days_ago))

    old_rotated = log_dir / expired_name
    old_rotated.write_text("old rotated", encoding="utf-8")
    os.utime(old_rotated, (twenty_days_ago, twenty_days_ago))

    hk = Housekeeper(target_log_dir=log_dir, target_scratch_dir=tmp_path / "scratch")
    count, _freed = hk.clean_logs(ttl_days=7)

    assert count == 1
    assert protected_log.exists()
    assert not old_rotated.exists()


def test_housekeeper_env_config_parsing(tmp_path, monkeypatch):
    hk = Housekeeper(
        target_log_dir=tmp_path / "logs",
        target_scratch_dir=tmp_path / "scratch",
    )
    monkeypatch.setenv("POCKET_AGENT_HOUSEKEEPING_ENABLED", "false")
    assert hk.is_enabled is False
    monkeypatch.setenv("POCKET_AGENT_HOUSEKEEPING_ENABLED", "0")
    assert hk.is_enabled is False
    monkeypatch.setenv("POCKET_AGENT_HOUSEKEEPING_ENABLED", "true")
    assert hk.is_enabled is True

    monkeypatch.setenv("POCKET_AGENT_HOUSEKEEPING_TTL_DAYS", "not_a_number")
    assert hk.ttl_days == 7
    monkeypatch.setenv("POCKET_AGENT_HOUSEKEEPING_TTL_DAYS", "-5")
    assert hk.ttl_days == 1
    monkeypatch.setenv("POCKET_AGENT_HOUSEKEEPING_MAX_FILES", "0")
    assert hk.max_files == 1
    monkeypatch.setenv("POCKET_AGENT_HOUSEKEEPING_MAX_SIZE_MB", "0")
    assert hk.max_size_mb == 1
    monkeypatch.setenv("POCKET_AGENT_HOUSEKEEPING_SESSION_TTL_DAYS", "not_a_number")
    assert hk.session_ttl_days == 30
    monkeypatch.setenv("POCKET_AGENT_HOUSEKEEPING_SESSION_TTL_DAYS", "0")
    assert hk.session_ttl_days == 1
    monkeypatch.setenv("POCKET_AGENT_HOUSEKEEPING_SESSION_TTL_DAYS", "45")
    assert hk.session_ttl_days == 45


def test_housekeeper_clean_scratch_clipboard_and_checkpoints(tmp_path):
    scratch_dir = tmp_path / "scratch"
    clip_dir = scratch_dir / "clipboard"
    clip_dir.mkdir(parents=True)

    now = time.time()
    ten_days_ago = now - (10 * 86400)

    old_shot = clip_dir / "screenshot_20260101_000000_abcd1234.png"
    old_shot.write_bytes(b"old png")
    os.utime(old_shot, (ten_days_ago, ten_days_ago))

    new_shot = clip_dir / "screenshot_20261116_000000_efgh5678.png"
    new_shot.write_bytes(b"new png")

    ckpt = scratch_dir / "research_checkpoint.md"
    ckpt.write_text("old checkpoint", encoding="utf-8")
    os.utime(ckpt, (ten_days_ago, ten_days_ago))

    hk = Housekeeper(
        target_log_dir=tmp_path / "logs",
        target_scratch_dir=scratch_dir,
    )
    c1, _ = hk.clean_scratch_clipboard(ttl_days=7)
    c2, _ = hk.clean_scratch_checkpoints(ttl_days=7)

    assert c1 == 1
    assert not old_shot.exists()
    assert new_shot.exists()
    assert c2 == 1
    assert not ckpt.exists()


def test_housekeeper_run_cleanup_returns_stats_and_respects_cooldown(tmp_path, monkeypatch):
    fake_user_dir = tmp_path / "user"
    ws_dir = fake_user_dir / "workspaces" / "ws"
    log_d = ws_dir / "logs"
    scratch_d = ws_dir / "scratch"
    (scratch_d / "outputs").mkdir(parents=True)
    log_d.mkdir(parents=True)

    active_log = log_d / "agent.log"
    active_log.write_text("active", encoding="utf-8")
    fresh_out = scratch_d / "outputs" / "fresh.log"
    fresh_out.write_text("fresh", encoding="utf-8")

    monkeypatch.setattr("pocket_agent.system.housekeeping.user_dir", lambda: fake_user_dir)

    hk = Housekeeper(
        target_log_dir=log_d,
        target_scratch_dir=scratch_d,
        cwd=tmp_path,
        timestamp_file=tmp_path / "ts",
    )
    res1 = hk.run_cleanup(force=False)
    assert res1["status"] == "success"
    assert res1["cleaned_files"] == 0
    assert res1["remaining_files"] == 2
    assert res1["ttl_days"] == 7
    assert res1["log_ttl_days"] == 14

    res2 = hk.run_cleanup(force=False)
    assert res2["status"] == "cooldown"

    res3 = hk.run_cleanup(force=True)
    assert res3["status"] == "success"
    assert res3["remaining_files"] == 2


def test_cli_clean_command_output():
    renderer = Mock()
    agent = Mock()
    agent.workspace_dirs = []
    handler = CommandHandler(agent, CliState("openai", "model"), Mock(), renderer, [])

    with patch(
        "pocket_agent.system.housekeeping.default_housekeeper.run_cleanup",
        return_value={
            "status": "success",
            "cleaned_files": 0,
            "freed_bytes": 0,
            "freed_mb": 0.0,
            "remaining_files": 3,
            "remaining_mb": 0.12,
            "ttl_days": 7,
            "log_ttl_days": 14,
            "session_ttl_days": 30,
        },
    ):
        asyncio.run(handler.dispatch("/clean"))

    messages = [call.args[0] for call in renderer.message.call_args_list]
    assert len(messages) == 2
    assert "保留 3 個未過期或受保護檔案" in messages[0]
    assert "0.12 MB" in messages[0]
    assert "暫存 7 天／日誌 14 天／對話 30 天" in messages[0]
    assert "/prune" in messages[1]


def test_housekeeper_clean_backups_tiered_ttl_and_map_sync(tmp_path):
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(parents=True)

    now = time.time()
    ten_days_ago = now - (10 * 86400)
    thirty_days_ago = now - (30 * 86400)

    # 1. 孤兒備份（10 天，超過 7 天應刪除）
    old_orphan = backup_dir / "20260101_000000_aaaa1111_deadbeef_orphan.py"
    old_orphan.write_text("old orphan", encoding="utf-8")
    os.utime(old_orphan, (ten_days_ago, ten_days_ago))

    # 2. 活躍備份（10 天，未達 28 天應保留）
    fresh_active = backup_dir / "20260101_000000_bbbb2222_deadbeef_keep.py"
    fresh_active.write_text("fresh active", encoding="utf-8")
    os.utime(fresh_active, (ten_days_ago, ten_days_ago))

    # 3. 過期活躍備份（30 天，超過 28 天應刪除並從映射表移除）
    stale_active = backup_dir / "20251201_000000_cccc3333_deadbeef_stale.py"
    stale_active.write_text("stale active", encoding="utf-8")
    os.utime(stale_active, (thirty_days_ago, thirty_days_ago))

    map_file = backup_dir / "latest_backup_map.json"
    map_file.write_text(
        json.dumps(
            {
                "/repo/keep.py": str(fresh_active),
                "/repo/stale.py": str(stale_active),
            }
        ),
        encoding="utf-8",
    )

    hk = Housekeeper(
        target_log_dir=tmp_path / "logs",
        target_scratch_dir=tmp_path / "scratch",
    )
    count, freed = hk.clean_backups(ttl_days=7, max_size_mb=200, backup_dir=backup_dir)

    assert count == 2
    assert freed > 0
    assert not old_orphan.exists()
    assert fresh_active.exists()
    assert not stale_active.exists()

    updated_map = json.loads(map_file.read_text(encoding="utf-8"))
    assert "/repo/keep.py" in updated_map
    assert "/repo/stale.py" not in updated_map


def test_housekeeper_clean_all_workspaces_removes_empty_dirs(tmp_path, monkeypatch):
    fake_user_dir = tmp_path / "user"
    ws_root = fake_user_dir / "workspaces"

    # 1. 僅含過期檔案的非當前工作區：清理後應連同空目錄一起移除
    empty_ws = ws_root / "stale-empty-ws"
    (empty_ws / "scratch" / "outputs").mkdir(parents=True)
    (empty_ws / "logs").mkdir(parents=True)
    expired_file = empty_ws / "scratch" / "outputs" / "old.log"
    expired_file.write_text("old", encoding="utf-8")
    ten_days_ago = time.time() - (10 * 86400)
    os.utime(expired_file, (ten_days_ago, ten_days_ago))

    # 2. 含受保護筆記之工作區：目錄必須保留
    protected_ws = ws_root / "protected-ws"
    (protected_ws / "scratch" / "outputs").mkdir(parents=True)
    notes = protected_ws / "scratch" / "outputs" / "notes.md"
    notes.write_text("important", encoding="utf-8")
    os.utime(notes, (ten_days_ago, ten_days_ago))

    # 2.5 含近期未過期檔案之工作區：應完整保留
    fresh_ws = ws_root / "fresh-ws"
    (fresh_ws / "scratch" / "outputs").mkdir(parents=True)
    fresh_log = fresh_ws / "scratch" / "outputs" / "fresh.log"
    fresh_log.write_text("fresh", encoding="utf-8")

    # 3. 當前使用中工作區：即使為空也不可移除
    cur_ws = ws_root / "current-ws"
    (cur_ws / "logs").mkdir(parents=True)
    (cur_ws / "scratch").mkdir(parents=True)

    monkeypatch.setattr("pocket_agent.system.housekeeping.user_dir", lambda: fake_user_dir)

    hk = Housekeeper(
        target_log_dir=cur_ws / "logs",
        target_scratch_dir=cur_ws / "scratch",
    )
    cleaned, _ = hk.clean_all_workspaces(ttl_days=7)

    assert cleaned == 1
    assert not empty_ws.exists()
    assert protected_ws.exists()
    assert notes.exists()
    assert fresh_log.exists()
    assert cur_ws.exists()


def test_housekeeper_clean_all_session_scratches_and_run_cleanup(tmp_path, monkeypatch):
    fake_user_dir = tmp_path / "user"
    scratch_root_dir = fake_user_dir / "scratch"
    ten_days_ago = time.time() - (10 * 86400)

    # 1. 其他過期會話暫存：清理後應連同空目錄一起移除
    old_sess = scratch_root_dir / "sess-expired"
    (old_sess / "outputs").mkdir(parents=True)
    old_log = old_sess / "outputs" / "out.log"
    old_log.write_text("expired", encoding="utf-8")
    os.utime(old_log, (ten_days_ago, ten_days_ago))

    # 2. 其他含受保護筆記之會話：目錄必須保留
    prot_sess = scratch_root_dir / "sess-protected"
    (prot_sess / "notes").mkdir(parents=True)
    notes = prot_sess / "notes" / "notes.md"
    notes.write_text("keep", encoding="utf-8")
    os.utime(notes, (ten_days_ago, ten_days_ago))

    # 3. 當前進行中會話：空目錄亦保留
    cur_sess = scratch_root_dir / "sess-current"
    cur_sess.mkdir(parents=True)

    monkeypatch.setattr("pocket_agent.system.housekeeping.user_dir", lambda: fake_user_dir)
    monkeypatch.setattr("pocket_agent.system.paths.user_dir", lambda: fake_user_dir)

    hk = Housekeeper(
        target_log_dir=fake_user_dir / "logs",
        target_scratch_dir=cur_sess,
        cwd=tmp_path,
        timestamp_file=tmp_path / "ts",
    )
    res = hk.run_cleanup(force=True)
    assert res["status"] == "success"
    assert res["cleaned_files"] == 1
    assert not old_sess.exists()
    assert prot_sess.exists()
    assert notes.exists()
    assert cur_sess.exists()


def test_housekeeper_clean_search_index_and_legacy_codebase_db(tmp_path):
    """驗證 Housekeeper.clean_search_index() 可清理過期索引列與舊版 codebase_index.db。"""
    proj = tmp_path / "proj"
    proj.mkdir()
    live = proj / "live.py"
    dead = proj / "dead.py"
    live.write_text("LIVE_TOKEN = 1\n", encoding="utf-8")
    dead.write_text("DEAD_TOKEN = 1\n", encoding="utf-8")

    fake_user = tmp_path / "home_pocket"
    db_dir = fake_user / "db"
    db_dir.mkdir(parents=True)
    db_path = db_dir / "hk_idx.db"

    idx = WorkspaceSearchIndex(db_path=db_path)
    scanned, _ = fs.iter_workspace_files([proj], [str(proj)])
    idx.sync_and_query_candidates(scanned, [proj], "LIVE_TOKEN", fs.read_text_file_safe)
    assert db_path.is_file()

    dead.unlink()
    assert idx.prune_stale_rows() == 1

    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE file_meta SET last_seen = ?", (time.time() - 30 * 86400,))
        conn.commit()

    legacy = db_dir / "codebase_index.db"
    legacy_wal = db_dir / "codebase_index.db-wal"
    legacy.write_bytes(b"legacy-sqlite-data")
    legacy_wal.write_bytes(b"legacy-wal-data")

    hk = Housekeeper(target_log_dir=tmp_path / "logs", target_scratch_dir=tmp_path / "scratch", cwd=proj)
    with (
        patch("pocket_agent.system.housekeeping.user_dir", return_value=fake_user),
        patch("pocket_agent.tools.search_index.user_dir", return_value=fake_user),
    ):
        hk.clean_search_index(ttl_days=7, max_size_mb=64, db_path=db_path)
        cleaned, freed = hk.clean_search_index(ttl_days=7, max_size_mb=64)

    assert cleaned >= 1
    assert freed >= len(b"legacy-sqlite-data") + len(b"legacy-wal-data")
    assert not legacy.exists()
    assert not legacy_wal.exists()
    with sqlite3.connect(db_path) as conn:
        remaining = conn.execute("SELECT COUNT(*) FROM file_meta").fetchone()[0]
    assert remaining == 0


def test_housekeeper_pipeline_and_scratch_spec_consistency(tmp_path, monkeypatch):
    """驗證 ScratchTargetSpec 單一來源與 _build_cleanup_pipeline() 啟用旗標及彙總正確性。"""
    from pocket_agent.system.housekeeping import _SCRATCH_TARGET_SPECS

    fake_user_dir = tmp_path / "user"
    monkeypatch.setattr("pocket_agent.system.housekeeping.user_dir", lambda: fake_user_dir)
    monkeypatch.setattr("pocket_agent.system.paths.user_dir", lambda: fake_user_dir)

    custom_hk = Housekeeper(
        target_log_dir=tmp_path / "custom_logs",
        target_scratch_dir=tmp_path / "custom_scratch",
        cwd=tmp_path,
        timestamp_file=tmp_path / "ts_custom",
    )
    custom_steps = {step.name: step for step in custom_hk._build_cleanup_pipeline()}
    assert custom_steps["search_index"].enabled is False
    assert custom_steps["sessions"].enabled is False
    for spec in _SCRATCH_TARGET_SPECS:
        assert f"scratch_{spec.key}" in custom_steps
        assert custom_steps[f"scratch_{spec.key}"].enabled is True

    default_hk = Housekeeper(cwd=tmp_path, timestamp_file=tmp_path / "ts_default")
    default_steps = {step.name: step for step in default_hk._build_cleanup_pipeline()}
    assert default_steps["search_index"].enabled is True
    assert default_steps["sessions"].enabled is True
    assert default_steps["scratch_sandbox_tmp"].enabled is True


def test_housekeeper_cleans_stale_sandbox_tmp_and_preserves_active_runs(tmp_path, monkeypatch):
    """驗證 sandbox_tmp 逾時回收、保護執行中目錄、移除空父目錄與跨會話清理。"""
    import os

    from pocket_agent.system.win_low_il import cleanup_low_il_sandbox_tmp

    fake_user = tmp_path / "user"
    current_scratch = fake_user / "scratch" / "cur_sess"
    old_sess = fake_user / "scratch" / "old_sess"
    monkeypatch.setattr("pocket_agent.system.housekeeping.user_dir", lambda: fake_user)
    monkeypatch.setattr("pocket_agent.system.paths.user_dir", lambda: fake_user)

    stale_ts = time.time() - 7200
    stale_run = current_scratch / "sandbox_tmp" / "stale_run"
    stale_file = stale_run / "cache.bin"
    stale_run.mkdir(parents=True)
    stale_file.write_bytes(b"x" * 100)
    os.utime(stale_file, (stale_ts, stale_ts))
    os.utime(stale_run, (stale_ts, stale_ts))

    active_run = current_scratch / "sandbox_tmp" / "active_run"
    active_file = active_run / "live.bin"
    active_run.mkdir(parents=True)
    active_file.write_bytes(b"y" * 50)

    old_run = old_sess / "sandbox_tmp" / "old_run"
    old_file = old_run / "a.tmp"
    old_run.mkdir(parents=True)
    old_file.write_bytes(b"z" * 40)
    os.utime(old_file, (stale_ts, stale_ts))
    os.utime(old_run, (stale_ts, stale_ts))

    hk = Housekeeper(
        target_log_dir=tmp_path / "logs",
        target_scratch_dir=current_scratch,
        cwd=tmp_path,
        timestamp_file=tmp_path / "ts",
    )
    res = hk.run_cleanup(force=True)
    assert res["status"] == "success"
    assert res["cleaned_files"] == 2
    assert res["freed_bytes"] == 140
    assert res["remaining_files"] == 1
    assert not stale_run.exists()
    assert not old_sess.exists()
    assert active_file.is_file()

    # 執行中目錄改為過期後再清理，空 sandbox_tmp/ 父目錄應一併移除
    os.utime(active_file, (stale_ts, stale_ts))
    os.utime(active_run, (stale_ts, stale_ts))
    cleaned, freed = hk.clean_sandbox_tmp()
    assert (cleaned, freed) == (1, 50)
    assert not (current_scratch / "sandbox_tmp").exists()

    # cleanup_low_il_sandbox_tmp：有兄弟目錄時保留父目錄，全部刪完時移除空父目錄
    run1 = tmp_path / "s" / "sandbox_tmp" / "r1"
    run2 = tmp_path / "s" / "sandbox_tmp" / "r2"
    run1.mkdir(parents=True)
    run2.mkdir(parents=True)
    cleanup_low_il_sandbox_tmp(run1)
    assert not run1.exists()
    assert (tmp_path / "s" / "sandbox_tmp").is_dir()
    cleanup_low_il_sandbox_tmp(run2)
    assert not (tmp_path / "s" / "sandbox_tmp").exists()

    # 系統暫存區 pocket_agent_sandbox_tmp 逾時回收與執行中保護
    sys_sb_root = tmp_path / "sys_tmp" / "pocket_agent_sandbox_tmp"
    sys_stale = sys_sb_root / "stale_sys"
    sys_stale_file = sys_stale / "tmp.dat"
    sys_stale.mkdir(parents=True)
    sys_stale_file.write_bytes(b"s" * 30)
    os.utime(sys_stale_file, (stale_ts, stale_ts))
    os.utime(sys_stale, (stale_ts, stale_ts))

    sys_active = sys_sb_root / "active_sys"
    sys_active_file = sys_active / "live.dat"
    sys_active.mkdir(parents=True)
    sys_active_file.write_bytes(b"a" * 20)

    monkeypatch.setattr("pocket_agent.system.housekeeping.get_low_il_sandbox_tmp_root", lambda: sys_sb_root)
    default_hk = Housekeeper(cwd=tmp_path, timestamp_file=tmp_path / "ts_sys")
    cleaned_sys, freed_sys = default_hk.clean_sandbox_tmp()
    assert (cleaned_sys, freed_sys) == (1, 30)
    assert not sys_stale.exists()
    assert sys_active_file.is_file()


def test_housekeeper_clean_sessions_ttl_active_guard_and_tmp(tmp_path, monkeypatch):
    """驗證 clean_sessions 無總筆數保留下限、保護作用中會話、同步清除 scratch 與清理逾時 .tmp。"""
    from pocket_agent.system.paths import session_scope

    fake_user = tmp_path / "user"
    sess_dir = fake_user / "sessions"
    sess_dir.mkdir(parents=True)
    monkeypatch.setattr("pocket_agent.system.housekeeping.user_dir", lambda: fake_user)
    monkeypatch.setattr("pocket_agent.system.paths.user_dir", lambda: fake_user)

    now = time.time()
    forty_days_ago = now - (40 * 86400)
    two_hours_ago = now - 7200

    # 1. 合法但超過 30 天的歷史對話（總數 < 20 仍應刪除，含對應 scratch）
    old_valid = sess_dir / "old-valid.json"
    old_valid.write_text(
        json.dumps({"payload": json.dumps({"id": "old-valid", "updated_at": forty_days_ago})}),
        encoding="utf-8",
    )
    old_scratch = fake_user / "scratch" / "old-valid"
    old_scratch.mkdir(parents=True)
    (old_scratch / "notes.md").write_text("stale scratch", encoding="utf-8")

    # 2. 合法且未滿 30 天的近期對話（應保留）
    recent_valid = sess_dir / "recent-valid.json"
    recent_valid.write_text(
        json.dumps({"payload": json.dumps({"id": "recent-valid", "updated_at": now - (5 * 86400)})}),
        encoding="utf-8",
    )

    # 3. 作用中會話（即使超過 30 天亦應保護）
    active_old = sess_dir / "active-old.json"
    active_old.write_text(
        json.dumps({"payload": json.dumps({"id": "active-old", "updated_at": forty_days_ago})}),
        encoding="utf-8",
    )

    # 4. 毀損／未簽章且 mtime 超過 30 天的孤兒 .json（應刪除）
    corrupt_old = sess_dir / "corrupt-old.json"
    corrupt_old.write_text("{broken json", encoding="utf-8")
    os.utime(corrupt_old, (forty_days_ago, forty_days_ago))

    # 5. 逾時與新鮮 .tmp 殘留檔
    stale_tmp = sess_dir / "old-valid-abc.tmp"
    stale_tmp.write_text("stale tmp", encoding="utf-8")
    os.utime(stale_tmp, (two_hours_ago, two_hours_ago))
    fresh_tmp = sess_dir / "recent-xyz.tmp"
    fresh_tmp.write_text("fresh tmp", encoding="utf-8")

    hk = Housekeeper(
        target_log_dir=tmp_path / "logs",
        target_scratch_dir=tmp_path / "scratch",
        target_sessions_dir=sess_dir,
        cwd=tmp_path,
        timestamp_file=tmp_path / "ts",
    )
    with session_scope("active-old"):
        cleaned, freed = hk.clean_sessions(ttl_days=30)

    assert cleaned == 3
    assert freed > 0
    assert not old_valid.exists()
    assert not old_scratch.exists()
    assert not corrupt_old.exists()
    assert not stale_tmp.exists()
    assert recent_valid.exists()
    assert active_old.exists()
    assert fresh_tmp.exists()
