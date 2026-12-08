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
from typing import Any

from mcp_servers.memory import policy

_LOG = logging.getLogger("pocket-agent.memory_mcp")
_STORE_VERSION = 1
_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_FILE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_./\\-])([A-Za-z0-9_.-]+(?:[\\/][A-Za-z0-9_.-]+)*\.[A-Za-z0-9]{1,12})")


@dataclass(frozen=True)
class MemoryEntry:
    """單筆記憶資料項目。"""

    key: str
    value: str
    scope: str
    updated_at: str
    file_hashes: tuple[tuple[str, str], ...] = ()
    git_commit: str = ""


def _sha256_file(path: Path) -> str | None:
    """計算一般檔案之 SHA-256（含大小與符號連結安全保護）。"""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        if path.stat().st_size > policy.TRACKED_FILE_MAX_BYTES:
            return None
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65_536), b""):
                h.update(chunk)
        return h.hexdigest()[:16]
    except OSError:
        return None


def _resolve_git_dir(start_dir: Path) -> Path | None:
    """純 Python 向上定位 .git 目錄（相容 worktree 與 submodule）。"""
    try:
        resolved = start_dir.resolve()
    except OSError:
        return None
    for candidate in (resolved, *resolved.parents):
        marker = candidate / ".git"
        try:
            if marker.is_dir():
                return marker
            if marker.is_file():
                text = marker.read_text(encoding="utf-8", errors="replace").strip()
                if text.lower().startswith("gitdir:"):
                    raw_gitdir = text.split(":", 1)[1].strip()
                    gd = Path(raw_gitdir)
                    return gd if gd.is_absolute() else (candidate / gd).resolve()
        except OSError:
            return None
    return None


def get_workspace_git_head(workspace_dir: Path) -> str:
    """純 Python 讀取工作區目前 HEAD 提交雜湊（前 12 碼）；非 Git 目錄回傳空字串。"""
    git_dir = _resolve_git_dir(workspace_dir)
    if git_dir is None:
        return ""
    try:
        head_text = (git_dir / "HEAD").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not head_text:
        return ""
    if not head_text.startswith("ref:"):
        return head_text[:12]

    ref_name = head_text.split(":", 1)[1].strip()
    ref_file = git_dir / ref_name
    try:
        if ref_file.is_file():
            return ref_file.read_text(encoding="utf-8", errors="replace").strip()[:12]
    except OSError:
        pass
    packed = git_dir / "packed-refs"
    try:
        if packed.is_file():
            for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line or line.startswith(("#", "^")):
                    continue
                parts = line.split(" ", 1)
                if len(parts) == 2 and parts[1].strip() == ref_name:
                    return parts[0].strip()[:12]
    except OSError:
        pass
    return ""


def extract_mentioned_files(text: str, workspace_dir: Path) -> dict[str, str]:
    """從記憶文字擷取工作區內真實存在之檔案並計算內容雜湊。"""
    try:
        ws_root = workspace_dir.resolve()
    except OSError:
        return {}
    if not ws_root.is_dir():
        return {}

    hashes: dict[str, str] = {}
    for match in _FILE_TOKEN_RE.finditer(text or ""):
        token = match.group(1).strip(".,;:)'\"`")
        if not token or token.startswith(("/", "\\")) or ".." in Path(token).parts:
            continue
        candidate = (ws_root / token).resolve(strict=False)
        if not candidate.is_relative_to(ws_root):
            continue
        rel = candidate.relative_to(ws_root).as_posix()
        if rel in hashes:
            continue
        digest = _sha256_file(candidate)
        if digest is not None:
            hashes[rel] = digest
            if len(hashes) >= policy.MAX_TRACKED_FILES:
                break
    return hashes


def check_entry_staleness(entry: MemoryEntry, workspace_dir: Path) -> tuple[list[str], list[str]]:
    """比對記憶儲存時記錄的檔案雜湊，回傳 (已修改檔案清單, 已刪除檔案清單)。"""
    if entry.scope != "workspace" or not entry.file_hashes:
        return [], []
    try:
        ws_root = workspace_dir.resolve()
    except OSError:
        return [], []

    changed: list[str] = []
    missing: list[str] = []
    for rel_path, old_hash in entry.file_hashes:
        target = (ws_root / rel_path).resolve(strict=False)
        if not target.is_relative_to(ws_root):
            continue
        if not target.exists():
            missing.append(rel_path)
            continue
        curr_hash = _sha256_file(target)
        if curr_hash is not None and curr_hash != old_hash:
            changed.append(rel_path)
    return changed, missing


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

    def load_scope(self, scope: str) -> dict[str, dict[str, Any]]:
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

        entries: dict[str, dict[str, Any]] = {}
        for k, meta in raw_entries.items():
            if not isinstance(k, str) or not isinstance(meta, dict):
                continue
            val = meta.get("value")
            if not isinstance(val, str):
                continue
            updated_at = meta.get("updated_at")
            cleaned_hashes: dict[str, str] = {}
            raw_hashes = meta.get("file_hashes")
            if isinstance(raw_hashes, dict):
                for fp, fh in raw_hashes.items():
                    if isinstance(fp, str) and isinstance(fh, str) and fp and fh:
                        cleaned_hashes[fp] = fh
            git_commit = meta.get("git_commit")
            record: dict[str, Any] = {
                "value": val,
                "updated_at": updated_at if isinstance(updated_at, str) else "",
            }
            if cleaned_hashes:
                record["file_hashes"] = cleaned_hashes
            if isinstance(git_commit, str) and git_commit:
                record["git_commit"] = git_commit
            entries[k] = record
        return entries

    def save_scope(self, scope: str, entries: dict[str, dict[str, Any]]) -> None:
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
        record: dict[str, Any] = {
            "value": value,
            "updated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        if scope == "workspace":
            ws_dir = self.resolve_workspace_dir()
            file_hashes = extract_mentioned_files(f"{key} {value}", ws_dir)
            if file_hashes:
                record["file_hashes"] = file_hashes
            commit_sha = get_workspace_git_head(ws_dir)
            if commit_sha:
                record["git_commit"] = commit_sha
        entries[key] = record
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

    @staticmethod
    def _to_entry(key: str, meta: dict[str, Any], scope: str) -> MemoryEntry:
        raw_hashes = meta.get("file_hashes")
        hash_pairs = tuple((str(fp), str(fh)) for fp, fh in raw_hashes.items()) if isinstance(raw_hashes, dict) else ()
        return MemoryEntry(
            key=key,
            value=meta["value"],
            scope=scope,
            updated_at=meta["updated_at"],
            file_hashes=hash_pairs,
            git_commit=str(meta.get("git_commit") or ""),
        )

    def list_entries(self, scope: str) -> list[MemoryEntry]:
        """依範圍讀取記憶清單（all 僅合併當前工作區與全域，絕不跨工作區讀取）。"""
        if scope in ("workspace", "global"):
            raw = self.load_scope(scope)
            items = [self._to_entry(k, v, scope) for k, v in raw.items()]
            items.sort(key=lambda item: item.updated_at, reverse=True)
            return items

        global_raw = self.load_scope("global")
        ws_raw = self.load_scope("workspace")
        merged: dict[str, MemoryEntry] = {k: self._to_entry(k, v, "global") for k, v in global_raw.items()}
        for k, v in ws_raw.items():
            merged[k] = self._to_entry(k, v, "workspace")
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
