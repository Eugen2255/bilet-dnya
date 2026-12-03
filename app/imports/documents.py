import lzma
import math
import os
import re
import subprocess
import time
import zlib
from contextlib import closing
from io import BytesIO
from pathlib import PurePosixPath
from unicodedata import normalize
from xml.etree.ElementTree import Element
from zipfile import BadZipFile, ZipFile

import pypdfium2 as pdfium
from defusedxml import ElementTree as xml
from defusedxml.common import DefusedXmlException
from PIL import Image, ImageOps, UnidentifiedImageError

from app.imports.errors import ImportProblem
from app.settings import settings


MAX_FILE_MIB = settings.imports.max_file_mib
MAX_FILE_BYTES = MAX_FILE_MIB * 1024 * 1024
MAX_PAGES = settings.imports.max_pages
MAX_CHARS = settings.imports.max_total_chars
MAX_DOCX_UNPACKED = 25 * 1024 * 1024
MAX_PIXELS = 20_000_000
MAX_IMPORT_SECONDS = settings.imports.timeout_seconds
PDF_SPARSE_TEXT_CHARS = 64
WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W = "{" + WORD_NS + "}"
EXTENSIONS = {".txt": "txt", ".pdf": "pdf", ".docx": "docx", ".jpg": "jpeg", ".jpeg": "jpeg", ".png": "png"}


def clean_text(value: str) -> str:
    value = normalize("NFC", value).replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    lines = [" ".join(line.split()) for line in value.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def clean_pasted_text(value: str) -> str:
    """Normalize control characters that slides and PDF viewers put into copied text."""
    # PowerPoint copies a soft line break as a vertical tab. Acrobat can mark a word hyphen with U+0002.
    value = value.replace("\x0b", "\n")
    return "".join(char for char in value if char in "\t\r\n\f" or not (ord(char) < 32 or ord(char) == 127))


def detect_format(filename: str, data: bytes) -> str:
    if not data:
        raise ImportProblem("UNREADABLE_FILE", "Файл пуст.", filename=filename)
    if len(data) > MAX_FILE_BYTES:
        raise ImportProblem("FILE_TOO_LARGE", f"Максимальный размер файла — {MAX_FILE_MIB} МБ.", filename=filename)
    if data.startswith(b"%PDF-"):
        actual = "pdf"
    elif data.startswith(b"PK\x03\x04"):
        actual = "docx"
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        actual = "png"
    elif data.startswith(b"\xff\xd8\xff"):
        actual = "jpeg"
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ImportProblem("UNSUPPORTED_FILE", "Поддерживаются TXT, PDF, DOCX, JPEG и PNG.",
                                filename=filename) from None
        if any(ord(ch) < 32 and ch not in "\t\r\n\f" for ch in text):
            raise ImportProblem("UNSUPPORTED_FILE", "Нужен текстовый файл в UTF-8.", filename=filename)
        actual = "txt"
    suffix = PurePosixPath(filename).suffix.lower()
    if suffix and EXTENSIONS.get(suffix) != actual:
        raise ImportProblem("UNSUPPORTED_FILE", "Расширение файла не соответствует его содержимому.",
                            filename=filename)
    return actual


def read_pages(filename: str, data: bytes, *, deadline: float, warnings: list[str] | None = None) -> list[dict]:
    """Extract text by page or paragraph. Problems the organizer should check are added to warnings."""
    kind = detect_format(filename, data)
    if kind == "txt":
        pages = data.decode("utf-8-sig").split("\f")
        check_page_count(len(pages), filename)
        result = [page_record("page", i, value) for i, value in enumerate(pages, 1) if clean_text(value)]
    elif kind == "docx":
        result = read_docx(filename, data)
    elif kind == "pdf":
        result = read_pdf(filename, data, deadline, warnings if warnings is not None else [])
    else:
        result = [page_record("page", 1, read_image(filename, data, deadline))]
    if not result:
        raise ImportProblem("UNREADABLE_FILE", "В файле не найден текст.", filename=filename)
    if sum(len(row["text"]) for row in result) > MAX_CHARS:
        raise ImportProblem("TEXT_LIMIT", f"Превышен лимит в {MAX_CHARS} извлечённых знаков.", filename=filename)
    return result


def page_record(kind: str, number: int, value: str) -> dict:
    return {"locator": {kind: number}, "text": clean_text(value)}


def check_page_count(count: int, filename: str) -> None:
    if count > MAX_PAGES:
        raise ImportProblem("TOO_MANY_PAGES", f"В файле может быть не больше {MAX_PAGES} страниц.", filename=filename)


def docx_value(node: Element, path: str) -> str | None:
    child = node.find(path, {"w": WORD_NS})
    return child.get(W + "val") if child is not None else None


def docx_indent(node: Element) -> int | None:
    indent = node.find(f"{W}ind")
    if indent is not None:
        value = indent.get(W + "start", indent.get(W + "left", ""))
        if re.fullmatch(r"-?[0-9]{1,9}", value):
            return int(value)
    return None


def docx_enabled(flag: Element | None) -> bool:
    return flag is not None and flag.get(W + "val", "true") not in {"0", "false", "off"}


def docx_paragraph_breaks(root: Element, styles: Element) -> int:
    """Count pages that paragraph properties start: page breaks before paragraphs and section starts.

    A break comes from the paragraph, its style chain, the default paragraph style or the document defaults.
    """
    paragraph_styles = {
        key: style for style in styles.findall(W + "style")
        if (key := style.get(W + "styleId")) and style.get(W + "type", "paragraph") == "paragraph"
    }
    default_style = next((key for key, style in paragraph_styles.items()
                          if style.get(W + "default") in {"1", "true", "on"}), None)
    document_default = docx_enabled(styles.find(f"{W}docDefaults/{W}pPrDefault/{W}pPr/{W}pageBreakBefore"))
    resolved: dict[str, bool] = {}

    def style_breaks(style_id: str | None) -> bool:
        # Untrusted styles can form long or cyclic basedOn chains, so resolve them without recursion.
        chain: dict[str, None] = {}
        while style_id in paragraph_styles and style_id not in resolved and style_id not in chain:
            chain[style_id] = None
            style_id = docx_value(paragraph_styles[style_id], "w:basedOn")
        result = resolved.get(style_id, document_default)
        for child_id in reversed(chain):
            flag = paragraph_styles[child_id].find(f"{W}pPr/{W}pageBreakBefore")
            if flag is not None:
                result = docx_enabled(flag)
            resolved[child_id] = result
        return result

    breaks = 0
    # w:type says how the section that owns these properties starts, so the first section adds no page.
    section_starts: list[str | None] = []
    for index, paragraph in enumerate(root.iter(W + "p")):
        props = paragraph.find(W + "pPr")
        own = props.find(W + "pageBreakBefore") if props is not None else None
        style_id = docx_value(props, "w:pStyle") if props is not None else None
        if style_id not in paragraph_styles:
            style_id = default_style
        # A break before the first paragraph does not add a page.
        if index and (docx_enabled(own) if own is not None else style_breaks(style_id)):
            breaks += 1
        section = props.find(W + "sectPr") if props is not None else None
        if section is not None:
            section_starts.append(docx_value(section, "w:type"))
    if section_starts:
        last = root.find(f"{W}body/{W}sectPr")
        section_starts.append(docx_value(last, "w:type") if last is not None else None)
        breaks += sum(start not in {"continuous", "nextColumn"} for start in section_starts[1:])
    return breaks


def docx_list_properties(root: Element, numbering: Element, styles: Element) -> dict[Element, dict]:
    definitions = {
        abstract.get(W + "abstractNumId"): {level.get(W + "ilvl"): level for level in abstract.findall(W + "lvl")}
        for abstract in numbering.findall(W + "abstractNum")
    }
    instances = {node.get(W + "numId"): node for node in numbering.findall(W + "num")}
    paragraph_styles = {key: style for style in styles.findall(W + "style") if (key := style.get(W + "styleId"))}
    resolved_styles: dict[str, tuple[str | None, str | None, int | None]] = {}

    def style_properties(style_id: str | None) -> tuple[str | None, str | None, int | None]:
        chain = {}
        while style_id in paragraph_styles and style_id not in resolved_styles and style_id not in chain:
            style = paragraph_styles[style_id]
            chain[style_id] = style.find(W + "pPr")
            style_id = docx_value(style, "w:basedOn")
        num_id, numbered_style, indent = resolved_styles.get(style_id, (None, None, None))
        for child_id, properties in reversed(chain.items()):
            if properties is not None:
                if inherited := docx_value(properties, "w:numPr/w:numId"):
                    num_id, numbered_style = inherited, child_id
                if (own_indent := docx_indent(properties)) is not None:
                    indent = own_indent
            resolved_styles[child_id] = num_id, numbered_style, indent
        return num_id, numbered_style, indent

    members = {}
    for paragraph in root.iter(W + "p"):
        props = paragraph.find(W + "pPr")
        if props is None:
            continue
        style_id = docx_value(props, "w:pStyle")
        inherited_id, numbered_style, style_indent = style_properties(style_id)
        num_id = docx_value(props, "w:numPr/w:numId") or inherited_id
        if not num_id or num_id == "0":
            continue
        instance = instances.get(num_id)
        levels = definitions.get(docx_value(instance, "w:abstractNumId"), {}) if instance is not None else {}
        depth = docx_value(props, "w:numPr/w:ilvl")
        if depth is None and (style_id or numbered_style):
            depth = next((key for key, level in levels.items()
                          if docx_value(level, "w:pStyle") in {style_id, numbered_style} - {None}), None)
        depth = depth or "0"
        if depth not in "012345678" or len(depth) != 1:
            continue
        level = levels.get(depth)
        if instance is not None:
            override = instance.find(f"{W}lvlOverride[@{W}ilvl='{depth}']/{W}lvl")
            if override is not None:
                level = override
        list_format = docx_value(level, "w:numFmt") if level is not None else None
        if list_format == "none":
            continue
        indent = docx_indent(props)
        level_props = level.find(W + "pPr") if level is not None else None
        if indent is None:
            indent = docx_indent(level_props) if level_props is not None else None
        if indent is None:
            indent = style_indent
        members[paragraph] = {"depth": int(depth), "indent": indent, "format": list_format}
    return members


def read_docx(filename: str, data: bytes) -> list[dict]:
    try:
        with ZipFile(BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > 2048 or sum(file.file_size for file in entries) > MAX_DOCX_UNPACKED:
                raise ImportProblem("DOCX_UNPACK_LIMIT", "Документ слишком велик после распаковки.", filename=filename)
            members = set(archive.namelist())
            if "[Content_Types].xml" not in members or "word/document.xml" not in members:
                raise ImportProblem("UNSUPPORTED_FILE", "Архив не является документом DOCX.", filename=filename)
            root = xml.fromstring(archive.read("word/document.xml"))
            if root.tag != W + "document":
                raise ImportProblem("UNSUPPORTED_FILE", "Содержимое не является документом DOCX.", filename=filename)
            declared = 0
            if "docProps/app.xml" in members:
                props = xml.fromstring(archive.read("docProps/app.xml"))
                count = next((child.text for child in props if child.tag.endswith("}Pages")), "")
                if count and count.isascii() and count.isdecimal() and len(count) < 12:
                    declared = int(count)
            numbering = (xml.fromstring(archive.read("word/numbering.xml"))
                         if "word/numbering.xml" in members else Element("numbering"))
            styles = (xml.fromstring(archive.read("word/styles.xml"))
                      if "word/styles.xml" in members else Element("styles"))
    # A damaged entry raises zlib.error, a truncated one EOFError and an unknown compression NotImplementedError.
    except (BadZipFile, OSError, KeyError, RuntimeError, EOFError, NotImplementedError, zlib.error, lzma.LZMAError,
            UnicodeDecodeError, xml.ParseError, DefusedXmlException):
        raise ImportProblem("UNREADABLE_FILE", "Не удалось прочитать DOCX.", filename=filename) from None

    explicit = sum(node.get(W + "type") == "page" for node in root.iter(W + "br")) + docx_paragraph_breaks(root, styles)
    rendered = sum(1 for _ in root.iter(W + "lastRenderedPageBreak"))
    check_page_count(max(declared, explicit + 1, rendered + 1), filename)
    native_lists = docx_list_properties(root, numbering, styles)
    records = []
    for i, paragraph in enumerate(root.iter(W + "p"), 1):
        pieces = []
        for part in paragraph.iter():
            if part.tag == W + "t":
                pieces.append(part.text or "")
            elif part.tag in {W + "tab", W + "br", W + "cr"}:
                pieces.append("\n" if part.tag != W + "tab" else " ")
        text = clean_text("".join(pieces))
        if text:
            record = {"locator": {"paragraph": i}, "text": text}
            if paragraph in native_lists:
                record["list"] = native_lists[paragraph]
            records.append(record)
    return records


def has_page_scan(page: pdfium.PdfPage) -> bool:
    """Detect a page-sized raster while ignoring small logos and illustrations."""
    left, bottom, right, top = page.get_bbox()
    area = (right - left) * (top - bottom)
    if area <= 0 or not math.isfinite(area):
        return False
    for image in page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE]):
        bounds = image.get_bounds()
        # Images inside Form XObjects use the form's coordinates.
        form = image.container
        while form is not None:
            bounds = form.get_matrix().on_rect(*bounds)
            form = form.container
        x0, y0, x1, y1 = bounds
        width = max(0, min(right, x1) - max(left, x0))
        height = max(0, min(top, y1) - max(bottom, y0))
        if width * height >= area / 2:
            return True
    return False


def read_pdf(filename: str, data: bytes, deadline: float, warnings: list[str]) -> list[dict]:
    section = None
    unrecognized = []
    try:
        with closing(pdfium.PdfDocument(data)) as pdf:
            check_page_count(len(pdf), filename)
            rows = []
            total = 0
            for i in range(len(pdf)):
                section = i + 1
                remaining_time(deadline, filename, section)
                with closing(pdf[i]) as page:
                    with closing(page.get_textpage()) as textpage:
                        text = clean_text(textpage.get_text_bounded())
                    # A digitally added page number or footer can be the only searchable text on a scan.
                    if not text or (len(text) <= PDF_SPARSE_TEXT_CHARS and has_page_scan(page)):
                        width, height = page.get_size()
                        if width <= 0 or height <= 0 or not math.isfinite(width * height):
                            raise ImportProblem("UNREADABLE_FILE", "Некорректный размер страницы.",
                                                filename=filename, page=section)
                        scale = min(2.5, math.sqrt(MAX_PIXELS / (width * height)))
                        if max(width, height) * scale > 12_000:
                            scale = 12_000 / max(width, height)
                        # A caption beside a photo is readable text, so OCR that finds nothing keeps it.
                        # A page that already has text also keeps it when OCR fails, with a warning.
                        try:
                            with closing(page.render(scale=scale)) as bitmap:
                                recognized = ocr(bitmap.to_pil(), filename, section, deadline, required=not text)
                        except ImportProblem as problem:
                            if not text or problem.code not in {"OCR_TIMEOUT", "OCR_FAILED"}:
                                raise
                            recognized = ""
                            unrecognized.append(section)
                        if len(recognized) > len(text):
                            text = recognized
                total += len(text)
                if total > MAX_CHARS:
                    raise ImportProblem("TEXT_LIMIT", f"Превышен лимит в {MAX_CHARS} извлечённых знаков.",
                                        filename=filename, page=section)
                rows.append({"locator": {"page": section}, "text": text})
            if unrecognized:
                pages = ", ".join(map(str, unrecognized[:10])) + (" и другие" if len(unrecognized) > 10 else "")
                warnings.append(f"{filename}: не удалось распознать изображение на страницах {pages}. "
                                "Сохранён только текстовый слой. Проверьте эти страницы.")
            return rows
    except (pdfium.PdfiumError, ValueError, OSError):
        raise ImportProblem("UNREADABLE_FILE", "Не удалось прочитать PDF.", filename=filename, page=section) from None


def read_image(filename: str, data: bytes, deadline: float) -> str:
    try:
        with Image.open(BytesIO(data)) as image:
            if image.width * image.height > MAX_PIXELS:
                raise ImportProblem("IMAGE_TOO_LARGE", "Уменьшите разрешение изображения.", filename=filename, page=1)
            return ocr(ImageOps.exif_transpose(image), filename, 1, deadline)
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
        raise ImportProblem("UNREADABLE_FILE", "Не удалось прочитать изображение.", filename=filename, page=1) from None


def remaining_time(deadline: float, filename: str, page: int) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise ImportProblem("IMPORT_TIMEOUT", "Импорт занял слишком много времени. Разделите файлы.",
                            filename=filename, page=page)
    return left


def ocr(image: Image.Image, filename: str, page: int, deadline: float, *, required: bool = True) -> str:
    buffer = BytesIO()
    image.convert("RGB").save(buffer, "PNG")
    executable = os.getenv("TESSERACT_BIN", "tesseract")
    try:
        process = subprocess.run(
            [executable, "stdin", "stdout", "-l", "rus+eng", "--psm", "3"],
            input=buffer.getvalue(), capture_output=True,
            timeout=min(settings.imports.ocr_timeout_seconds, remaining_time(deadline, filename, page)),
            check=True,
        )
    except subprocess.TimeoutExpired:
        raise ImportProblem("OCR_TIMEOUT", "Распознавание страницы заняло слишком много времени.",
                            filename=filename, page=page) from None
    except (OSError, subprocess.CalledProcessError):
        raise ImportProblem("OCR_FAILED", "Не удалось запустить распознавание страницы.",
                            filename=filename, page=page) from None
    text = clean_text(process.stdout.decode("utf-8", "replace"))
    if not text and required:
        raise ImportProblem("UNREADABLE_FILE", "Текст не распознан. Загрузите чёткую страницу или вставьте текст.",
                            filename=filename, page=page)
    return text
