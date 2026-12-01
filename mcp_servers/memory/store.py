"""長期記憶 JSON 儲存轉接器（Adapter Pattern）：工作區隔離與原子寫入。"""

import hashlib
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from mcp_servers.memory import policy

_LOG = logging.getLogger("pocket-agent.memory_mcp")
_STORE_VERSION = 1
_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")


@dataclass(frozen=True)
class MemoryEntry:
    """單筆記憶資料項目。"""

    key: str
    value: str
    scope: str
    updated_at: str


def _reject_unsafe_path_str(raw: str, label: str) -> None:
    """拒絕 NUL 字元、UNC 網路路徑或混合斜線混淆路徑，防止 SMB 連線洩漏憑證。"""
    if "\x00" in raw or raw.startswith(("\\\\", "//", "/\\", "\\/")):
        raise PermissionError(f"拒絕存取不安全的 {label} 路徑。")


def compute_workspace_slug(workspace_path: Path) -> str:
    """將工作區絕對路徑轉為具雜湊防撞的單層安全識別名稱。"""
    resolved = workspace_path.expanduser().resolve(strict=False)
    tail = _SLUG_RE.sub("-", resolved.name or "workspace").strip("-")[:32] or "workspace"
    digest = hashlib.sha256(os.path.normcase(str(resolved)).encode("utf-8")).hexdigest()[:12]
    return f"{tail}-{digest}"


class JsonMemoryStore:
    """依範圍隔離（workspace / global）的版本化 JSON 原子儲存庫。"""

    @staticmethod
    def resolve_base_dir() -> Path:
        raw_base = (os.getenv("MEMORY_BASE_DIR") or "").strip()
        if raw_base:
            _reject_unsafe_path_str(raw_base, "MEMORY_BASE_DIR")
            base = Path(raw_base).expanduser()
        else:
            base = Path.home() / ".pocket-agent"
        if base.exists() and base.is_symlink():
            raise PermissionError("拒絕存取：記憶根目錄不可為符號連結。")
        return base

    @staticmethod
    def resolve_workspace_dir() -> Path:
        raw_ws = (os.getenv("MEMORY_WORKSPACE") or "").strip()
        if raw_ws:
            _reject_unsafe_path_str(raw_ws, "MEMORY_WORKSPACE")
            return Path(raw_ws).expanduser()
        return Path.cwd()

    def path_for_scope(self, scope: str) -> Path:
        base = self.resolve_base_dir()
        if scope == "global":
            target = base / "memory.json"
        elif scope == "workspace":
            ws_dir = self.resolve_workspace_dir()
            ws_root = base / "workspaces"
            ws_slug_dir = ws_root / compute_workspace_slug(ws_dir)
            for candidate in (ws_root, ws_slug_dir):
                if candidate.exists() and candidate.is_symlink():
                    raise PermissionError("拒絕存取：工作區記憶目錄不可為符號連結。")
            target = ws_slug_dir / "memory.json"
        else:
            raise ValueError(f"不支援的寫入範圍：{scope}")

        if target.exists() and target.is_symlink():
            raise PermissionError("拒絕存取：記憶檔案不可為符號連結。")
        return target

    def load_scope(self, scope: str) -> dict[str, dict[str, str]]:
        target = self.path_for_scope(scope)
        if not target.exists():
            return {}
        if target.stat().st_size > policy.MAX_FILE_BYTES:
            raise ValueError(f"記憶檔案超過 {policy.MAX_FILE_BYTES} bytes 上限。")

        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            _LOG.warning("記憶檔案損毀或無法解析 (%s)：%s", target, exc)
            return {}

        if not isinstance(payload, dict) or payload.get("version") != _STORE_VERSION:
            _LOG.warning("記憶檔案版本不相容或格式錯誤 (%s)，已忽略。", target)
            return {}
        raw_entries = payload.get("entries")
        if not isinstance(raw_entries, dict):
            return {}

        entries: dict[str, dict[str, str]] = {}
        for k, meta in raw_entries.items():
            if not isinstance(k, str) or not isinstance(meta, dict):
                continue
            val = meta.get("value")
            if not isinstance(val, str):
                continue
            updated_at = meta.get("updated_at")
            entries[k] = {
                "value": val,
                "updated_at": updated_at if isinstance(updated_at, str) else "",
            }
        return entries

    def save_scope(self, scope: str, entries: dict[str, dict[str, str]]) -> None:
        target = self.path_for_scope(scope)
        payload = {"version": _STORE_VERSION, "entries": entries}
        encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        if len(encoded) > policy.MAX_FILE_BYTES:
            raise ValueError(f"記憶檔案序列化後超過 {policy.MAX_FILE_BYTES} bytes 上限。")

        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=target.parent,
                prefix=".memory_",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = tmp_file.name
                tmp_file.write(encoded)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_path, target)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def put(self, scope: str, key: str, value: str) -> bool:
        """寫入或更新指定範圍的記憶；回傳 True 代表覆蓋既有項目，False 代表新增。"""
        entries = self.load_scope(scope)
        is_update = key in entries
        if not is_update and len(entries) >= policy.MAX_ENTRIES_PER_SCOPE:
            raise OverflowError(
                f"記憶範圍「{scope}」已達 {policy.MAX_ENTRIES_PER_SCOPE} 筆上限。",
            )
        entries[key] = {
            "value": value,
            "updated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        self.save_scope(scope, entries)
        return is_update

    def delete(self, scope: str, key: str) -> bool:
        """從指定範圍刪除記憶鍵；存在並刪除成功回傳 True。"""
        entries = self.load_scope(scope)
        if key not in entries:
            return False
        del entries[key]
        self.save_scope(scope, entries)
        return True

    def list_entries(self, scope: str) -> list[MemoryEntry]:
        """依範圍讀取記憶清單（all 僅合併當前工作區與全域，絕不跨工作區讀取）。"""
        if scope in ("workspace", "global"):
            raw = self.load_scope(scope)
            items = [
                MemoryEntry(key=k, value=v["value"], scope=scope, updated_at=v["updated_at"]) for k, v in raw.items()
            ]
            items.sort(key=lambda item: item.updated_at, reverse=True)
            return items

        global_raw = self.load_scope("global")
        ws_raw = self.load_scope("workspace")
        merged: dict[str, MemoryEntry] = {
            k: MemoryEntry(key=k, value=v["value"], scope="global", updated_at=v["updated_at"])
            for k, v in global_raw.items()
        }
        for k, v in ws_raw.items():
            merged[k] = MemoryEntry(key=k, value=v["value"], scope="workspace", updated_at=v["updated_at"])
        items = list(merged.values())
        items.sort(key=lambda item: (item.scope == "workspace", item.updated_at), reverse=True)
        return items

    def search(self, keywords: list[str], *, scope: str, top_k: int) -> list[MemoryEntry]:
        """依關鍵字命中數與範圍優先順序檢索記憶。"""
        scored: list[tuple[int, bool, str, MemoryEntry]] = []
        for entry in self.list_entries(scope):
            haystack = f"{entry.key} {entry.value}".lower()
            score = sum(1 for kw in keywords if kw in haystack)
            if score > 0:
                scored.append((score, entry.scope == "workspace", entry.updated_at, entry))
        scored.sort(key=lambda row: (row[0], row[1], row[2]), reverse=True)
        return [row[3] for row in scored[:top_k]]
