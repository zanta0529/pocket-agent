"""文件讀取工具 (document.py) 單元測試：正文哨兵隔離、分頁偏移、PDF 降級與缺套件錯誤。"""

import builtins
from pathlib import Path

import pytest

from pocket_agent.core.tool_registry import classify_tool_result
from pocket_agent.system.constants import DEFAULT_TOOL_OUTPUT_CHARS
from pocket_agent.tools import document as doc_mod
from pocket_agent.tools.document import call_document_tool, extract_pdf_bytes_text


def test_read_docx_starting_with_error_prefix_is_wrapped_and_paginated(tmp_path: Path, monkeypatch) -> None:
    """首段為 [ERROR] 開頭且超長的正常 DOCX，仍應套用 char_offset、輸出上限與 <external_content> 包裝。"""
    from docx import Document

    monkeypatch.chdir(tmp_path)
    docx_path = tmp_path / "incident_report.docx"
    doc = Document()
    first_para = "[ERROR] Connection refused while connecting to upstream gateway."
    doc.add_paragraph(first_para)
    doc.add_paragraph("DETAIL_LINE " * 1500)
    doc.save(str(docx_path))

    res_zero = call_document_tool("read_document", {"path": str(docx_path)}, workspace_dirs=[str(tmp_path)])
    assert res_zero.startswith("<external_content>\n")
    assert res_zero.endswith("\n</external_content>")
    assert first_para in res_zero
    assert f"已達單次讀取上限 {DEFAULT_TOOL_OUTPUT_CHARS} 字元" in res_zero
    assert classify_tool_result(res_zero) == (True, "ok")

    offset = 19
    res_offset = call_document_tool(
        "read_document",
        {"path": str(docx_path), "char_offset": offset},
        workspace_dirs=[str(tmp_path)],
    )
    assert res_offset.startswith("<external_content>\nrefused while connecting")
    assert res_offset.endswith("\n</external_content>")
    assert "[ERROR] Connection" not in res_offset
    assert "refused while connecting" in res_offset
    assert f"已達單次讀取上限 {DEFAULT_TOOL_OUTPUT_CHARS} 字元" in res_offset
    assert classify_tool_result(res_offset) == (True, "ok")


def test_read_corrupted_docx_returns_error(tmp_path: Path, monkeypatch) -> None:
    """損壞的 DOCX 仍應透過例外走既有錯誤回傳路徑。"""
    monkeypatch.chdir(tmp_path)
    bad_docx = tmp_path / "corrupt.docx"
    bad_docx.write_bytes(b"not-a-valid-zip-or-docx-file")

    res = call_document_tool("read_document", {"path": str(bad_docx)}, workspace_dirs=[str(tmp_path)])
    assert res.startswith("[ERROR] 讀取文件失敗:")
    assert classify_tool_result(res) == (False, "error")


def test_read_pptx_and_pdf_fallback_dispatch(tmp_path: Path, monkeypatch) -> None:
    """驗證共用 _READERS 派發下的 PPTX 讀取與 PDF (pymupdf4llm -> pypdf) 降級行為。"""
    from pptx import Presentation
    from pypdf import PdfWriter

    monkeypatch.chdir(tmp_path)

    pptx_path = tmp_path / "deck.pptx"
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "[ERROR] Not actually an error slide"
    prs.save(str(pptx_path))

    pptx_res = call_document_tool("read_document", {"path": str(pptx_path)}, workspace_dirs=[str(tmp_path)])
    assert pptx_res.startswith("<external_content>\n")
    assert "[ERROR] Not actually an error slide" in pptx_res

    pdf_path = tmp_path / "sample.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    with pdf_path.open("wb") as fh:
        writer.write(fh)

    monkeypatch.setattr(doc_mod, "_import_pymupdf4llm", lambda: (_ for _ in ()).throw(RuntimeError("fallback test")))
    pdf_res = call_document_tool("read_document", {"path": str(pdf_path)}, workspace_dirs=[str(tmp_path)])
    assert pdf_res.startswith("<external_content>\n")
    assert "第 1 頁" in pdf_res


@pytest.mark.parametrize(
    ("ext", "blocked_pkg", "expected_substr"),
    [
        (".docx", "docx", "python-docx"),
        (".pptx", "pptx", "python-pptx"),
        (".pdf", "pypdf", "pymupdf4llm 或 pypdf"),
    ],
)
def test_missing_dependencies_raise_clean_error(
    tmp_path: Path,
    monkeypatch,
    ext: str,
    blocked_pkg: str,
    expected_substr: str,
) -> None:
    """缺套件時應拋出專屬解析例外並在公開邊界轉為乾淨 [ERROR] 訊息。"""
    monkeypatch.chdir(tmp_path)
    target = tmp_path / f"sample{ext}"
    target.write_bytes(b"dummy")

    if ext == ".pdf":
        monkeypatch.setattr(doc_mod, "_import_pymupdf4llm", lambda: (_ for _ in ()).throw(ImportError("no pymupdf")))

    real_import = builtins.__import__

    def _fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == blocked_pkg or name.startswith(f"{blocked_pkg}."):
            raise ImportError(f"blocked {blocked_pkg}")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _fake_import)

    res = call_document_tool("read_document", {"path": str(target)}, workspace_dirs=[str(tmp_path)])
    assert res.startswith("[ERROR] ")
    assert expected_substr in res
    assert "讀取文件失敗" not in res

    if ext == ".pdf":
        with pytest.raises(RuntimeError, match="pymupdf4llm"):
            extract_pdf_bytes_text(b"%PDF-1.4")


def test_import_pymupdf4llm_fast_path_and_thread_safe_stdio(monkeypatch) -> None:
    """CR-001: 已載入時走無鎖快速路徑不重導向 stdout/stderr；並發匯入後還原原始串流。"""
    import contextlib
    import sys
    import types
    from concurrent.futures import ThreadPoolExecutor

    sentinel_mod = types.ModuleType("pymupdf4llm")
    redirect_calls: list[bool] = []
    real_redirect = contextlib.redirect_stdout

    def _spy_redirect(new_target):
        redirect_calls.append(True)
        return real_redirect(new_target)

    monkeypatch.setattr(contextlib, "redirect_stdout", _spy_redirect)
    monkeypatch.setitem(sys.modules, "pymupdf4llm", sentinel_mod)

    assert doc_mod._import_pymupdf4llm() is sentinel_mod
    assert redirect_calls == []

    # 移除快取並模擬多執行緒同時呼叫，確認 stdout/stderr 不被污染
    orig_out, orig_err = sys.stdout, sys.stderr
    monkeypatch.delitem(sys.modules, "pymupdf4llm", raising=False)
    real_import = builtins.__import__

    def _fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "pymupdf4llm":
            sys.modules["pymupdf4llm"] = sentinel_mod
            return sentinel_mod
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _fake_import)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: doc_mod._import_pymupdf4llm(), range(4)))
    assert all(r is sentinel_mod for r in results)
    assert len(redirect_calls) == 1
    assert sys.stdout is orig_out
    assert sys.stderr is orig_err
