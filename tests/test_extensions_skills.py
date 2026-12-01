from unittest.mock import patch

import pytest

from pocket_agent.extensions.skills import (
    _validate_safe_skill_dir,
    call_skill_tool,
    search_skills,
    skills_index_prompt,
    sync_index,
)
from pocket_agent.system.i18n import set_locale
from pocket_agent.tools.fs import _resolve_skill_reference_path, _validate_safe_path, call_fs_tool


@pytest.fixture
def mock_user_dir(tmp_path):
    """攔截 user_dir() 呼叫，確保測試建立的 db 在 pytest 的暫存目錄下"""
    with patch("pocket_agent.extensions.skills.user_dir", return_value=tmp_path):
        yield tmp_path


@pytest.fixture
def mock_skills():
    """提供一組固定的測試技能清單，以便驗證 BM25 檢索邏輯"""
    with (
        patch("pocket_agent.extensions.skills.list_skills") as m_list,
        patch("pocket_agent.extensions.skills.load_skill") as m_load,
    ):
        from pathlib import Path
        from unittest.mock import MagicMock

        fake_paths = []
        for name in ["python-async", "git-commit", "db-schema"]:
            p = MagicMock(spec=Path)
            p.__str__.return_value = f"/fake/{name}/SKILL.md"
            p.exists.return_value = True

            stat_mock = MagicMock()
            stat_mock.st_mtime = 1000.0
            p.stat.return_value = stat_mock
            fake_paths.append(p)

        m_list.return_value = [
            {"name": "python-async", "description": "Python asyncio 異步教學", "path": fake_paths[0]},
            {"name": "git-commit", "description": "專案 Git 提交規範", "path": fake_paths[1]},
            {"name": "db-schema", "description": "資料庫建表與 SQLite 範例", "path": fake_paths[2]},
        ]

        def mock_load(name, dirs):
            contents = {
                "python-async": "async await asyncio gather event loop",
                "git-commit": "feat fix docs style refactor commit msg",
                "db-schema": "create table insert select foreign key sqlite",
            }
            return contents.get(name, "")

        m_load.side_effect = mock_load
        yield m_list.return_value


def test_sync_index_creates_db(mock_user_dir, mock_skills):
    """測試同步函式能正確建立 SQLite 資料庫檔案"""
    sync_index()
    db_path = mock_user_dir / "db" / "skills_index.db"
    assert db_path.exists()
    assert db_path.stat().st_size > 0


def test_search_skills_exact_match(mock_user_dir, mock_skills):
    """測試 BM25 是否能精準命中內文關鍵字"""
    results = search_skills("請教我如何使用 asyncio", top_k=1)
    assert len(results) == 1
    assert results[0]["name"] == "python-async"

    results = search_skills("幫我寫一份 commit", top_k=1)
    assert len(results) == 1
    assert results[0]["name"] == "git-commit"


@pytest.mark.parametrize(
    ("query", "top_k", "expected_names"),
    [
        ("   ", 2, ["python-async", "git-commit"]),
        ("!@#$%^&*", 3, ["python-async", "git-commit", "db-schema"]),
        ("kubernetes deployment", 1, ["python-async"]),
    ],
)
def test_search_skills_fallback_on_empty_or_unmatched(mock_user_dir, mock_skills, query, top_k, expected_names):
    """測試空查詢、純特殊符號或無命中關鍵字時，回退至原始清單前 top_k 個技能。"""
    results = search_skills(query, top_k=top_k)
    assert [r["name"] for r in results] == expected_names


def test_skills_index_prompt_with_query(mock_user_dir, mock_skills):
    """測試 Prompt 生成是否能正確包含檢索結果"""
    prompt = skills_index_prompt(None, query="教我用 sqlite 建表")

    assert "db-schema" in prompt
    assert "資料庫建表與 SQLite 範例" in prompt
    assert "python-async" not in prompt


def test_bundled_skills_allowed_in_safe_path(tmp_path):
    fake_bundle = tmp_path / "bundle"
    skills_dir = fake_bundle / "skills" / "abc"
    skills_dir.mkdir(parents=True)
    ref_file = skills_dir / "ref.md"
    ref_file.write_text("reference data", encoding="utf-8")

    with patch("pocket_agent.system.paths.bundle_dir", return_value=fake_bundle):
        assert _validate_safe_path(str(ref_file)) == ref_file.resolve()


def test_resolve_skill_reference_path_with_prefix(tmp_path):
    fake_user_dir = tmp_path / "user"
    user_skills = fake_user_dir / "skills" / "my_skill" / "reference"
    user_skills.mkdir(parents=True)
    target_ref = user_skills / "guide.md"
    target_ref.write_text("guide content", encoding="utf-8")

    with patch("pocket_agent.extensions.skills.USER_SKILLS_DIR", fake_user_dir / "skills"):
        assert _resolve_skill_reference_path("my_skill/reference/guide.md") == target_ref.resolve()
        assert _resolve_skill_reference_path("reference/guide.md") == target_ref.resolve()


def test_call_fs_tool_reads_and_inspects_skill_reference_without_path_leak(tmp_path):
    fake_user_dir = tmp_path / "user"
    user_skills = fake_user_dir / "skills" / "my_skill" / "reference"
    user_skills.mkdir(parents=True)
    (user_skills / "spec.md").write_text("specification details", encoding="utf-8")
    (fake_user_dir / "skills" / "my_skill" / "info.txt").write_text("hello", encoding="utf-8")

    with (
        patch("pocket_agent.extensions.skills.USER_SKILLS_DIR", fake_user_dir / "skills"),
        patch("pocket_agent.system.paths.user_dir", return_value=fake_user_dir),
    ):
        result = call_fs_tool("read_file", {"path": "reference/spec.md"}, on_confirm=None)
        assert "specification details" in result
        assert str(fake_user_dir) not in result

        info_out = call_fs_tool("get_file_info", {"path": "my_skill/info.txt"}, on_confirm=None)
        assert "路徑: my_skill/info.txt" in info_out
        assert str(fake_user_dir) not in info_out


def test_call_skill_tool_guidance_and_resource_listing(tmp_path):
    # 1. 無 path 欄位時亦須輸出安全提示
    with (
        patch("pocket_agent.extensions.skills.load_skill", return_value="This skill uses reference/doc.md"),
        patch("pocket_agent.extensions.skills.list_skills", return_value=[{"name": "demo"}]),
    ):
        prompt_no_path = call_skill_tool({"name": "demo"})
        assert "Skill 'demo' is active" in prompt_no_path
        assert "within this skill" in prompt_no_path
        assert "Do not guess host absolute paths" in prompt_no_path

    # 2. 有實際目錄時列出附屬資源並過濾隱藏與工作區目錄
    fake_user_dir = tmp_path / "user"
    skill_dir = fake_user_dir / "skills" / "generate-system-docs"
    (skill_dir / "references" / "templates").mkdir(parents=True)
    (skill_dir / "examples").mkdir()
    (skill_dir / ".hidden").mkdir()
    (skill_dir / "SKILL.md").write_text("Use references/templates/", encoding="utf-8")
    (skill_dir / "helper.txt").write_text("helper", encoding="utf-8")

    with (
        patch("pocket_agent.extensions.skills.load_skill", return_value="Use references/templates/"),
        patch(
            "pocket_agent.extensions.skills.list_skills",
            return_value=[{"name": "generate-system-docs", "path": skill_dir / "SKILL.md"}],
        ),
    ):
        prompt = call_skill_tool({"name": "generate-system-docs"}, workspace_dirs=[str(tmp_path / "proj")])
        assert "Skill 'generate-system-docs' is active" in prompt
        assert "- generate-system-docs/examples/" in prompt
        assert "- generate-system-docs/references/" in prompt
        assert "- generate-system-docs/helper.txt" in prompt
        assert (
            prompt.index("generate-system-docs/examples/")
            < prompt.index("generate-system-docs/references/")
            < prompt.index("generate-system-docs/helper.txt")
        )
        assert "SKILL.md" not in prompt
        assert ".hidden" not in prompt
        assert ".pocket-agent" not in prompt
        assert ".agents" not in prompt
        assert str(fake_user_dir) not in prompt


def test_call_skill_tool_resource_list_respects_limit_and_skips_escaping_symlink(tmp_path):
    skill_dir = tmp_path / "user" / "skills" / "big-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("body", encoding="utf-8")
    for idx in range(25):
        (skill_dir / f"dir_{idx:02d}").mkdir()

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    try:
        (skill_dir / "aaa_escape").symlink_to(outside_dir, target_is_directory=True)
        symlink_created = True
    except OSError:
        symlink_created = False

    with (
        patch("pocket_agent.extensions.skills.load_skill", return_value="body"),
        patch(
            "pocket_agent.extensions.skills.list_skills",
            return_value=[{"name": "big-skill", "path": skill_dir / "SKILL.md"}],
        ),
    ):
        prompt = call_skill_tool({"name": "big-skill"}, workspace_dirs=[str(tmp_path / "proj")])
        listed = [line.strip() for line in prompt.splitlines() if line.strip().startswith("- big-skill/")]
        assert len(listed) == 20
        assert "- big-skill/dir_00/" in listed
        assert "- big-skill/dir_19/" in listed
        assert "- big-skill/dir_20/" not in listed
        if symlink_created:
            assert "- big-skill/aaa_escape/" not in listed


@pytest.mark.parametrize(
    ("locale", "expected_prefix"),
    [
        ("zh_TW", "安全限制：禁止存取敏感目錄或檔案 (.pocket-agent)"),
        ("en_US", "Security restriction: access to sensitive directory or file (.pocket-agent) is forbidden"),
    ],
)
def test_validate_safe_path_workspace_pocket_agent_hints_and_i18n(tmp_path, locale: str, expected_prefix: str):
    set_locale(locale)
    project_dir = tmp_path / "infoman"
    project_dir.mkdir(parents=True)
    fake_global = tmp_path / "home" / ".pocket-agent"
    fake_global.mkdir(parents=True)
    wrong_path = project_dir / ".pocket-agent" / "skills" / "generate-system-docs" / "references"
    wrong_config = project_dir / ".pocket-agent" / "config.json"

    with (
        patch("pathlib.Path.cwd", return_value=project_dir),
        patch("pocket_agent.system.paths.user_dir", return_value=fake_global),
    ):
        with pytest.raises(ValueError) as exc_info:
            _validate_safe_path(str(wrong_path), workspace_dirs=[str(project_dir)])

        msg = str(exc_info.value)
        assert expected_prefix in msg
        assert "<skill_name>/<subpath>" in msg
        assert "read_file" in msg
        assert "list_dir" in msg
        assert ".pocket-agent/skills" not in msg
        assert str(fake_global) not in msg

        res = call_fs_tool(
            "list_dir",
            {"path": str(wrong_path)},
            on_confirm=None,
            workspace_dirs=[str(project_dir)],
        )
        assert "[ERROR]" in res
        assert "<skill_name>/<subpath>" in res

        with pytest.raises(ValueError) as exc_info_cfg:
            _validate_safe_path(str(wrong_config), workspace_dirs=[str(project_dir)])
        assert str(exc_info_cfg.value) == expected_prefix
        assert "<skill_name>/<subpath>" not in str(exc_info_cfg.value)


def test_skills_validate_safe_skill_dir_blocks_traversal(tmp_path):
    with pytest.raises(ValueError, match="無效或不安全的技能名稱"):
        _validate_safe_skill_dir(tmp_path, "../escape")
    with pytest.raises(ValueError, match="無效或不安全的技能名稱"):
        _validate_safe_skill_dir(tmp_path, "sub/escape")
