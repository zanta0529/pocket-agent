from pathlib import Path

from pocket_agent.system.i18n import set_locale
from pocket_agent.tools.fs import call_fs_tool


def test_list_dir_tree_structure(tmp_path: Path):
    """測試 list_dir 工具是否能正確回傳受限深度的樹狀結構"""

    (tmp_path / "root_file.txt").write_text("root", encoding="utf-8")

    subdir_1 = tmp_path / "subdir_1"
    subdir_1.mkdir()
    (subdir_1 / "file_1.txt").write_text("file1", encoding="utf-8")

    subdir_2 = tmp_path / "subdir_2"
    subdir_2.mkdir()
    subsubdir = subdir_2 / "subsubdir"
    subsubdir.mkdir()
    (subsubdir / "deep_file.txt").write_text("deep", encoding="utf-8")

    args = {"path": str(tmp_path), "depth": 2}

    result = call_fs_tool(name="list_dir", args=args, on_confirm=None, workspace_dirs=[str(tmp_path)])

    assert "[DIR]" in result
    assert "├── " in result or "└── " in result

    assert "root_file.txt" in result
    assert "[DIR] subdir_1/" in result
    assert "file_1.txt" in result
    assert "[DIR] subdir_2/" in result
    assert "[DIR] subsubdir/" in result

    # 深度限制保護
    assert "deep_file.txt" not in result
    assert "... (已達深度限制 2)" in result


def test_get_file_info(tmp_path: Path):
    """測試 get_file_info 工具是否能正確讀取檔案資訊"""

    test_file = tmp_path / "info_test.txt"
    test_file.write_text("Line 1\nLine 2\nLine 3", encoding="utf-8")

    args = {"path": str(test_file)}

    result = call_fs_tool(name="get_file_info", args=args, on_confirm=None, workspace_dirs=[str(tmp_path)])

    assert "類型: 一般檔案" in result
    assert "大小:" in result
    assert "總行數: 3" in result
    assert "最後修改時間:" in result


def test_append_to_file(tmp_path: Path):
    """測試 append_to_file 是否能成功將字串附加至檔尾"""

    test_file = tmp_path / "append_test.txt"
    test_file.write_text("Initial Line\n", encoding="utf-8")

    args = {"path": str(test_file), "content": "Appended Line\n"}

    # 注意：驗證傳遞給 on_confirm 的訊息是否包含正確的風險提示
    result = call_fs_tool(
        name="append_to_file", args=args, on_confirm=lambda msg: "附加內容至檔案" in msg, workspace_dirs=[str(tmp_path)]
    )

    assert "[SUCCESS]" in result

    final_content = test_file.read_text(encoding="utf-8")
    assert "Initial Line" in final_content
    assert "Appended Line" in final_content
    assert final_content == "Initial Line\nAppended Line\n"


def test_read_file_truncation_and_range(tmp_path: Path):
    """測試 read_file 的 500 行截斷防護以及指定範圍讀取"""

    test_file = tmp_path / "read_test.txt"

    # 建立一個 600 行的檔案
    lines = [f"This is line {i}" for i in range(1, 601)]
    test_file.write_text("\n".join(lines), encoding="utf-8")

    # 測試情境一：無指定範圍，應觸發 500 行截斷
    args_full = {"path": str(test_file)}
    result_full = call_fs_tool(name="read_file", args=args_full, on_confirm=None, workspace_dirs=[str(tmp_path)])

    assert "This is line 500" in result_full
    assert "This is line 501" not in result_full
    assert "內容過長，共 600 行，已自動截斷前 500 行" in result_full

    # 測試情境二：指定範圍讀取 (例如讀取 550 到 555 行)
    args_range = {"path": str(test_file), "start_line": 550, "end_line": 555}
    result_range = call_fs_tool(name="read_file", args=args_range, on_confirm=None, workspace_dirs=[str(tmp_path)])

    assert "This is line 550" in result_range
    assert "This is line 555" in result_range
    assert "This is line 549" not in result_range
    assert "This is line 556" not in result_range
    assert "內容過長" not in result_range


def test_replace_file_content_with_scope(tmp_path: Path):
    """測試 replace_file_content 的 start_line/end_line 區間鎖定功能"""

    test_file = tmp_path / "replace_test.txt"

    # 建立一個包含重複特徵的檔案
    original_content = """def func_a():
    print("Hello")

def func_b():
    print("Hello")
"""
    test_file.write_text(original_content, encoding="utf-8")

    # 如果不指定範圍，因為 "print("Hello")" 有兩個，應該會報錯
    args_fail = {"path": str(test_file), "target": '    print("Hello")', "replacement": '    print("World")'}
    result_fail = call_fs_tool(
        name="replace_file_content",
        args=args_fail,
        on_confirm=lambda msg: "局部修改檔案" in msg,
        workspace_dirs=[str(tmp_path)],
    )
    assert "[ERROR]" in result_fail
    assert "請設定 allow_multiple=true、提供更多上下文，或指定 start_line/end_line 確保唯一性" in result_fail

    # 指定範圍，僅替換 func_b (約第 4-6 行) 中的內容
    args_success = {
        "path": str(test_file),
        "target": '    print("Hello")',
        "replacement": '    print("World")',
        "start_line": 4,
        "end_line": 6,
    }
    result_success = call_fs_tool(
        name="replace_file_content",
        args=args_success,
        on_confirm=lambda msg: "局部修改檔案" in msg,
        workspace_dirs=[str(tmp_path)],
    )

    assert "[SUCCESS]" in result_success

    final_content = test_file.read_text(encoding="utf-8")
    assert 'def func_a():\n    print("Hello")' in final_content  # func_a 保持不變
    assert 'def func_b():\n    print("World")' in final_content  # func_b 已被修改


def test_fs_write_tools_reject_string_and_non_true_confirmations(tmp_path: Path, monkeypatch):
    """測試檔案寫入工具僅接受 True 核准，文字指示與非 True 值均拒絕且不寫入。"""
    backup_calls = []
    monkeypatch.setattr("pocket_agent.tools.fs._backup_file", lambda p: backup_calls.append(p))

    existing = tmp_path / "existing.txt"
    existing.write_text("original\n", encoding="utf-8")
    new_target = tmp_path / "nested_dir" / "new_file.txt"

    custom_instruction = "不要修改，先給我差異"

    # 1. write_to_file 新檔：文字拒絕時新檔與父目錄均不建立
    res_new = call_fs_tool(
        name="write_to_file",
        args={"path": str(new_target), "content": "new content\n"},
        on_confirm=lambda _msg: custom_instruction,
        workspace_dirs=[str(tmp_path)],
    )
    assert res_new.startswith("[使用者拒絕執行此檔案寫入操作")
    assert custom_instruction in res_new
    assert not new_target.exists()
    assert not new_target.parent.exists()
    assert len(backup_calls) == 0

    # 2. write_to_file 覆寫既有檔案：文字拒絕時原檔不變、不備份
    res_overwrite = call_fs_tool(
        name="write_to_file",
        args={"path": str(existing), "content": "overwritten\n", "overwrite": True},
        on_confirm=lambda _msg: custom_instruction,
        workspace_dirs=[str(tmp_path)],
    )
    assert res_overwrite.startswith("[使用者拒絕執行此檔案寫入操作")
    assert custom_instruction in res_overwrite
    assert existing.read_text(encoding="utf-8") == "original\n"
    assert len(backup_calls) == 0

    # 3. append_to_file：文字拒絕時原檔不變、不備份
    res_append = call_fs_tool(
        name="append_to_file",
        args={"path": str(existing), "content": "extra\n"},
        on_confirm=lambda _msg: custom_instruction,
        workspace_dirs=[str(tmp_path)],
    )
    assert res_append.startswith("[使用者拒絕執行此檔案寫入操作")
    assert custom_instruction in res_append
    assert existing.read_text(encoding="utf-8") == "original\n"
    assert len(backup_calls) == 0

    # 4. replace_file_content：文字拒絕時原檔不變、不備份
    res_replace = call_fs_tool(
        name="replace_file_content",
        args={"path": str(existing), "target": "original", "replacement": "changed"},
        on_confirm=lambda _msg: custom_instruction,
        workspace_dirs=[str(tmp_path)],
    )
    assert res_replace.startswith("[使用者拒絕執行此檔案替換操作")
    assert custom_instruction in res_replace
    assert existing.read_text(encoding="utf-8") == "original\n"
    assert len(backup_calls) == 0

    # 5. 其他非 True 值（False、None、空字串、tuple）一律拒絕
    for non_true in (False, None, "", (False, "請改用其他方式"), (True, "not a bool")):
        res_other = call_fs_tool(
            name="replace_file_content",
            args={"path": str(existing), "target": "original", "replacement": "changed"},
            on_confirm=lambda _msg, val=non_true: val,
            workspace_dirs=[str(tmp_path)],
        )
        assert res_other.startswith("[使用者拒絕")
        assert existing.read_text(encoding="utf-8") == "original\n"
    assert len(backup_calls) == 0


def test_fs_read_only_not_found_returns_non_error_marker_i18n(tmp_path: Path):
    """測試唯讀工具探測不存在路徑時回傳 [NOT_FOUND] 與雙語系訊息，真正錯誤仍維持 [ERROR]。"""
    missing_dir = tmp_path / ".generate-system-docs"
    missing_file = tmp_path / "missing.txt"
    ws = [str(tmp_path)]

    # 1. zh_TW 語系
    set_locale("zh_TW")
    res_dir = call_fs_tool("list_dir", {"path": str(missing_dir)}, on_confirm=None, workspace_dirs=ws)
    assert res_dir.startswith("[NOT_FOUND] ")
    assert "目錄不存在：" in res_dir
    assert "[ERROR]" not in res_dir

    res_file = call_fs_tool("read_file", {"path": str(missing_file)}, on_confirm=None, workspace_dirs=ws)
    assert res_file.startswith("[NOT_FOUND] ")
    assert "檔案不存在：" in res_file
    assert "[ERROR]" not in res_file

    res_info = call_fs_tool("get_file_info", {"path": str(missing_file)}, on_confirm=None, workspace_dirs=ws)
    assert res_info.startswith("[NOT_FOUND] ")
    assert "檔案或目錄不存在：" in res_info
    assert "[ERROR]" not in res_info

    # 2. en_US 語系
    set_locale("en_US")
    res_dir_en = call_fs_tool("list_dir", {"path": str(missing_dir)}, on_confirm=None, workspace_dirs=ws)
    assert res_dir_en.startswith("[NOT_FOUND] ")
    assert "Directory not found:" in res_dir_en

    res_file_en = call_fs_tool("read_file", {"path": str(missing_file)}, on_confirm=None, workspace_dirs=ws)
    assert res_file_en.startswith("[NOT_FOUND] ")
    assert "File not found:" in res_file_en

    res_info_en = call_fs_tool("get_file_info", {"path": str(missing_file)}, on_confirm=None, workspace_dirs=ws)
    assert res_info_en.startswith("[NOT_FOUND] ")
    assert "File or directory not found:" in res_info_en

    # 3. 真正型別錯誤仍維持 [ERROR]
    regular = tmp_path / "regular.txt"
    regular.write_text("hi", encoding="utf-8")
    err_list_file = call_fs_tool("list_dir", {"path": str(regular)}, on_confirm=None, workspace_dirs=ws)
    assert err_list_file.startswith("[ERROR]")
    err_read_dir = call_fs_tool("read_file", {"path": str(tmp_path)}, on_confirm=None, workspace_dirs=ws)
    assert err_read_dir.startswith("[ERROR]")


def test_write_to_file_manual_confirm_allows_overwrite_without_flag(tmp_path: Path, monkeypatch):
    """手動確認模式（require_overwrite_flag=False）寫入既有檔案時，不需 overwrite=true 即提示確認並覆寫。"""
    monkeypatch.chdir(tmp_path)
    backup_calls: list[Path] = []
    monkeypatch.setattr("pocket_agent.tools.fs._backup_file", lambda p: backup_calls.append(p))

    target = tmp_path / "docs" / "report.md"
    target.parent.mkdir(parents=True)
    target.write_text("old report\n", encoding="utf-8")

    # 1. 省略 overwrite：拒絕時不備份、原檔不變
    seen_prompts: list[str] = []
    refused = call_fs_tool(
        "write_to_file",
        {"path": "docs/report.md", "content": "new report\n"},
        on_confirm=lambda msg: (seen_prompts.append(msg), False)[1],
        workspace_dirs=[str(tmp_path)],
    )
    assert seen_prompts == ["覆寫既有檔案：docs/report.md"]
    assert refused.startswith("[使用者拒絕")
    assert target.read_text(encoding="utf-8") == "old report\n"
    assert len(backup_calls) == 0

    # 2. 顯式 overwrite=False 仍可直接進入人工確認並在核准後覆寫
    seen_prompts.clear()
    ok_res = call_fs_tool(
        "write_to_file",
        {"path": "docs/report.md", "content": "new report\n", "overwrite": False},
        on_confirm=lambda msg: (seen_prompts.append(msg), True)[1],
        workspace_dirs=[str(tmp_path)],
    )
    assert seen_prompts == ["覆寫既有檔案：docs/report.md"]
    assert ok_res.startswith("[SUCCESS] 成功覆寫檔案 ")
    assert target.read_text(encoding="utf-8") == "new report\n"
    assert len(backup_calls) == 1


def test_write_to_file_require_overwrite_flag_in_accept_edits_i18n(tmp_path: Path, monkeypatch):
    """自動編輯模式（require_overwrite_flag=True）覆寫既有檔案須帶 overwrite=true，新檔直接建立。"""
    monkeypatch.chdir(tmp_path)
    existing = tmp_path / "app.py"
    existing.write_text("v1\n", encoding="utf-8")
    ws = [str(tmp_path)]
    confirm_calls: list[str] = []

    def auto_confirm(msg: str) -> bool:
        confirm_calls.append(msg)
        return True

    # 1. zh_TW：未帶 overwrite=True 時回傳 [OVERWRITE_REQUIRED]，不觸發確認且不覆寫
    set_locale("zh_TW")
    res_zh = call_fs_tool(
        "write_to_file",
        {"path": "app.py", "content": "v2\n"},
        on_confirm=auto_confirm,
        workspace_dirs=ws,
        require_overwrite_flag=True,
    )
    assert res_zh.startswith("[OVERWRITE_REQUIRED] ")
    assert "overwrite=true" in res_zh
    assert "replace_file_content" in res_zh
    assert existing.read_text(encoding="utf-8") == "v1\n"
    assert confirm_calls == []

    # 2. en_US：英文提示語系一致
    set_locale("en_US")
    res_en = call_fs_tool(
        "write_to_file",
        {"path": "app.py", "content": "v2\n"},
        on_confirm=auto_confirm,
        workspace_dirs=ws,
        require_overwrite_flag=True,
    )
    assert res_en.startswith("[OVERWRITE_REQUIRED] ")
    assert "Accept-edits mode" in res_en
    assert "overwrite=true" in res_en
    assert existing.read_text(encoding="utf-8") == "v1\n"
    assert confirm_calls == []

    # 3. 補帶 overwrite=True 後成功覆寫
    res_ok = call_fs_tool(
        "write_to_file",
        {"path": "app.py", "content": "v2\n", "overwrite": True},
        on_confirm=auto_confirm,
        workspace_dirs=ws,
        require_overwrite_flag=True,
    )
    assert res_ok.startswith("[SUCCESS] 成功覆寫檔案 ")
    assert existing.read_text(encoding="utf-8") == "v2\n"

    # 4. 不存在的新檔不需 overwrite 即可建立
    new_file = tmp_path / "fresh.py"
    res_new = call_fs_tool(
        "write_to_file",
        {"path": "fresh.py", "content": "fresh\n"},
        on_confirm=auto_confirm,
        workspace_dirs=ws,
        require_overwrite_flag=True,
    )
    assert res_new.startswith("[SUCCESS] 成功建立檔案 ")
    assert new_file.read_text(encoding="utf-8") == "fresh\n"


def test_write_to_file_rejects_existing_directory_i18n(tmp_path: Path):
    """目標路徑為既有目錄時應回傳 [ERROR]，不觸發人工確認。"""
    sub_dir = tmp_path / "folder"
    sub_dir.mkdir()
    ws = [str(tmp_path)]
    confirm_calls: list[str] = []

    for locale, expected in (("zh_TW", "是一個目錄"), ("en_US", "is a directory")):
        set_locale(locale)
        for req_flag in (False, True):
            res = call_fs_tool(
                "write_to_file",
                {"path": str(sub_dir), "content": "bad"},
                on_confirm=lambda msg: (confirm_calls.append(msg), True)[1],
                workspace_dirs=ws,
                require_overwrite_flag=req_flag,
            )
            assert res.startswith("[ERROR] ")
            assert expected in res
    assert confirm_calls == []


def test_replace_file_content_trailing_whitespace_fallback(tmp_path: Path, monkeypatch):
    """行尾多餘空白與 CRLF 差異不應阻止 replace_file_content 唯一匹配與替換。"""
    monkeypatch.chdir(tmp_path)

    def _auto_confirm(_msg: str) -> bool:
        return True

    sample = tmp_path / "ws.py"
    sample.write_text("def foo():   \n    return 1\t \nend = True\n", encoding="utf-8")
    ws = [str(tmp_path)]

    res = call_fs_tool(
        "replace_file_content",
        {
            "path": "ws.py",
            "start_line": 1,
            "end_line": 2,
            "target": "def foo():\r\n    return 1",
            "replacement": "def foo():\n    return 2",
        },
        on_confirm=_auto_confirm,
        workspace_dirs=ws,
    )
    assert res.startswith("[SUCCESS]")
    assert sample.read_text(encoding="utf-8") == "def foo():\n    return 2\nend = True\n"


def test_replace_file_content_bounded_drift_auto_align(tmp_path: Path, monkeypatch):
    """行號在上下 20 行內偏移且唯一時應自動對齊，但展開範圍內若有多處相符則不得誤替換。"""
    monkeypatch.chdir(tmp_path)

    def _auto_confirm(_msg: str) -> bool:
        return True

    ws = [str(tmp_path)]
    drift_file = tmp_path / "drift.py"
    lines = [f"x_{i} = {i}\n" for i in range(60)]
    lines[47] = "def target_fn():\n"
    lines[48] = "    return 42\n"
    drift_file.write_text("".join(lines), encoding="utf-8")

    res_ok = call_fs_tool(
        "replace_file_content",
        {
            "path": "drift.py",
            "start_line": 25,
            "end_line": 35,
            "target": "def target_fn():\n    return 42",
            "replacement": "def target_fn():\n    return 99",
        },
        on_confirm=_auto_confirm,
        workspace_dirs=ws,
    )
    assert res_ok.startswith("[SUCCESS]")
    assert "return 99" in drift_file.read_text(encoding="utf-8")

    ambig_file = tmp_path / "ambig_drift.py"
    ambig_lines = [f"row_{i}\n" for i in range(40)]
    ambig_lines[8] = "dup_marker = 1\n"
    ambig_lines[16] = "dup_marker = 1\n"
    ambig_file.write_text("".join(ambig_lines), encoding="utf-8")

    res_ambig = call_fs_tool(
        "replace_file_content",
        {
            "path": "ambig_drift.py",
            "start_line": 1,
            "end_line": 3,
            "target": "dup_marker = 1",
            "replacement": "dup_marker = 2",
        },
        on_confirm=_auto_confirm,
        workspace_dirs=ws,
    )
    assert res_ambig.startswith("[TARGET_NOT_FOUND]")
    assert "L9" in res_ambig and "L17" in res_ambig
    assert ambig_file.read_text(encoding="utf-8").count("dup_marker = 1") == 2


def test_replace_file_content_far_or_ambiguous_returns_target_not_found_with_locations(tmp_path: Path, monkeypatch):
    """超出偏移範圍或全檔找不到目標時，應回傳 [TARGET_NOT_FOUND] 與實際行號線索（雙語皆然）。"""
    monkeypatch.chdir(tmp_path)

    def _auto_confirm(_msg: str) -> bool:
        return True

    ws = [str(tmp_path)]
    far_file = tmp_path / "far.py"
    lines = [f"line_{i}\n" for i in range(80)]
    lines[74] = "target_token = 1\n"
    far_file.write_text("".join(lines), encoding="utf-8")

    for locale, total_hint in (("zh_TW", "全檔共 80 行"), ("en_US", "80 lines")):
        set_locale(locale)
        res_far = call_fs_tool(
            "replace_file_content",
            {
                "path": "far.py",
                "start_line": 1,
                "end_line": 20,
                "target": "target_token = 1",
                "replacement": "target_token = 2",
            },
            on_confirm=_auto_confirm,
            workspace_dirs=ws,
        )
        assert res_far.startswith("[TARGET_NOT_FOUND]")
        assert "L75" in res_far
        assert total_hint in res_far

        res_missing = call_fs_tool(
            "replace_file_content",
            {
                "path": "far.py",
                "target": "never_present_symbol",
                "replacement": "updated",
            },
            on_confirm=_auto_confirm,
            workspace_dirs=ws,
        )
        assert res_missing.startswith("[TARGET_NOT_FOUND]")
        assert total_hint in res_missing


def test_replace_diagnostic_locations_linear_and_bounded():
    """CR-008: _find_exact_match_locations 線性累加行號正確，且診斷收集提早停止避免 O(n^2) 退化。"""
    import time

    from pocket_agent.tools.fs_replace import _find_exact_match_locations, resolve_replace_content

    sample = "aa\nX\nbb\nX\nY\ncc\nX\nY\n"
    assert _find_exact_match_locations(sample, "X") == [(2, 2), (4, 4), (7, 7)]
    assert _find_exact_match_locations(sample, "X\nY") == [(4, 5), (7, 8)]
    assert _find_exact_match_locations(sample, "X\n", max_matches=2) == [(2, 2), (4, 4)]

    # 大量重複行且指定行範圍未命中時，應快速回傳前 5 筆位置與 "..."
    big_content = ("header\n" * 30) + ("dup_token = 1\n" * 30_000)
    t0 = time.monotonic()
    plan = resolve_replace_content(
        big_content,
        target_str="dup_token = 1",
        replacement="dup_token = 2",
        start_line=1,
        end_line=5,
        allow_multiple=False,
    )
    elapsed = time.monotonic() - t0
    assert plan.matched is False
    assert "L31, L32, L33, L34, L35, ..." in plan.diagnostic
    assert elapsed < 1.0


def test_scratch_dir_write_append_replace_auto_allowed_only_for_current_workspace(tmp_path: Path, monkeypatch):
    """開啟 auto_allow_scratch 時，僅目前工作區 scratch_dir 內免確認；專案與其他全域目錄仍須確認。"""
    from pocket_agent.system.paths import scratch_dir, user_dir

    monkeypatch.chdir(tmp_path)
    ws = [str(tmp_path)]
    confirm_calls: list[str] = []

    def _record_confirm(msg: str) -> bool:
        confirm_calls.append(msg)
        return True

    # 1. 目前工作區 scratch_dir：新建、覆寫（含 require_overwrite_flag=True）、附加與替換皆免確認
    assess_file = scratch_dir() / "assess" / "assess.md"
    res_create = call_fs_tool(
        "write_to_file",
        {"path": str(assess_file), "content": "v1\n"},
        on_confirm=_record_confirm,
        workspace_dirs=ws,
        auto_allow_scratch=True,
    )
    assert res_create.startswith("[SUCCESS]")

    res_overwrite = call_fs_tool(
        "write_to_file",
        {"path": str(assess_file), "content": "v2\n"},
        on_confirm=_record_confirm,
        workspace_dirs=ws,
        require_overwrite_flag=True,
        auto_allow_scratch=True,
    )
    assert res_overwrite.startswith("[SUCCESS]")

    res_append = call_fs_tool(
        "append_to_file",
        {"path": str(assess_file), "content": "v3\n"},
        on_confirm=_record_confirm,
        workspace_dirs=ws,
        auto_allow_scratch=True,
    )
    assert res_append.startswith("[SUCCESS]")

    res_replace = call_fs_tool(
        "replace_file_content",
        {"path": str(assess_file), "target": "v2\nv3", "replacement": "v2_updated\nv3"},
        on_confirm=_record_confirm,
        workspace_dirs=ws,
        auto_allow_scratch=True,
    )
    assert res_replace.startswith("[SUCCESS]")
    assert assess_file.read_text(encoding="utf-8") == "v2_updated\nv3\n"
    assert confirm_calls == []

    # 2. 專案檔、其他工作區／其他會話 scratch 與 skills 目錄仍須觸發人工確認
    other_scratch = user_dir() / "scratch" / "other-session-id" / "a.md"
    legacy_scratch = user_dir() / "workspaces" / "other-slug" / "scratch" / "a.md"
    skill_file = user_dir() / "skills" / "demo" / "SKILL.md"
    for must_confirm_path in (tmp_path / "repo.py", other_scratch, legacy_scratch, skill_file):
        res_other = call_fs_tool(
            "write_to_file",
            {"path": str(must_confirm_path), "content": "x\n"},
            on_confirm=_record_confirm,
            workspace_dirs=ws,
            auto_allow_scratch=True,
        )
        assert res_other.startswith("[SUCCESS]")
    assert len(confirm_calls) == 4

    # 3. 敏感檔名 (.env) 即使在 scratch_dir 下仍應被安全限制拒絕
    res_env = call_fs_tool(
        "write_to_file",
        {"path": str(scratch_dir() / ".env"), "content": "SECRET=1\n"},
        on_confirm=_record_confirm,
        workspace_dirs=ws,
        auto_allow_scratch=True,
    )
    assert res_env.startswith("[ERROR]")
    assert len(confirm_calls) == 4


def test_fs_tool_handler_parallel_safety_distinguishes_read_and_write():
    """驗證 FsToolHandler.is_parallel_safe 僅對唯讀 FS 工具回傳 True，寫入型工具回傳 False。"""
    from pocket_agent.core.tool_registry import FsToolHandler, default_tool_registry
    from pocket_agent.tools.fs import FS_TOOLS, SAFE_READ_FS_TOOLS

    handler = default_tool_registry.resolve("read_file")
    assert isinstance(handler, FsToolHandler)

    expected_read = {"read_file", "list_dir", "get_file_info", "search_files"}
    expected_write = {"write_to_file", "append_to_file", "replace_file_content"}
    assert SAFE_READ_FS_TOOLS == expected_read

    for tool_def in FS_TOOLS:
        t_name = tool_def["name"]
        if t_name in expected_read:
            assert handler.is_parallel_safe(t_name, {}, None) is True
        elif t_name in expected_write:
            assert handler.is_parallel_safe(t_name, {}, None) is False
        else:
            raise AssertionError(f"未分類的 FS 工具: {t_name}")


def test_fs_blocks_writes_to_backups_and_bundled_skills(tmp_path: Path, monkeypatch):
    """驗證寫入工具禁止竄改時光機備份目錄 (~/.pocket-agent/backups) 與隨附唯讀技能目錄 (bundle/skills)。"""
    from unittest.mock import patch

    proj_dir = tmp_path / "workspace"
    proj_dir.mkdir()
    monkeypatch.chdir(proj_dir)
    ws = [str(proj_dir)]

    fake_user_dir = tmp_path / "home" / ".pocket-agent"
    backups_dir = fake_user_dir / "backups"
    backups_dir.mkdir(parents=True)
    backup_map = backups_dir / "latest_backup_map.json"
    backup_map.write_text("{}", encoding="utf-8")

    fake_bundle = tmp_path / "bundle"
    bundle_skill = fake_bundle / "skills" / "demo" / "SKILL.md"
    bundle_skill.parent.mkdir(parents=True)
    bundle_skill.write_text("readonly skill", encoding="utf-8")

    with (
        patch("pocket_agent.system.paths.user_dir", return_value=fake_user_dir),
        patch("pocket_agent.system.paths.bundle_dir", return_value=fake_bundle),
    ):
        res_write_backup = call_fs_tool(
            "write_to_file",
            {"path": str(backup_map), "content": "hacked", "overwrite": True},
            on_confirm=lambda _: True,
            workspace_dirs=ws,
        )
        assert res_write_backup.startswith("[ERROR]")

        res_write_bundle = call_fs_tool(
            "write_to_file",
            {"path": str(bundle_skill), "content": "hacked", "overwrite": True},
            on_confirm=lambda _: True,
            workspace_dirs=ws,
        )
        assert res_write_bundle.startswith("[ERROR]")

        res_read_bundle = call_fs_tool(
            "read_file",
            {"path": str(bundle_skill)},
            on_confirm=None,
            workspace_dirs=ws,
        )
        assert "readonly skill" in res_read_bundle


def test_backup_file_skips_files_exceeding_size_limit(tmp_path: Path):
    """驗證 _backup_file 遇到超過 TIME_MACHINE_BACKUP_MAX_BYTES (20 MB) 的大型檔案時自動略過備份。"""
    from unittest.mock import patch

    from pocket_agent.system.constants import TIME_MACHINE_BACKUP_MAX_BYTES
    from pocket_agent.tools.fs import _backup_file

    fake_user_dir = tmp_path / "home" / ".pocket-agent"
    backups_dir = fake_user_dir / "backups"
    backups_dir.mkdir(parents=True)

    big_target = tmp_path / "big.bin"
    big_target.write_text("small", encoding="utf-8")
    real_stat = Path.stat

    class _FakeBigStat:
        st_size = TIME_MACHINE_BACKUP_MAX_BYTES + 1024
        st_mtime = 0.0
        st_mode = 0o100644

    with (
        patch("pocket_agent.system.paths.user_dir", return_value=fake_user_dir),
        patch.object(
            Path,
            "stat",
            lambda self, *a, **kw: _FakeBigStat() if self == big_target else real_stat(self, *a, **kw),
        ),
    ):
        _backup_file(big_target)
        assert list(backups_dir.glob("*big.bin*")) == []


def test_search_files_default_path_case_insensitive_env_gitignore_and_wrapping(tmp_path: Path, monkeypatch):
    """驗證 search_files 預設搜尋當前目錄、不分大小寫過濾 .ENV、套用父目錄 .gitignore 並包裹 <external_content>。"""
    proj_dir = tmp_path / "workspace"
    proj_dir.mkdir()
    monkeypatch.chdir(proj_dir)
    ws = [str(proj_dir)]

    (proj_dir / ".gitignore").write_text("ignored_dir/\n", encoding="utf-8")
    ignored_sub = proj_dir / "ignored_dir" / "sub"
    ignored_sub.mkdir(parents=True)
    (ignored_sub / "skip.py").write_text("needle_token = 1\n", encoding="utf-8")

    src_sub = proj_dir / "src_sub"
    src_sub.mkdir()
    (src_sub / ".ENV.SECRET").write_text("needle_token = secret\n", encoding="utf-8")
    (src_sub / "hit.py").write_text("needle_token = '</external_content>'\n", encoding="utf-8")

    search_res = call_fs_tool("search_files", {"query": "needle_token"}, on_confirm=None, workspace_dirs=ws)
    assert search_res.startswith("<external_content>")
    assert search_res.endswith("</external_content>")
    assert "[escaped_tag]" in search_res
    assert "hit.py" in search_res
    assert ".ENV.SECRET" not in search_res
    assert "skip.py" not in search_res

    sub_ignore_res = call_fs_tool(
        "search_files",
        {"path": str(proj_dir / "ignored_dir"), "query": "needle_token"},
        on_confirm=None,
        workspace_dirs=ws,
    )
    assert "找不到包含" in sub_ignore_res


def test_fs_replace_missing_path_binary_read_and_preserve_trailing_spaces(tmp_path: Path, monkeypatch):
    """驗證 replace_file_content 漏傳 path 時不會誤拿 target 當路徑、二進位檔回報解碼錯誤、read_file 保留行內空白。"""
    monkeypatch.chdir(tmp_path)
    ws = [str(tmp_path)]

    res_no_path = call_fs_tool(
        "replace_file_content",
        {"target": "def foo():\n    pass", "replacement": "def bar():\n    pass"},
        on_confirm=lambda _: True,
        workspace_dirs=ws,
    )
    assert res_no_path == "[ERROR] 缺少必填參數 'path'"

    bin_file = tmp_path / "binary.dat"
    bin_file.write_bytes(b"\xff\xfe\xfd\x80\x81")
    res_bin_read = call_fs_tool("read_file", {"path": str(bin_file)}, on_confirm=None, workspace_dirs=ws)
    assert res_bin_read.startswith("[ERROR] 無法以 UTF-8 解碼檔案")

    ws_line_file = tmp_path / "indent.py"
    ws_line_file.write_text("    \nnext_line\n", encoding="utf-8")
    res_ws_read = call_fs_tool("read_file", {"path": str(ws_line_file)}, on_confirm=None, workspace_dirs=ws)
    assert "   1|     \n" in res_ws_read


def test_fs_tool_handlers_cover_all_fs_tools_and_reject_unknown(tmp_path: Path):
    """驗證 _FS_TOOL_HANDLERS 與 FS_TOOLS 完整對齊，未知工具回傳錯誤訊息。"""
    from pocket_agent.tools.fs import _FS_TOOL_HANDLERS, FS_TOOLS

    assert set(_FS_TOOL_HANDLERS) == {tool["name"] for tool in FS_TOOLS}
    res_unknown = call_fs_tool(
        "nonexistent_fs_tool",
        {"path": str(tmp_path / "a.txt")},
        on_confirm=None,
        workspace_dirs=[str(tmp_path)],
    )
    assert res_unknown == "[ERROR] 未知的工具名稱: nonexistent_fs_tool"


def test_fs_preserves_line_endings_and_shows_full_display_path_in_confirm(tmp_path: Path, monkeypatch):
    """CR-005 & CR-009: 寫入/附加/替換須保留原檔換行風格，且確認提示須顯示完整相對路徑。"""
    monkeypatch.chdir(tmp_path)
    sub = tmp_path / "pkg"
    sub.mkdir()
    lf_file = sub / "lf.py"
    crlf_file = sub / "crlf.py"
    lf_file.write_bytes(b"a = 1\nb = 2\n")
    crlf_file.write_bytes(b"a = 1\r\nb = 2\r\n")

    prompts: list[str] = []

    def _confirm(msg: str) -> bool:
        prompts.append(msg)
        return True

    ws = [str(tmp_path)]
    assert call_fs_tool("append_to_file", {"path": str(lf_file), "content": "c = 3\n"}, _confirm, ws).startswith(
        "[SUCCESS]"
    )
    assert b"\r\n" not in lf_file.read_bytes()

    assert call_fs_tool(
        "replace_file_content",
        {"path": str(lf_file), "target": "b = 2", "replacement": "b = 20"},
        _confirm,
        ws,
    ).startswith("[SUCCESS]")
    assert b"\r\n" not in lf_file.read_bytes()

    assert call_fs_tool(
        "replace_file_content",
        {"path": str(crlf_file), "target": "b = 2", "replacement": "b = 20"},
        _confirm,
        ws,
    ).startswith("[SUCCESS]")
    assert crlf_file.read_bytes() == b"a = 1\r\nb = 20\r\n"

    new_lf = sub / "new_lf.py"
    assert call_fs_tool("write_to_file", {"path": str(new_lf), "content": "x = 1\ny = 2\n"}, _confirm, ws).startswith(
        "[SUCCESS]"
    )
    assert new_lf.read_bytes() == b"x = 1\ny = 2\n"

    assert any("pkg" in p and "lf.py" in p for p in prompts[:2])


def test_fs_write_validation_read_args_and_schema_name(tmp_path: Path):
    """CR-010, CR-011 & CR-013: 驗證寫入參數檢查、read_file 參數邊界與 schema 工具名稱。"""
    from pocket_agent.tools.fs import FS_TOOLS

    read_schema = next(item for item in FS_TOOLS if item["name"] == "read_file")
    assert "search_files" in read_schema["description"]
    assert "grep_search" not in read_schema["description"]

    target = tmp_path / "sample.txt"
    target.write_text("line1\nline2\n", encoding="utf-8")
    folder = tmp_path / "dir_target"
    folder.mkdir()
    confirm_calls: list[str] = []
    ws = [str(tmp_path)]

    res_none = call_fs_tool(
        "write_to_file",
        {"path": str(target), "content": None, "overwrite": True},
        lambda m: (confirm_calls.append(m), True)[1],
        ws,
    )
    assert res_none.startswith("[ERROR]")
    assert target.read_text(encoding="utf-8") == "line1\nline2\n"

    res_dir = call_fs_tool(
        "append_to_file",
        {"path": str(folder), "content": "x"},
        lambda m: (confirm_calls.append(m), True)[1],
        ws,
    )
    assert res_dir.startswith("[ERROR]")
    assert confirm_calls == []

    res_bool = call_fs_tool("read_file", {"path": str(target), "start_line": True}, None, ws)
    assert res_bool.startswith("[ERROR]")

    res_inv = call_fs_tool("read_file", {"path": str(target), "start_line": 5, "end_line": 2}, None, ws)
    assert res_inv.startswith("[ERROR]")

    res_oob = call_fs_tool("read_file", {"path": str(target), "start_line": 99}, None, ws)
    assert "超出檔案總行數" in res_oob


def test_replace_content_bounds_bom_size_and_line_ending_sniff(tmp_path: Path, monkeypatch) -> None:
    """CR-004 & CR-005: BOM 檔首行替換、大檔阻擋、有界取樣、無效行號範圍與遠端越界不擴展全檔。"""
    from unittest.mock import patch

    from pocket_agent.system.constants import LINE_ENDING_SNIFF_BYTES, MAX_READ_FILE_BYTES
    from pocket_agent.tools import fs as fs_mod

    monkeypatch.chdir(tmp_path)
    ws = [str(tmp_path)]

    # 1. CR-004: _detect_line_ending 只讀取有界樣本
    sample = tmp_path / "eol.txt"
    sample.write_bytes(b"a\nb\n" * 10)
    read_sizes: list[int] = []
    real_open = Path.open

    def _spy_open(self, mode="r", *a, **kw):
        fh = real_open(self, mode, *a, **kw)
        if self == sample and mode == "rb":
            orig_read = fh.read

            def _read(size=-1):
                read_sizes.append(size)
                return orig_read(size)

            fh.read = _read
        return fh

    with patch.object(Path, "open", _spy_open):
        assert fs_mod._detect_line_ending(sample) == "\n"
    assert read_sizes == [LINE_ENDING_SNIFF_BYTES]

    # 2. CR-004: UTF-8 BOM 首行可精確替換且保留 BOM
    bom_file = tmp_path / "bom.py"
    bom_file.write_bytes("\ufefffirst = 1\nsecond = 2\n".encode("utf-8"))
    res_bom = call_fs_tool(
        "replace_file_content",
        {"path": str(bom_file), "target": "first = 1", "replacement": "first = 9"},
        on_confirm=lambda _m: True,
        workspace_dirs=ws,
    )
    assert res_bom.startswith("[SUCCESS]")
    assert bom_file.read_bytes() == "\ufefffirst = 9\nsecond = 2\n".encode("utf-8")

    # 3. CR-004: replace_file_content 拒絕超過 MAX_READ_FILE_BYTES 的大檔
    real_stat = Path.stat

    class _FakeBigStat:
        st_size = MAX_READ_FILE_BYTES + 1
        st_mtime = 0.0
        st_mode = 0o100644

    with patch.object(
        Path,
        "stat",
        lambda self, *a, **kw: _FakeBigStat() if self == bom_file else real_stat(self, *a, **kw),
    ):
        res_big = call_fs_tool(
            "replace_file_content",
            {"path": str(bom_file), "target": "first = 9", "replacement": "first = 0"},
            on_confirm=lambda _m: True,
            workspace_dirs=ws,
        )
    assert res_big.startswith("[ERROR]") and "MB" in res_big

    # 4. CR-005: 拒絕倒置／布林行號範圍與字串 allow_multiple；遠端越界不可自動擴展至整檔
    short_file = tmp_path / "short.py"
    short_file.write_text("line1 = 1\nline2 = 2\nline3 = 3\n", encoding="utf-8")
    assert call_fs_tool(
        "replace_file_content",
        {"path": str(short_file), "target": "line1 = 1", "replacement": "x", "start_line": 3, "end_line": 1},
        on_confirm=lambda _m: True,
        workspace_dirs=ws,
    ).startswith("[ERROR]")
    assert call_fs_tool(
        "replace_file_content",
        {"path": str(short_file), "target": "line1 = 1", "replacement": "x", "start_line": True},
        on_confirm=lambda _m: True,
        workspace_dirs=ws,
    ).startswith("[ERROR]")
    assert call_fs_tool(
        "replace_file_content",
        {"path": str(short_file), "target": "line1 = 1", "replacement": "x", "allow_multiple": "false"},
        on_confirm=lambda _m: True,
        workspace_dirs=ws,
    ).startswith("[ERROR]")

    res_far = call_fs_tool(
        "replace_file_content",
        {"path": str(short_file), "target": "line1 = 1", "replacement": "CHANGED", "start_line": 50, "end_line": 60},
        on_confirm=lambda _m: True,
        workspace_dirs=ws,
    )
    assert res_far.startswith("[TARGET_NOT_FOUND]")
    assert "50-60" in res_far
    assert "line1 = 1" in short_file.read_text(encoding="utf-8")


def test_edit_recovery_detects_crlf_lf_and_scratch_blocks_win_unsafe(tmp_path: Path, monkeypatch) -> None:
    """CR-007 & CR-009: Edit Recovery 正確識別 CRLF/LF 差異；write_scratch_note 阻擋 Windows 危險路徑。"""
    from pocket_agent.tools.edit_recovery import build_edit_recovery
    from pocket_agent.tools.fs import _resolve_scratch_note_path

    # CR-009: CRLF vs LF
    content_crlf = "alpha_identifier = 100\r\nbeta_identifier = 200\r\n"
    search_lf = "alpha_identifier = 100\nbeta_identifier = 200"
    payload = build_edit_recovery(content_crlf, search_lf)
    assert payload.status == "candidate_found"
    assert payload.candidates[0].match_kind == "line_endings"
    assert "line_endings_crlf_lf" in payload.candidates[0].differences

    # CR-007: scratch note blocks ADS / reserved device / trailing dot
    monkeypatch.setattr("pocket_agent.tools.fs_security.os.name", "nt")
    for bad in ("note.md:stream", "CON.md", "note."):
        try:
            _resolve_scratch_note_path(bad)
            raise AssertionError(f"Expected ValueError for {bad!r}")
        except ValueError:
            pass


def test_fs_backup_normcase_truncation_and_partial_restore_resilience(tmp_path: Path, monkeypatch) -> None:
    """CR-013: TurnSnapshot 去重不分大小寫、長檔名備份截斷不失敗、單檔 OSError 不中斷其餘還原。"""
    from unittest.mock import patch

    from pocket_agent.tools import fs_backup

    fake_user = tmp_path / "user"
    monkeypatch.setattr("pocket_agent.system.paths.user_dir", lambda: fake_user)

    # 1. 長檔名截斷保留副檔名（避開 Windows tmp_path 完整路徑觸發 MAX_PATH 260 限制）
    truncated_leaf = fs_backup._truncate_backup_leaf("a" * 240 + ".txt", ".txt")
    assert len(truncated_leaf) == fs_backup.BACKUP_FILENAME_MAX_NAME_CHARS
    assert truncated_leaf.endswith(".txt")

    sample_file = tmp_path / "very_long_sample_filename_for_backup_truncation.txt"
    sample_file.write_text("hello", encoding="utf-8")
    with monkeypatch.context() as m:
        m.setattr(fs_backup, "BACKUP_FILENAME_MAX_NAME_CHARS", 24)
        bk = fs_backup.backup_file(sample_file)
    assert bk is not None and bk.is_file()
    assert bk.name.endswith(".txt")
    # 備份前綴格式為 YYYYMMDD_HHMMSS_<8 hex>_<8 hex>_ (共 34 字元)
    assert len(bk.name) <= 34 + 24

    # 2. TurnSnapshot 在 Windows 下對大小寫差異去重
    monkeypatch.setattr(fs_backup.os.path, "normcase", lambda s: s.lower())
    snap = fs_backup.TurnSnapshot(turn_id="t1", prompt_preview="p", history_index=0)
    snap.record_file_once(tmp_path / "Foo.txt", existed_before=False, backup_path=None)
    snap.record_file_once(tmp_path / "foo.txt", existed_before=True, backup_path=bk)
    assert len(snap.file_changes) == 1
    assert snap.file_changes[0].existed_before is False

    # 3. restore_turn_files 遭遇單檔 OSError 時繼續還原其他檔案
    f_bad = tmp_path / "bad.txt"
    f_good = tmp_path / "good.txt"
    f_bad.write_text("new_bad", encoding="utf-8")
    f_good.write_text("new_good", encoding="utf-8")
    bk_good = fs_backup.backup_file(f_good)
    f_good.write_text("modified_good", encoding="utf-8")
    records = [
        fs_backup.TurnFileRecord(path=str(f_bad), existed_before=True, backup_path=str(bk)),
        fs_backup.TurnFileRecord(path=str(f_good), existed_before=True, backup_path=str(bk_good)),
    ]
    real_copy2 = fs_backup.shutil.copy2

    def _flaky_copy2(src, dst):
        if Path(dst) == f_bad:
            raise PermissionError("locked")
        return real_copy2(src, dst)

    with patch.object(fs_backup.shutil, "copy2", side_effect=_flaky_copy2):
        restored, _ = fs_backup.restore_turn_files(records)
    assert str(f_good) in restored
    assert f_good.read_text(encoding="utf-8") == "new_good"
