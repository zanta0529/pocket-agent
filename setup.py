import shutil
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py

BUNDLED_FILES: tuple[str, ...] = ("mcp_config.example.yaml", ".env.example", "sandbox/Dockerfile")


def copy_bundled_assets(repo_root: Path, target_dir: Path) -> list[str]:
    """複製隨附唯讀資源至建置輸出目錄，不污染原始碼樹。"""
    if target_dir.exists():
        shutil.rmtree(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    copied: list[str] = []

    subagents_src = repo_root / "subagents"
    if subagents_src.is_dir():
        subagents_dest = target_dir / "subagents"
        subagents_dest.mkdir(parents=True, exist_ok=True)
        for src_file in sorted(subagents_src.glob("*.md")):
            if src_file.is_file():
                dest_file = subagents_dest / src_file.name
                shutil.copy2(src_file, dest_file)
                copied.append(str(dest_file))

    mcp_src = repo_root / "mcp_servers"
    if mcp_src.is_dir():
        for src_file in sorted(mcp_src.rglob("*.py")):
            if not src_file.is_file():
                continue
            rel = src_file.relative_to(mcp_src)
            if any(part == "__pycache__" or part.startswith(".") for part in rel.parts):
                continue
            dest_file = target_dir / "mcp_servers" / rel
            dest_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dest_file)
            copied.append(str(dest_file))

    for name in BUNDLED_FILES:
        src_file = repo_root / name
        if src_file.is_file():
            dest_file = target_dir / name
            dest_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dest_file)
            copied.append(str(dest_file))

    return copied


class _BuildPyWithBundledAssets(build_py):
    """在非可編輯建置時，將隨附資源寫入 pocket_agent/_bundled/。"""

    def initialize_options(self) -> None:
        super().initialize_options()
        self._bundled_outputs: list[str] = []

    def run(self) -> None:
        super().run()
        if getattr(self, "editable_mode", False):
            self._bundled_outputs = []
            return
        repo_root = Path(__file__).resolve().parent
        target_dir = Path(self.build_lib) / "pocket_agent" / "_bundled"
        self._bundled_outputs = copy_bundled_assets(repo_root, target_dir)

    def get_outputs(self, include_bytecode: int = 1) -> list[str]:
        return [*super().get_outputs(include_bytecode=include_bytecode), *self._bundled_outputs]


if __name__ == "__main__":
    setup(cmdclass={"build_py": _BuildPyWithBundledAssets})
