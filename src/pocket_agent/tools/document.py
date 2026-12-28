import contextlib
import io
import logging
import re
import sys
import threading
from collections.abc import Callable
from pathlib import Path

from pocket_agent.core.cancellation import OperationCancelled, check_cancelled
from pocket_agent.system.constants import (
    DEFAULT_TOOL_OUTPUT_CHARS,
    MAX_READ_FILE_BYTES,
    TOOL_NOT_FOUND_PREFIX,
)
from pocket_agent.system.i18n import t
from pocket_agent.tools.fs_security import validate_safe_path, wrap_external_content

log = logging.getLogger("pocket-agent")


class _DocumentParseError(RuntimeError):
    """內部文件解析或套件缺少錯誤，由公開工具邊界轉換為 `[ERROR]` 字串。"""


DOCUMENT_TOOLS = [
    {
        "type": "function",
        "name": "read_document",
        "description": (
            "Read and extract text from LOCAL workspace binary document files (.pdf, .docx, .pptx). "
            "Do NOT pass http:// or https:// URLs (use `read_url_content` for remote URLs). "
            "Supports optional start_page/end_page (1-based, for .pdf pages and .pptx slides) "
            "and char_offset (0-based) to paginate or continue reading large documents."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Local workspace absolute or relative path to the document file (not an HTTP URL).",
                },
                "start_page": {
                    "type": "integer",
                    "description": "Optional 1-based starting page (.pdf) or slide (.pptx).",
                },
                "end_page": {
                    "type": "integer",
                    "description": "Optional 1-based inclusive ending page (.pdf) or slide (.pptx).",
                },
                "char_offset": {
                    "type": "integer",
                    "description": "Optional 0-based character offset to continue reading truncated output.",
                },
            },
            "required": ["path"],
        },
        "_is_safe_read": True,
    }
]


def is_document_tool(name: str) -> bool:
    return any(tool["name"] == name for tool in DOCUMENT_TOOLS)


_PYMUPDF4LLM_LOCK = threading.Lock()


def _import_pymupdf4llm():
    """單次安全靜音匯入 pymupdf4llm，避免平行執行緒交錯改寫全域 stdout/stderr。"""
    cached = sys.modules.get("pymupdf4llm")
    if cached is not None:
        return cached
    with _PYMUPDF4LLM_LOCK:
        cached = sys.modules.get("pymupdf4llm")
        if cached is not None:
            return cached
        sink = io.StringIO()
        with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            import pymupdf4llm  # type: ignore

        return pymupdf4llm


def _coerce_optional_int(raw: object, name: str, *, min_value: int) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(t("document_tool.invalid_int_arg", name=name))
    try:
        val = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(t("document_tool.invalid_int_arg", name=name)) from exc
    if val < min_value:
        raise ValueError(t("document_tool.arg_below_min", name=name, min_value=min_value))
    return val


def _normalize_unit_range(start_page: int | None, end_page: int | None, total: int) -> tuple[int, int]:
    if total <= 0:
        return 0, 0
    s = start_page if start_page is not None else 1
    e = min(end_page, total) if end_page is not None else total
    if s > total or e < s:
        raise ValueError(t("document_tool.invalid_page_range", start=s, end=e, total=total))
    return s, e


def _extract_pdf(
    source: Path | bytes,
    *,
    start_page: int | None = None,
    end_page: int | None = None,
    include_range_header: bool = False,
) -> tuple[str, int, int, int]:
    """統一處理檔案或記憶體 PDF 擷取（pymupdf4llm 優先，失敗降級至 pypdf）。"""
    check_cancelled()
    is_bytes = isinstance(source, bytes)
    # 優先嘗試使用 pymupdf4llm (效果最佳，支援表格與 Markdown)，失敗時降級至 pypdf
    try:
        pymupdf4llm = _import_pymupdf4llm()
        import fitz  # type: ignore

        doc = fitz.open(stream=source, filetype="pdf") if is_bytes else fitz.open(str(source))
        try:
            total_pages = len(doc)
            if total_pages == 0:
                return "", 0, 0, 0
            s, e = _normalize_unit_range(start_page, end_page, total_pages)
            md_text = pymupdf4llm.to_markdown(doc, pages=list(range(s - 1, e)))
        finally:
            doc.close()
        if include_range_header:
            header = t("document_tool.page_range_header", start=s, end=e, total=total_pages)
            return f"{header}\n{md_text}", total_pages, s, e
        return md_text, total_pages, s, e
    except OperationCancelled, ValueError:
        raise
    except ImportError:
        pass
    except Exception as e:
        label = "bytes" if is_bytes else str(source)
        log.debug("pymupdf4llm 解析失敗，降級至 pypdf (%s): %s", label, e)

    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise _DocumentParseError(t("document_tool.missing_pdf_deps")) from exc

    reader = PdfReader(io.BytesIO(source)) if is_bytes else PdfReader(str(source))
    total_pages = len(reader.pages)
    if total_pages == 0:
        return "", 0, 0, 0
    s, e = _normalize_unit_range(start_page, end_page, total_pages)
    content: list[str] = []
    if include_range_header:
        content.append(t("document_tool.page_range_header", start=s, end=e, total=total_pages))
    for idx in range(s, e + 1):
        check_cancelled()
        content.append(t("document_tool.page_header", page=idx))
        text = reader.pages[idx - 1].extract_text()
        if text:
            content.append(text.strip())
    return "\n".join(content), total_pages, s, e


def extract_pdf_bytes_text(
    data: bytes,
    *,
    start_page: int | None = None,
    end_page: int | None = None,
) -> tuple[str, int, int, int]:
    """從記憶體 PDF 位元組擷取純文字，回傳 `(text, total_pages, actual_start, actual_end)`。"""
    return _extract_pdf(
        data,
        start_page=start_page,
        end_page=end_page,
        include_range_header=False,
    )


def _read_pdf(
    path: Path,
    *,
    start_page: int | None = None,
    end_page: int | None = None,
) -> tuple[str, int, int, int]:
    return _extract_pdf(
        path,
        start_page=start_page,
        end_page=end_page,
        include_range_header=True,
    )


def _read_docx(
    path: Path,
    *,
    start_page: int | None = None,
    end_page: int | None = None,
) -> tuple[str, int, int, int]:
    del start_page, end_page
    try:
        from docx import Document
    except ImportError as exc:
        raise _DocumentParseError(t("document_tool.missing_docx_dep")) from exc

    check_cancelled()
    doc = Document(str(path))
    content: list[str] = []
    for p in doc.paragraphs:
        check_cancelled()
        if p.text.strip():
            content.append(p.text.strip())

    # 抽取表格文字
    for i, table in enumerate(doc.tables):
        check_cancelled()
        content.append(t("document_tool.table_header", index=i + 1))
        for row in table.rows:
            row_data = [cell.text.strip().replace("\n", " ") for cell in row.cells]
            content.append(" | ".join(row_data))

    return "\n".join(content), 0, 0, 0


def _read_pptx(
    path: Path,
    *,
    start_page: int | None = None,
    end_page: int | None = None,
) -> tuple[str, int, int, int]:
    try:
        from pptx import Presentation
    except ImportError as exc:
        raise _DocumentParseError(t("document_tool.missing_pptx_dep")) from exc

    check_cancelled()
    prs = Presentation(str(path))
    total_slides = len(prs.slides)
    if total_slides == 0:
        return "", 0, 0, 0
    s, e = _normalize_unit_range(start_page, end_page, total_slides)
    content: list[str] = [t("document_tool.slide_range_header", start=s, end=e, total=total_slides)]
    for idx in range(s, e + 1):
        slide = prs.slides[idx - 1]
        check_cancelled()
        content.append(t("document_tool.slide_header", index=idx))
        for shape in slide.shapes:
            if getattr(shape, "has_table", False):
                for row in shape.table.rows:
                    row_data = [cell.text.strip().replace("\n", " ") for cell in row.cells]
                    content.append(" | ".join(row_data))
            elif hasattr(shape, "text") and shape.text.strip():
                content.append(shape.text.strip())
        if getattr(slide, "has_notes_slide", False):
            notes_frame = getattr(slide.notes_slide, "notes_text_frame", None)
            notes_text = getattr(notes_frame, "text", "") if notes_frame is not None else ""
            if notes_text and notes_text.strip():
                content.append(f"{t('document_tool.notes_header')}\n{notes_text.strip()}")
    return "\n".join(content), total_slides, s, e


_READERS: dict[str, Callable[..., tuple[str, int, int, int]]] = {
    ".pdf": _read_pdf,
    ".docx": _read_docx,
    ".pptx": _read_pptx,
}


def call_document_tool(name: str, args: dict, workspace_dirs: list[str] | None = None) -> str:
    if name != "read_document":
        return f"[ERROR] {t('document_tool.unknown_tool', name=name)}"

    path_str = args.get("path")
    if not path_str:
        return f"[ERROR] {t('document_tool.missing_path')}"

    if re.match(r"^\s*https?:/", str(path_str), re.IGNORECASE):
        return f"[ERROR] {t('document_tool.url_not_supported', path=path_str)}"

    try:
        start_page = _coerce_optional_int(args.get("start_page"), "start_page", min_value=1)
        end_page = _coerce_optional_int(args.get("end_page"), "end_page", min_value=1)
        char_offset = _coerce_optional_int(args.get("char_offset"), "char_offset", min_value=0) or 0
    except ValueError as e:
        return f"[ERROR] {e}"

    # 驗證路徑與套用工作區監禁 (Workspace Jail)
    try:
        target = validate_safe_path(str(path_str), workspace_dirs)
    except Exception as e:
        return f"[ERROR] {e}"

    if not target.exists():
        return f"{TOOL_NOT_FOUND_PREFIX} {t('fs_tool.file_not_found', path=path_str)}"
    if not target.is_file():
        return f"[ERROR] {t('document_tool.not_regular_file', path=target)}"

    try:
        fsize = target.stat().st_size
        if isinstance(fsize, int) and fsize > MAX_READ_FILE_BYTES:
            limit_mb = MAX_READ_FILE_BYTES // (1024 * 1024)
            return f"[ERROR] {t('document_tool.file_too_large', size=fsize, limit_mb=limit_mb)}"
    except OSError:
        pass

    ext = target.suffix.lower()
    reader_fn = _READERS.get(ext)
    if reader_fn is None:
        return f"[ERROR] {t('document_tool.unsupported_format', ext=ext)}"

    try:
        res, total_units, actual_start, actual_end = reader_fn(
            target,
            start_page=start_page,
            end_page=end_page,
        )
        total_chars = len(res)
        if char_offset > 0 and char_offset >= total_chars:
            return f"[ERROR] {t('document_tool.invalid_char_offset', offset=char_offset, total=total_chars)}"
        sliced = res[char_offset:]
        if len(sliced) > DEFAULT_TOOL_OUTPUT_CHARS:
            next_offset = char_offset + DEFAULT_TOOL_OUTPUT_CHARS
            if total_units > 0:
                notice = t(
                    "document_tool.truncated_notice_paged",
                    max_chars=DEFAULT_TOOL_OUTPUT_CHARS,
                    total_chars=total_chars,
                    next_offset=next_offset,
                    total_pages=total_units,
                    start_page=actual_start,
                    end_page=actual_end,
                )
            else:
                notice = t(
                    "document_tool.truncated_notice",
                    max_chars=DEFAULT_TOOL_OUTPUT_CHARS,
                    total_chars=total_chars,
                    next_offset=next_offset,
                )
            sliced = sliced[:DEFAULT_TOOL_OUTPUT_CHARS] + notice
        return wrap_external_content(sliced)
    except OperationCancelled:
        raise
    except (ValueError, _DocumentParseError) as e:
        return f"[ERROR] {e}"
    except Exception as e:
        log.exception("讀取文件 %s 失敗", target)
        return f"[ERROR] {t('document_tool.read_failed', error=e)}"
