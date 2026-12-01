"""取消與訊號的整合測試：CancellationScope、FS 寫入與 Hooks 生命週期。"""

import asyncio
import json
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from pocket_agent.core.cancellation import (
    CancellationScope,
    OperationCancelled,
    check_cancelled,
    current_scope,
    run_sync,
)
from pocket_agent.extensions import hooks
from pocket_agent.system.paths import user_dir
from pocket_agent.tools.fs import call_fs_tool


def test_scope_cancel_interrupts_run_sync_worker() -> None:
    """scope.cancel() 應能停止 run_sync worker 並由 scope.drain() 乾淨收尾。"""
    scope = CancellationScope()
    token = current_scope.set(scope)

    def long_work() -> str:
        for _ in range(100):
            if scope.cancelled.is_set():
                raise OperationCancelled
            time.sleep(0.05)
        return "done"

    async def _test() -> None:
        task = asyncio.create_task(run_sync(long_work))
        await asyncio.sleep(0.05)
        scope.cancel()
        with pytest.raises(OperationCancelled):
            await task
        await scope.drain()

    try:
        asyncio.run(_test())
    finally:
        current_scope.reset(token)


def test_run_sync_cancelled_before_submit() -> None:
    """取消在送出前生效：不應啟動 worker。"""

    async def _test() -> None:
        scope = CancellationScope()
        token = current_scope.set(scope)
        scope.cancel()

        called = False

        def worker() -> int:
            nonlocal called
            called = True
            return 42

        with pytest.raises(OperationCancelled):
            await run_sync(worker)

        assert not called
        current_scope.reset(token)

    asyncio.run(_test())


def test_run_sync_drains_after_cancel() -> None:
    """取消後 worker 已經在跑，scope.drain 會等待收尾。"""

    async def _test() -> None:
        scope = CancellationScope()
        token = current_scope.set(scope)

        done = asyncio.Event()

        def worker() -> int:
            time.sleep(0.1)
            done.set()
            return 1

        task = asyncio.create_task(run_sync(worker))
        await asyncio.sleep(0.02)
        scope.cancel()
        await task

        await asyncio.wait_for(done.wait(), timeout=1.0)
        await scope.drain()
        current_scope.reset(token)

    asyncio.run(_test())


def test_multiple_workers_and_prompts() -> None:
    """同時有多個 worker 與 prompt，cancel 會一次標記、drain 全部等待。"""

    async def _test() -> None:
        scope = CancellationScope()
        token = current_scope.set(scope)
        results: list[int] = []

        def work(x: int) -> int:
            time.sleep(0.05)
            results.append(x)
            return x

        scope.workers.update(asyncio.create_task(run_sync(work, i)) for i in range(3))
        await asyncio.sleep(0.01)
        scope.cancel()
        await scope.drain()
        assert len(results) == 3
        current_scope.reset(token)

    asyncio.run(_test())


def test_cancelled_propagates_to_check_cancelled() -> None:
    """check_cancelled 在取消後必須拋出。"""
    scope = CancellationScope()
    token = current_scope.set(scope)

    try:
        scope.cancel()
        with pytest.raises(OperationCancelled):
            check_cancelled()
    finally:
        current_scope.reset(token)


def test_fs_write_cancelled_before_run_sync_skips_confirm_and_write(tmp_path: Path) -> None:
    """取消在 run_sync 前生效：不呼叫確認、不建立檔案。"""

    async def _test() -> None:
        scope = CancellationScope()
        token = current_scope.set(scope)
        target = tmp_path / "new.txt"
        called = False

        def fake_confirm(_msg: str) -> bool:
            nonlocal called
            called = True
            return True

        try:
            scope.cancel()
            with pytest.raises(OperationCancelled):
                await run_sync(
                    call_fs_tool,
                    "write_to_file",
                    {"path": str(target), "content": "hello"},
                    fake_confirm,
                    [str(tmp_path)],
                )
            assert not called
            assert not target.exists()
        finally:
            current_scope.reset(token)

    asyncio.run(_test())


@pytest.mark.parametrize(
    ("tool_name", "initial_content", "extra_args", "expected_content"),
    [
        ("write_to_file", None, {"content": "new-data"}, None),
        ("replace_file_content", "original", {"target": "original", "replacement": "updated"}, "original"),
        ("append_to_file", "original", {"content": "+appended"}, "original"),
    ],
)
def test_fs_mutation_cancelled_during_confirm_skips_backup_and_write(
    tmp_path: Path,
    tool_name: str,
    initial_content: str | None,
    extra_args: dict[str, str],
    expected_content: str | None,
) -> None:
    """確認期間若 scope 已取消，應拒絕寫入／附加／替換且不建立備份。"""
    target = tmp_path / "target.txt"
    if initial_content is not None:
        target.write_text(initial_content, encoding="utf-8")

    scope = CancellationScope()
    token = current_scope.set(scope)

    def confirm_and_cancel(_msg: str) -> bool:
        scope.cancel()
        return True

    try:
        args = {"path": str(target), **extra_args}
        result = call_fs_tool(tool_name, args, confirm_and_cancel, [str(tmp_path)])
    finally:
        current_scope.reset(token)

    assert "[ERROR]" in result
    assert "操作已取消" in result
    if expected_content is None:
        assert not target.exists()
    else:
        assert target.read_text(encoding="utf-8") == expected_content
    backup_dir = user_dir() / "backups"
    backups = list(backup_dir.glob("*target.txt*")) if backup_dir.exists() else []
    assert backups == []


def test_hooks_stop_after_cancel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """取消後 run_hooks 應拋出 OperationCancelled，且不得啟動後續 hook。"""
    hooks_path = tmp_path / "hooks.json"
    hooks_path.write_text(
        json.dumps(
            [
                {"name": "hook1", "event": "test_event", "command": "echo 1"},
                {"name": "hook2", "event": "test_event", "command": "echo 2"},
                {"name": "hook3", "event": "test_event", "command": "echo 3"},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(hooks, "HOOKS_PATH", hooks_path)

    scope = CancellationScope()
    token = current_scope.set(scope)
    executed: list[str] = []

    def fake_subprocess_run(cmd: str, **_kwargs: object) -> MagicMock:
        executed.append(cmd)
        if len(executed) == 1:
            scope.cancel()
        return MagicMock(returncode=0)

    monkeypatch.setattr(hooks.subprocess, "run", fake_subprocess_run)

    try:
        with pytest.raises(OperationCancelled):
            hooks.run_hooks("test_event")
    finally:
        current_scope.reset(token)

    assert executed == ["echo 1"]
