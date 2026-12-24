#!/usr/bin/env python3
"""Pocket Agent — 命令列 (CLI) 模式"""

import asyncio
import runpy
import sys
from pathlib import Path

import click

from pocket_agent.system.compat import setup_asyncio_policy
from pocket_agent.system.env_guard import load_safe_dotenv
from pocket_agent.system.paths import bundle_dir, env_path


def _resolve_allowed_internal_mcp_script(raw_script: str) -> Path | None:
    """僅允許執行隨附於 bundle_dir()/mcp_servers 內的 Python MCP 腳本（防範 LOLBin）。"""
    if not raw_script or not str(raw_script).lower().endswith(".py"):
        return None
    try:
        mcp_root = (bundle_dir() / "mcp_servers").resolve(strict=False)
        target = Path(raw_script).resolve(strict=False)
        if not target.is_relative_to(mcp_root) or not target.is_file():
            return None
        return target
    except Exception:
        return None


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--internal-mcp-server":
        _allowed = _resolve_allowed_internal_mcp_script(sys.argv[2])
        if _allowed is None:
            print(f"[ERROR] Refused to execute unauthorized internal MCP script: {sys.argv[2]}", file=sys.stderr)
            raise SystemExit(1)
        sys.argv = [str(_allowed), *sys.argv[3:]]
        runpy.run_path(str(_allowed), run_name="__main__")
        raise SystemExit(0)
    elif len(sys.argv) >= 2 and sys.argv[1].endswith(".py") and Path(sys.argv[1]).is_file():
        _allowed = _resolve_allowed_internal_mcp_script(sys.argv[1])
        if _allowed is None:
            print(f"[ERROR] Refused to execute unauthorized script: {sys.argv[1]}", file=sys.stderr)
            raise SystemExit(1)
        sys.argv = [str(_allowed), *sys.argv[2:]]
        runpy.run_path(str(_allowed), run_name="__main__")
        raise SystemExit(0)

setup_asyncio_policy()
load_safe_dotenv(env_path())


# ── Entry point ───────────────────────────────────


@click.group(invoke_without_command=True)
@click.pass_context
@click.option("--cli", "--console", "--tui", is_flag=True, help="終端機模式（舊相容參數，現為預設）")
@click.option("--system", default="You are a helpful assistant.", help="System prompt")
@click.option("--resume", is_flag=True, help="啟動時自動恢復最近一次 session")
@click.option("-c", "--conversation", "session_id", default=None, help="啟動時載入指定 Session ID 並回放對話紀錄")
def main(ctx, cli, system, resume, session_id):
    """Pocket Agent — 用 OpenAI 帳號登入，不需要 API Key"""
    from pocket_agent.system.updater import update_manager

    update_manager.consume_launcher_env()
    if ctx.invoked_subcommand is None:
        if resume and session_id:
            from pocket_agent.system.i18n import t

            raise click.UsageError(t("cli.cli_resume_conflict"))
        from pocket_agent.frontend import CliFrontend

        strategy = CliFrontend()
        strategy.run(system, resume=resume, session_id=session_id)


@main.command("run")
@click.argument("prompt", required=False, default="")
@click.option("--system", default="You are a helpful assistant.", help="System prompt")
@click.option("--json", "json_output", is_flag=True, help="輸出結構化 JSON 執行報告至 stdout")
@click.option(
    "--json-schema", "json_schema_raw", default=None, help="強制回覆符合指定 JSON Schema（檔案路徑或 JSON 字串）"
)
@click.option("--accept-edits", is_flag=True, help="非互動模式自動核准工作區內檔案寫入")
@click.option("--profile", "tool_profile", default=None, help="覆寫工具配置檔 (auto / full / minimal / nano)")
@click.option("--model", default=None, help="暫時覆寫本次執行使用的模型名稱")
@click.option("-v", "--verbose", is_flag=True, help="於 stderr 顯示即時執行進度（終端機互動時預設自動啟用）")
def run_headless(prompt, system, json_output, json_schema_raw, accept_edits, tool_profile, model, verbose):
    """非互動單次執行模式（支援 stdin 管線與 JSON Schema 驗證）。"""
    from pocket_agent.frontend.headless import HeadlessFrontend, HeadlessOptions, load_json_schema_arg
    from pocket_agent.system.constants import HEADLESS_EXIT_ERROR

    stdin_text = sys.stdin.read() if not sys.stdin.isatty() else None
    if not (prompt or "").strip() and not (stdin_text or "").strip():
        click.echo("[ERROR] Must provide a prompt argument or pipe input via stdin.", err=True)
        raise SystemExit(HEADLESS_EXIT_ERROR)

    parsed_schema = None
    if json_schema_raw:
        try:
            parsed_schema = load_json_schema_arg(json_schema_raw)
        except Exception as exc:
            click.echo(f"[ERROR] Invalid --json-schema: {exc}", err=True)
            raise SystemExit(HEADLESS_EXIT_ERROR) from exc

    options = HeadlessOptions(
        prompt=prompt or "",
        stdin_text=stdin_text,
        system_prompt=system,
        json_output=json_output,
        json_schema=parsed_schema,
        accept_edits=accept_edits,
        tool_profile=tool_profile,
        model=model,
        verbose=verbose,
    )
    exit_code = HeadlessFrontend().run_once(options)
    raise SystemExit(exit_code)


@main.command()
def setup():
    """互動式設定精靈（CLI）"""
    from pocket_agent.system.wizard import run_setup

    run_setup()


@main.command()
def logout():
    """登出（清除本機 token）"""
    from pocket_agent.system.auth import logout as _lo

    _lo()


@main.command()
def update():
    """檢查並套用 GitHub 最新更新（僅限 Modern Portable 版）"""
    from rich.console import Console

    from pocket_agent.system.i18n import t
    from pocket_agent.system.updater import EXIT_CODE_UPDATE_APPLY_ONLY, get_current_build_info, update_manager

    console = Console()
    if not update_manager.is_supported():
        console.print(f"[yellow]{t('misc_cmd.update_unsupported')}[/yellow]")
        return

    try:
        staged = asyncio.run(
            update_manager.download_and_stage(
                on_status=lambda msg: console.print(f"[cyan]{msg}[/cyan]"),
            )
        )
    except Exception as exc:
        console.print(f"[red]{t('misc_cmd.update_failed', error=exc)}[/red]")
        raise SystemExit(1) from exc

    if staged is None:
        curr = get_current_build_info()
        label = curr.commit[:7] or curr.version
        console.print(f"[green]{t('misc_cmd.update_latest', label=label)}[/green]")
        return

    applied, exit_code = update_manager.apply_staged_update_for_cli(restart=False, cwd=Path.cwd(), foreground=True)
    if applied:
        if exit_code == EXIT_CODE_UPDATE_APPLY_ONLY:
            console.print(f"[green]{t('misc_cmd.update_ready_in_place', sha=staged.short_sha)}[/green]")
            raise SystemExit(exit_code)
        console.print(f"[green]{t('misc_cmd.update_ready_background', sha=staged.short_sha)}[/green]")


@main.command()
@click.argument("prompt")
@click.option("-o", "--output", default="image.png", help="輸出檔名（自動附加 yyyyMMdd_hhmmss 時間戳記）")
@click.option("-i", "--input", "inputs", multiple=True, help="參考圖（可多個，圖生圖/編輯用）")
@click.option("--size", default="auto", type=click.Choice(["auto", "1024x1024", "1536x1024", "1024x1536"]))
@click.option("--quality", default="auto", type=click.Choice(["auto", "low", "medium", "high"]))
def image(prompt, output, inputs, size, quality):
    """用 gpt-image-2 生圖（走 ChatGPT 訂閱配額）"""
    from rich.console import Console

    from pocket_agent.system.i18n import t
    from pocket_agent.tools.image import generate_image

    console = Console()
    with console.status(f"[dim]{t('cli.generating_image')}[/dim]", spinner="dots"):
        out = asyncio.run(
            generate_image(
                prompt,
                output_path=output,
                input_images=list(inputs) or None,
                size=size,
                quality=quality,
            )
        )
    console.print(f"[green]✓ {t('cli.file_saved', path=out)}[/green]")


if __name__ == "__main__":
    main()
