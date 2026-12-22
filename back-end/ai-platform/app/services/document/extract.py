"""Reading PDF and DOCX files into page content.

A PDF is read page by page: selectable text pages are put in reading order and
image-only pages go through Tesseract. A DOCX has no pages, so its body is
walked in document order (paragraphs and tables together) and treated as one
page. A page the extractor does not understand is left as the text layer
returned it, so the quality checks judge what was actually read.
"""

from __future__ import annotations

import io
import logging

import pymupdf
import pytesseract
from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph
from PIL import Image

from app.core.config import Settings
from app.core.exceptions import UnreadableDocument
from app.services.document.layout import read_in_reading_order
from app.services.document.text import ExtractedDocument, PageContent

logger = logging.getLogger(__name__)

# Resolution used when a page has to be rendered for OCR.
OCR_DPI = 200

# A DOCX has no pages; it is treated as a single block.
_BLOCK_SEPARATOR = "\n\n"


def extract_pdf(content: bytes, settings: Settings) -> ExtractedDocument:
    """Reads every page of the PDF and returns the assembled document."""
    pages, page_count = _read_pages(content, settings)

    text = "\n\n".join(page.text for page in pages if page.text)
    method = _overall_method(pages)

    return ExtractedDocument(
        text=text,
        pages=tuple(pages),
        page_count=page_count,
        method=method,
    )


def _read_pages(content: bytes, settings: Settings) -> tuple[list[PageContent], int]:
    """Classifies each page, reads the ones that need OCR and orders the text."""
    pages: list[PageContent] = []

    with pymupdf.open(stream=content, filetype="pdf") as document:
        for page in document:
            text = page.get_text("text").strip()

            if len(text) >= settings.ocr_page_char_threshold:
                ordered, order_ok = read_in_reading_order(page)
                pages.append(
                    PageContent(
                        text=ordered or text,
                        method="text",
                        reading_order_ok=order_ok,
                    )
                )
                continue

            ocr_text, confidence = _ocr_page(page, settings)
            pages.append(
                PageContent(
                    text=ocr_text,
                    method="ocr" if ocr_text else "empty",
                    ocr_confidence=confidence if ocr_text else None,
                )
            )

        page_count = document.page_count

    return pages, page_count


def _ocr_page(page: pymupdf.Page, settings: Settings) -> tuple[str, float]:
    """Renders one page and reads it with Tesseract."""
    try:
        pixmap = page.get_pixmap(dpi=OCR_DPI)
        image = Image.open(io.BytesIO(pixmap.tobytes("png")))
    except Exception as exc:
        logger.warning("Could not render page %s for OCR: %s", page.number, exc)
        return "", 0.0

    return ocr_image(image, settings.ocr_languages)


def ocr_image(image: Image.Image, languages: str) -> tuple[str, float]:
    """Reads an image and returns its text plus the mean word confidence."""
    try:
        data = pytesseract.image_to_data(
            image,
            lang=languages,
            output_type=pytesseract.Output.DICT,
        )
    except pytesseract.TesseractError as exc:
        logger.warning("Tesseract could not read the page: %s", exc)
        return "", 0.0
    except (FileNotFoundError, OSError) as exc:
        # Tesseract is not installed in this image (it lives in the Docker
        # image, not on a developer machine).
        logger.warning("Tesseract is not available: %s", exc)
        return "", 0.0
    except Exception as exc:
        logger.warning("OCR failed for the page: %s", exc)
        return "", 0.0

    words: list[str] = []
    confidences: list[float] = []

    for text, confidence in zip(data.get("text", []), data.get("conf", []), strict=False):
        try:
            score = float(confidence)
        except TypeError, ValueError:
            continue
        if score < 0:
            # -1 means "no confidence for this box".
            continue
        cleaned = (text or "").strip()
        if not cleaned:
            continue
        words.append(cleaned)
        confidences.append(score)

    if not words:
        return "", 0.0

    return " ".join(words), sum(confidences) / len(confidences)


def _overall_method(pages: list[PageContent]) -> str:
    if not pages:
        return "empty"
    with_text = [page for page in pages if page.method == "text"]
    with_ocr = [page for page in pages if page.method == "ocr"]
    if not with_ocr and not with_text:
        return "empty"
    if not with_ocr:
        return "text"
    if not with_text:
        return "ocr"
    return "hybrid"


def extract_docx(content: bytes) -> ExtractedDocument:
    """Reads the paragraphs and tables of a DOCX, in document order."""
    try:
        document = Document(io.BytesIO(content))
    except Exception as exc:
        raise UnreadableDocument("The DOCX could not be read") from exc

    blocks: list[str] = []
    tables = 0

    for element in document.element.body:
        tag = element.tag.split("}")[-1]
        if tag == "p":
            text = Paragraph(element, document).text.strip()
            if text:
                blocks.append(text)
        elif tag == "tbl":
            table = Table(element, document)
            rendered = _render_table(table)
            if rendered:
                blocks.append(rendered)
                tables += 1

    text = _BLOCK_SEPARATOR.join(blocks)
    pages = (PageContent(text=text),) if text else ()

    logger.info("Read a DOCX with %s block(s) and %s table(s)", len(blocks), tables)

    return ExtractedDocument(
        text=text,
        pages=pages,
        page_count=1 if text else 0,
    )


def _render_table(table: Table) -> str:
    """Renders a table as markdown rows."""
    rows: list[str] = []
    for row in table.rows:
        cells = [cell.text.strip().replace("\n", " ") for cell in row.cells]
        if any(cells):
            rows.append("| " + " | ".join(cells) + " |")
    if not rows:
        return ""
    header = rows[0]
    separator = "| " + " | ".join("---" for _ in header.split("|")[1:-1]) + " |"
    return "\n".join([header, separator, *rows[1:]])
