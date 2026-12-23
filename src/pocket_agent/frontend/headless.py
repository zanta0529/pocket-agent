"""非互動無頭執行前端（Strategy Pattern：`pocket run`）。"""

import asyncio
import inspect
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

from pocket_agent.frontend.base import FrontendStrategy
from pocket_agent.system.constants import (
    HEADLESS_EXIT_APPROVAL_REQUIRED,
    HEADLESS_EXIT_ERROR,
    HEADLESS_EXIT_OK,
    HEADLESS_JSON_SCHEMA_MAX_RETRIES,
    HEADLESS_STDIN_MAX_CHARS,
)

_FENCE_RE = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)


def _json_type_matches(value: Any, expected: str) -> bool:
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "null":
        return value is None
    return True


def validate_json_schema(instance: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """純 Python 輕量級 JSON Schema 驗證器（支援常用結構與型別檢查，零外部依賴）。"""
    errors: list[str] = []
    if not isinstance(schema, dict):
        return errors

    if "anyOf" in schema and isinstance(schema["anyOf"], list):
        if not any(not validate_json_schema(instance, sub, path) for sub in schema["anyOf"]):
            errors.append(f"{path}: does not match anyOf schemas")
            return errors

    if "oneOf" in schema and isinstance(schema["oneOf"], list):
        matches = sum(1 for sub in schema["oneOf"] if not validate_json_schema(instance, sub, path))
        if matches != 1:
            errors.append(f"{path}: must match exactly one schema in oneOf (matched {matches})")
            return errors

    expected_type = schema.get("type")
    if isinstance(expected_type, str):
        if not _json_type_matches(instance, expected_type):
            errors.append(f"{path}: expected {expected_type}, got {type(instance).__name__}")
            return errors
    elif isinstance(expected_type, list):
        if not any(_json_type_matches(instance, str(t)) for t in expected_type):
            errors.append(f"{path}: expected one of {expected_type}, got {type(instance).__name__}")
            return errors

    if "enum" in schema and isinstance(schema["enum"], list):
        if instance not in schema["enum"]:
            errors.append(f"{path}: value not in enum {schema['enum']}")

    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: expected const {schema['const']!r}")

    if isinstance(instance, str):
        min_len = schema.get("minLength")
        max_len = schema.get("maxLength")
        pattern = schema.get("pattern")
        if isinstance(min_len, int) and len(instance) < min_len:
            errors.append(f"{path}: length {len(instance)} < minLength {min_len}")
        if isinstance(max_len, int) and len(instance) > max_len:
            errors.append(f"{path}: length {len(instance)} > maxLength {max_len}")
        if isinstance(pattern, str) and re.search(pattern, instance) is None:
            errors.append(f"{path}: does not match pattern {pattern!r}")

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        if isinstance(minimum, (int, float)) and instance < minimum:
            errors.append(f"{path}: {instance} < minimum {minimum}")
        if isinstance(maximum, (int, float)) and instance > maximum:
            errors.append(f"{path}: {instance} > maximum {maximum}")

    if isinstance(instance, list):
        min_items = schema.get("minItems")
        max_items = schema.get("maxItems")
        if isinstance(min_items, int) and len(instance) < min_items:
            errors.append(f"{path}: array length {len(instance)} < minItems {min_items}")
        if isinstance(max_items, int) and len(instance) > max_items:
            errors.append(f"{path}: array length {len(instance)} > maxItems {max_items}")
        items_schema = schema.get("items")
        if isinstance(items_schema, dict):
            for idx, item in enumerate(instance):
                errors.extend(validate_json_schema(item, items_schema, f"{path}[{idx}]"))

    if isinstance(instance, dict):
        required = schema.get("required")
        if isinstance(required, list):
            for req_key in required:
                if req_key not in instance:
                    errors.append(f"{path}: missing required property '{req_key}'")

        props = schema.get("properties")
        prop_map = props if isinstance(props, dict) else {}
        for k, v in instance.items():
            if k in prop_map and isinstance(prop_map[k], dict):
                errors.extend(validate_json_schema(v, prop_map[k], f"{path}.{k}"))
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}: unexpected property '{k}'")
            elif isinstance(schema.get("additionalProperties"), dict):
                errors.extend(validate_json_schema(v, schema["additionalProperties"], f"{path}.{k}"))

    return errors


def extract_json_payload(text: str) -> Any:
    """從模型回覆中萃取並解析單一 JSON 物件或陣列。"""
    stripped = (text or "").strip()
    if not stripped:
        raise ValueError("Empty response; expected JSON output.")

    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass

    fence_match = _FENCE_RE.search(stripped)
    if fence_match:
        try:
            return json.loads(fence_match.group(1).strip())
        except json.JSONDecodeError:
            pass

    decoder = json.JSONDecoder()
    for idx, ch in enumerate(stripped):
        if ch in ("{", "["):
            try:
                parsed, _end = decoder.raw_decode(stripped, idx)
                return parsed
            except json.JSONDecodeError:
                continue
    raise ValueError("Response does not contain valid JSON.")


def compose_headless_prompt(
    prompt: str,
    stdin_text: str | None = None,
    *,
    max_stdin_chars: int = HEADLESS_STDIN_MAX_CHARS,
) -> tuple[str, bool]:
    """組合命令列提示詞與管線標準輸入內容（含字元上限與截斷提示）。"""
    clean_prompt = (prompt or "").strip()
    clean_stdin = (stdin_text or "").strip()
    if not clean_stdin:
        return clean_prompt, False

    truncated = False
    if len(clean_stdin) > max_stdin_chars:
        clean_stdin = clean_stdin[:max_stdin_chars] + "\n... [stdin truncated]"
        truncated = True

    if clean_prompt:
        combined = f"{clean_prompt}\n\n<stdin>\n{clean_stdin}\n</stdin>"
    else:
        combined = clean_stdin
    return combined, truncated


def load_json_schema_arg(raw_arg: str) -> dict[str, Any]:
    """從檔案路徑或內聯 JSON 字串載入 JSON Schema 物件。"""
    candidate = Path(raw_arg)
    if candidate.is_file():
        content = candidate.read_text(encoding="utf-8")
    else:
        content = raw_arg
    parsed = json.loads(content)
    if not isinstance(parsed, dict):
        raise ValueError("JSON Schema must be a JSON object.")
    return parsed


@dataclass(frozen=True)
class HeadlessOptions:
    """非互動無頭執行參數。"""

    prompt: str
    stdin_text: str | None = None
    system_prompt: str = "You are a helpful assistant."
    json_output: bool = False
    json_schema: dict[str, Any] | None = None
    accept_edits: bool = False
    tool_profile: str | None = None
    model: str | None = None
    max_schema_retries: int = HEADLESS_JSON_SCHEMA_MAX_RETRIES


@dataclass
class HeadlessRunResult:
    """無頭執行結果封裝，供輸出序列化與結束碼對應。"""

    exit_code: int
    reply: str
    parsed_json: Any = None
    approval_prompts: list[str] = field(default_factory=list)
    error: str = ""
    total_tokens: int = 0
    schema_attempts: int = 1
    stdin_truncated: bool = False

    def to_json_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": self.exit_code == HEADLESS_EXIT_OK,
            "exit_code": self.exit_code,
            "reply": self.reply,
            "total_tokens": self.total_tokens,
            "schema_attempts": self.schema_attempts,
            "stdin_truncated": self.stdin_truncated,
        }
        if self.parsed_json is not None:
            payload["data"] = self.parsed_json
        if self.approval_prompts:
            payload["approval_prompts"] = list(self.approval_prompts)
        if self.error:
            payload["error"] = self.error
        return payload


async def execute_headless_agent(agent: Any, options: HeadlessOptions) -> HeadlessRunResult:
    """在已建構的 Agent 實例上執行單次非互動任務，處理確認閘門與 Schema 重試。"""
    if hasattr(agent, "set_accept_edits"):
        agent.set_accept_edits(bool(options.accept_edits))
    else:
        agent.accept_edits = bool(options.accept_edits)

    if options.tool_profile:
        from pocket_agent.core.tool_profiles import normalize_tool_profile

        agent.tool_profile = normalize_tool_profile(options.tool_profile)

    approval_prompts: list[str] = []

    def _headless_deny(description: str) -> bool:
        approval_prompts.append(str(description))
        return False

    agent.on_confirm = _headless_deny

    full_prompt, stdin_truncated = compose_headless_prompt(options.prompt, options.stdin_text)
    if not full_prompt:
        return HeadlessRunResult(
            exit_code=HEADLESS_EXIT_ERROR,
            reply="",
            error="Empty prompt and empty stdin.",
            stdin_truncated=stdin_truncated,
        )

    if options.json_schema is not None:
        schema_str = json.dumps(options.json_schema, ensure_ascii=False)
        full_prompt = (
            f"{full_prompt}\n\n"
            "[Output Contract]\n"
            "Return ONLY valid JSON matching this JSON Schema (no markdown fences or extra commentary):\n"
            f"{schema_str}"
        )

    attempts = 0
    current_prompt = full_prompt
    reply = ""
    total_tokens = 0
    last_schema_errors: list[str] = []

    max_attempts = 1 + max(0, options.max_schema_retries) if options.json_schema is not None else 1
    while attempts < max_attempts:
        attempts += 1
        try:
            _thinking, reply, usage = await agent.chat(current_prompt)
            agent_tokens = getattr(agent, "total_tokens", None)
            if isinstance(agent_tokens, int) and not isinstance(agent_tokens, bool):
                total_tokens = agent_tokens
            elif isinstance(usage, int) and not isinstance(usage, bool):
                total_tokens = usage
        except Exception as exc:
            return HeadlessRunResult(
                exit_code=HEADLESS_EXIT_ERROR,
                reply=reply,
                approval_prompts=approval_prompts,
                error=str(exc),
                total_tokens=total_tokens,
                schema_attempts=attempts,
                stdin_truncated=stdin_truncated,
            )

        if approval_prompts:
            return HeadlessRunResult(
                exit_code=HEADLESS_EXIT_APPROVAL_REQUIRED,
                reply=reply,
                approval_prompts=approval_prompts,
                error="Interactive approval required in headless mode.",
                total_tokens=total_tokens,
                schema_attempts=attempts,
                stdin_truncated=stdin_truncated,
            )

        if options.json_schema is None:
            return HeadlessRunResult(
                exit_code=HEADLESS_EXIT_OK,
                reply=reply,
                total_tokens=total_tokens,
                schema_attempts=attempts,
                stdin_truncated=stdin_truncated,
            )

        try:
            parsed = extract_json_payload(reply)
            schema_errors = validate_json_schema(parsed, options.json_schema)
        except Exception as exc:
            parsed = None
            schema_errors = [str(exc)]

        if not schema_errors:
            return HeadlessRunResult(
                exit_code=HEADLESS_EXIT_OK,
                reply=reply,
                parsed_json=parsed,
                total_tokens=total_tokens,
                schema_attempts=attempts,
                stdin_truncated=stdin_truncated,
            )

        last_schema_errors = schema_errors
        if attempts < max_attempts:
            err_summary = "; ".join(schema_errors[:5])
            current_prompt = (
                "Your previous output failed JSON Schema validation:\n"
                f"{err_summary}\n\n"
                "Please output ONLY valid JSON strictly matching the requested schema."
            )

    return HeadlessRunResult(
        exit_code=HEADLESS_EXIT_ERROR,
        reply=reply,
        approval_prompts=approval_prompts,
        error="JSON Schema validation failed: " + "; ".join(last_schema_errors[:5]),
        total_tokens=total_tokens,
        schema_attempts=attempts,
        stdin_truncated=stdin_truncated,
    )


class HeadlessFrontend(FrontendStrategy):
    """非互動無頭執行策略（供 `pocket run` 與自動化管線呼叫）。"""

    def run(
        self,
        system_prompt: str = "You are a helpful assistant.",
        resume: bool = False,
        session_id: str | None = None,
    ) -> int:
        stdin_text = sys.stdin.read() if not sys.stdin.isatty() else None
        opts = HeadlessOptions(prompt="", stdin_text=stdin_text, system_prompt=system_prompt)
        return self.run_once(opts)

    def run_once(
        self,
        options: HeadlessOptions,
        *,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
    ) -> int:
        out_stream = stdout or sys.stdout
        err_stream = stderr or sys.stderr
        return asyncio.run(self._run_async(options, out_stream, err_stream))

    async def _run_async(self, options: HeadlessOptions, stdout: TextIO, stderr: TextIO) -> int:
        from pocket_agent.core.agent import Agent
        from pocket_agent.core.instructions import load_system_instructions
        from pocket_agent.core.tool_profiles import resolve_tool_profile
        from pocket_agent.extensions.mcp import MCPManager
        from pocket_agent.system.auth import get_model, get_provider_client, load_config

        try:
            system_prompt, _sources = await load_system_instructions(options.system_prompt)
            client = get_provider_client()
            cfg = load_config() or {}
            active_provider = cfg.get("active_provider", "openai")
            model_name = options.model or get_model()
        except Exception as exc:
            err_payload = HeadlessRunResult(exit_code=HEADLESS_EXIT_ERROR, reply="", error=str(exc))
            if options.json_output:
                stdout.write(json.dumps(err_payload.to_json_dict(), ensure_ascii=False, indent=2) + "\n")
            else:
                stderr.write(f"[ERROR] {exc}\n")
            return HEADLESS_EXIT_ERROR

        raw_profile = options.tool_profile or (cfg.get("system") or {}).get("tool_profile")
        should_start_mcp = resolve_tool_profile(raw_profile).allow_connected_mcp

        mcp = MCPManager()
        agent: Any = None
        if should_start_mcp:
            try:
                await mcp.start()
            except Exception as exc:
                stderr.write(f"[WARN] MCP startup error: {exc}\n")

        try:
            agent = Agent(
                client=client,
                mcp=mcp,
                provider=active_provider,
                model=model_name,
                system_prompt=system_prompt,
            )
            result = await execute_headless_agent(agent, options)
        finally:
            if agent is not None and hasattr(agent, "shutdown"):
                try:
                    await asyncio.wait_for(agent.shutdown(timeout=3.0), timeout=3.5)
                except Exception:
                    pass
            try:
                await asyncio.wait_for(mcp.stop(timeout=3.0), timeout=3.5)
            except Exception:
                pass
            active_client = getattr(agent, "client", None) or client
            if active_client is not None and hasattr(active_client, "close"):
                try:
                    close_res = active_client.close()
                    if inspect.isawaitable(close_res):
                        await asyncio.wait_for(close_res, timeout=2.0)
                except Exception:
                    pass

        if result.stdin_truncated:
            stderr.write("[WARN] stdin exceeded max length and was truncated.\n")

        if options.json_output:
            stdout.write(json.dumps(result.to_json_dict(), ensure_ascii=False, indent=2) + "\n")
        elif result.exit_code == HEADLESS_EXIT_OK:
            if options.json_schema is not None and result.parsed_json is not None:
                stdout.write(json.dumps(result.parsed_json, ensure_ascii=False, indent=2) + "\n")
            else:
                stdout.write((result.reply or "") + "\n")
        else:
            if result.reply:
                stdout.write(result.reply + "\n")
            if result.error:
                stderr.write(f"[ERROR] {result.error}\n")
        return result.exit_code
