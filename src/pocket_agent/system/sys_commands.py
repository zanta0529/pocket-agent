from abc import ABC, abstractmethod
from typing import Any, Dict


class CommandResult:
    """統一的系統指令執行結果，前端根據 status 進行不同渲染"""

    def __init__(self, status: str, message: str, payload: Dict[str, Any] = None):
        self.status = status
        self.message = message
        self.payload = payload or {}


class SysCommand(ABC):
    @property
    @abstractmethod
    def name(self) -> str:
        pass

    @abstractmethod
    def execute(self, args_str: str, agent: Any) -> CommandResult:
        pass


class UndoCommand(SysCommand):
    @property
    def name(self) -> str:
        return "undo"

    def execute(self, args_str: str, agent: Any) -> CommandResult:
        import json
        import shutil
        from pathlib import Path

        from pocket_agent.system.i18n import t
        from pocket_agent.system.paths import user_dir

        backup_dir = user_dir() / "backups"
        mapping_file = backup_dir / "latest_backup_map.json"

        if not mapping_file.exists():
            return CommandResult("error", t("system_cmd.undo_no_backup_warn"))

        try:
            mapping = json.loads(mapping_file.read_text(encoding="utf-8"))
            if not mapping:
                return CommandResult("error", t("system_cmd.undo_empty_warn"))

            if not args_str.strip():
                return CommandResult("interactive_undo", t("system_cmd.undo_choose"), {"mapping": mapping})

            # 有提供 args_str，視為指定還原的路徑
            target_path_str = args_str.strip()
            if target_path_str not in mapping:
                return CommandResult("error", t("system_cmd.undo_target_not_found", path=target_path_str))

            backup_path = Path(mapping[target_path_str])
            original_path = Path(target_path_str)

            if not backup_path.exists():
                return CommandResult("error", t("system_cmd.undo_backup_missing", path=backup_path))

            size = backup_path.stat().st_size
            bkup_name = backup_path.name

            shutil.copy2(backup_path, original_path)
            if hasattr(agent, "activity") and getattr(agent, "activity", None) is not None:
                agent.activity.record_file_change(original_path, "modified", existed_before=True)

            # 從紀錄中移除並回寫
            mapping.pop(target_path_str)
            mapping_file.write_text(json.dumps(mapping, ensure_ascii=False), encoding="utf-8")

            msg = t("system_cmd.undo_restored", backup=bkup_name, size=size, target=original_path.resolve())
            return CommandResult("success", msg)
        except Exception as e:
            return CommandResult("error", t("system_cmd.undo_restore_error", error=e))


class ConfigCommand(SysCommand):
    @property
    def name(self) -> str:
        return "config"

    def execute(self, args_str: str, agent: Any) -> CommandResult:
        from pocket_agent.system.config import config
        from pocket_agent.system.i18n import t

        parts = args_str.split()
        if not parts:
            # 交由前端 CLI 渲染互動式選單
            data = config.to_dict()
            return CommandResult("interactive_config", "", payload={"data": data})

        if len(parts) >= 3 and parts[0].lower() == "set":
            from pocket_agent.system.config import is_secret_config_key
            from pocket_agent.system.constants import VALID_EDIT_POLICIES

            key = parts[1]
            val_str = " ".join(parts[2:])

            # 簡單型別轉換 (布林值、數字、None 或字串)
            if val_str.lower() in ("true", "yes"):
                val: Any = True
            elif val_str.lower() in ("false", "no"):
                val = False
            elif val_str.lower() in ("none", "null"):
                val = None
            else:
                try:
                    if "." in val_str:
                        val = float(val_str)
                    else:
                        val = int(val_str)
                except ValueError:
                    val = val_str

            if key == "system.edit_policy":
                normalized = str(val or "").strip().lower()
                if normalized not in VALID_EDIT_POLICIES:
                    opts = "|".join(VALID_EDIT_POLICIES)
                    return CommandResult("error", t("system_cmd.config_invalid_edit_policy", options=opts))
                val = normalized
                config.set(key, val)
                if agent is not None:
                    setter = getattr(agent, "set_edit_policy", None)
                    if callable(setter):
                        setter(val)
                    else:
                        agent.edit_policy = val
                        agent.accept_edits = val == "auto"
                return CommandResult("success", t("system_cmd.config_set_done", key=key, value=val))

            if key == "system.trusted_mcp_servers":
                if val is None or val == "" or val is False:
                    val = []
                elif isinstance(val, str):
                    val = [item.strip() for item in val.split(",") if item.strip()]
                config.set(key, val)
                return CommandResult("success", t("system_cmd.config_set_done", key=key, value=val))

            config.set(key, val)
            display_val = "********" if is_secret_config_key(key) else val
            return CommandResult("success", t("system_cmd.config_set_done", key=key, value=display_val))

        return CommandResult("error", t("system_cmd.config_usage"))


class SysCommandRegistry:
    def __init__(self):
        self._commands: Dict[str, SysCommand] = {}

    def register(self, command: SysCommand):
        self._commands[command.name] = command

    def execute(self, raw_input: str, agent: Any) -> CommandResult | None:
        raw_input = raw_input.strip()
        if not raw_input.startswith("/"):
            return None

        parts = raw_input.split(maxsplit=1)
        cmd_name = parts[0][1:]  # 移除斜線
        args_str = parts[1] if len(parts) > 1 else ""

        if cmd_name in self._commands:
            return self._commands[cmd_name].execute(args_str, agent)

        return None


# 全域單例
sys_registry = SysCommandRegistry()
sys_registry.register(UndoCommand())
sys_registry.register(ConfigCommand())
