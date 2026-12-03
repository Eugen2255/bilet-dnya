import os
import shutil
import struct
import subprocess
import time
import unittest
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID
from zipfile import ZIP_DEFLATED, ZIP_LZMA, ZipFile

import psycopg
from PIL import Image, ImageDraw, ImageFont

from app.imports.documents import MAX_FILE_BYTES, clean_pasted_text, detect_format, read_pages
from app.imports.errors import ImportProblem
from app.imports.questions import draft_document_questions, draft_questions
from app.imports.service import (
    IMPORT_JOB_TYPE, Upload, create_import, expire_uploads, extract_all, handle_import_job, read_import,
)
from app.queue import claim_job
from test_worker import COURSE


EDITOR = UUID("30000000-0000-4000-8000-000000000001")
STUDENT_MEMBER = UUID("30000000-0000-4000-8000-000000000002")


def pdf_text(pages: int = 1) -> bytes:
    kids = " ".join(f"{i + 5} 0 R" for i in range(pages))
    text = b"BT /F1 14 Tf 48 780 Td (What is a primary key?) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {pages} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(text)} >>\nstream\n".encode() + text + b"\nendstream",
        *[b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
          b"/Resources << /Font << /F1 3 0 R >> >> /Contents 4 0 R >>"] * pages,
    ]
    return pdf_document(objects)


def pdf_document(objects: list[bytes]) -> bytes:
    data = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f"{i} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(data)
    data.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        data.extend(f"{offset:010} 00000 n \n".encode())
    data.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(data)


def pdf_scan_with_footer(image: Image.Image, *, full_size: bool = True) -> bytes:
    image_bytes = BytesIO()
    image.save(image_bytes, "JPEG")
    raster = image_bytes.getvalue()
    transform = b"1000 0 0 300" if full_size else b"100 0 0 30"
    content = b"q " + transform + b" 0 35 cm /Scan Do Q\nBT /F1 14 Tf 48 12 Td (Page 1) Tj ET"
    form_content = b"/Raster Do"
    return pdf_document([
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [5 0 R] /Count 1 >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 1000 350]"
        b" /Resources << /Font << /F1 3 0 R >> /XObject << /Scan 6 0 R >> >> /Contents 4 0 R >>",
        b"<< /Type /XObject /Subtype /Form /BBox [0 0 1 1] /Resources << /XObject << /Raster 7 0 R >> >> "
        + f"/Length {len(form_content)} >>\nstream\n".encode() + form_content + b"\nendstream",
        b"<< /Type /XObject /Subtype /Image /Filter /DCTDecode /ColorSpace /DeviceRGB /BitsPerComponent 8 "
        + f"/Width {image.width} /Height {image.height} /Length {len(raster)} >>\nstream\n".encode()
        + raster + b"\nendstream",
    ])


def docx_text(
    body="<w:p><w:r><w:t>Что такое ключ?</w:t></w:r></w:p>", *, numbering="", styles=""
) -> bytes:
    types = {
        "document": "document.main+xml",
        "numbering": "numbering+xml",
        "styles": "styles+xml",
    }
    parts = {"document": f"<w:body>{body}</w:body>", "numbering": numbering, "styles": styles}
    rels = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    pkg = "http://schemas.openxmlformats.org/package/2006"
    word = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        overrides = [
            f'<Override PartName="/word/{name}.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.{types[name]}"/>'
            for name, content in parts.items() if content
        ]
        archive.writestr("[Content_Types].xml", f'<Types xmlns="{pkg}/content-types">'
                         '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                         + "".join(overrides) + '</Types>')
        archive.writestr("_rels/.rels", f'<Relationships xmlns="{pkg}/relationships">'
                         f'<Relationship Id="rId1" Type="{rels}/officeDocument" Target="word/document.xml"/>'
                         '</Relationships>')
        relationships = [
            f'<Relationship Id="rId{i}" Type="{rels}/{name}" Target="{name}.xml"/>'
            for i, name in enumerate(("numbering", "styles"), 1) if parts[name]
        ]
        if relationships:
            archive.writestr("word/_rels/document.xml.rels", f'<Relationships xmlns="{pkg}/relationships">'
                             + "".join(relationships) + '</Relationships>')
        for name, content in parts.items():
            if content:
                archive.writestr(f"word/{name}.xml", f'<w:{name} xmlns:w="{word}">{content}</w:{name}>')
    return stream.getvalue()


def styled_word_questions() -> bytes:
    def paragraph(style, text):
        return f'<w:p><w:pPr><w:pStyle w:val="{style}"/></w:pPr><w:r><w:t>{text}</w:t></w:r></w:p>'

    body = "".join(paragraph("ListNumber", f"Вопрос {i}?") + "".join(
        paragraph("DerivedBullet", f"Подпункт {j} к вопросу {i}") for j in range(1, 4)
    ) for i in range(1, 17))
    styles = """
        <w:style w:type="paragraph" w:styleId="ListNumber">
            <w:pPr><w:numPr><w:numId w:val="1"/></w:numPr></w:pPr>
        </w:style>
        <w:style w:type="paragraph" w:styleId="ListBullet2">
            <w:pPr><w:numPr><w:numId w:val="2"/></w:numPr></w:pPr>
        </w:style>
        <w:style w:type="paragraph" w:styleId="DerivedBullet"><w:basedOn w:val="ListBullet2"/></w:style>
    """
    numbers = """
        <w:abstractNum w:abstractNumId="0"><w:lvl w:ilvl="0">
            <w:start w:val="1"/><w:numFmt w:val="decimal"/><w:pStyle w:val="ListNumber"/>
            <w:lvlText w:val="%1."/><w:pPr><w:ind w:left="360" w:hanging="360"/></w:pPr>
        </w:lvl></w:abstractNum>
        <w:abstractNum w:abstractNumId="1"><w:lvl w:ilvl="0">
            <w:start w:val="1"/><w:numFmt w:val="bullet"/><w:pStyle w:val="ListBullet2"/>
            <w:lvlText w:val="•"/><w:pPr><w:ind w:left="720" w:hanging="360"/></w:pPr>
        </w:lvl></w:abstractNum>
        <w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>
        <w:num w:numId="2"><w:abstractNumId w:val="1"/></w:num>
    """
    return docx_text(body, numbering=numbers, styles=styles)


def scan() -> Image.Image:
    image = Image.new("RGB", (1000, 300), "white")
    ImageDraw.Draw(image).text((60, 75), "What is a primary key?", font=ImageFont.load_default(size=56), fill="black")
    return image


class ImportFormatTests(unittest.TestCase):
    def extract(self, filename, data):
        return read_pages(filename, data, deadline=time.monotonic() + 25)

    def test_text_pdf_docx_and_limits(self):
        self.assertEqual(self.extract("notes.txt", "\ufeffПервичный   ключ\r\nВнешний ключ".encode()),
                         [{"locator": {"page": 1}, "text": "Первичный ключ\nВнешний ключ"}])
        self.assertEqual(self.extract("questions.pdf", pdf_text()),
                         [{"locator": {"page": 1}, "text": "What is a primary key?"}])
        self.assertEqual(self.extract("questions.docx", docx_text()),
                         [{"locator": {"paragraph": 1}, "text": "Что такое ключ?"}])
        for filename, input_data, code in [
            ("too_large.txt", b"x" * (MAX_FILE_BYTES + 1), "FILE_TOO_LARGE"),
            ("wrong.pdf", b"plain text", "UNSUPPORTED_FILE"),
            ("big.pdf", pdf_text(31), "TOO_MANY_PAGES"),
            ("big.txt", b"x" * 200_001, "TEXT_LIMIT"),
        ]:
            with self.subTest(code=code), self.assertRaises(ImportProblem) as error:
                self.extract(filename, input_data)
            self.assertEqual(error.exception.code, code)
            self.assertEqual(error.exception.filename, filename)

    @unittest.skipUnless(shutil.which(os.getenv("TESSERACT_BIN", "tesseract")), "Requires Tesseract OCR")
    def test_ocr_image_and_scanned_pdf(self):
        image = scan()
        for filename, kind in [("scan.jpg", "JPEG"), ("scan.png", "PNG"), ("scan.pdf", "PDF")]:
            stream = BytesIO()
            image.save(stream, kind)
            with self.subTest(kind=kind):
                pages = self.extract(filename, stream.getvalue())
                self.assertIn("primary key", pages[0]["text"].lower())
        empty = Image.new("RGB", (800, 300), "white")
        stream = BytesIO()
        image.save(stream, "PDF", save_all=True, append_images=[empty])
        with self.assertRaises(ImportProblem) as error:
            self.extract("material.pdf", stream.getvalue())
        self.assertEqual((error.exception.code, error.exception.filename, error.exception.page),
                         ("UNREADABLE_FILE", "material.pdf", 2))

    @unittest.skipUnless(shutil.which(os.getenv("TESSERACT_BIN", "tesseract")), "Requires Tesseract OCR")
    def test_ocr_reads_scan_with_a_searchable_pdf_footer(self):
        pages = self.extract("scan.pdf", pdf_scan_with_footer(scan()))
        self.assertEqual(pages[0]["locator"], {"page": 1})
        self.assertIn("primary key", pages[0]["text"].lower())

    def test_pdf_small_image_does_not_trigger_ocr(self):
        with patch("app.imports.documents.ocr") as ocr:
            pages = self.extract("digital.pdf", pdf_scan_with_footer(scan(), full_size=False))
        ocr.assert_not_called()
        self.assertEqual(pages, [{"locator": {"page": 1}, "text": "Page 1"}])

    def test_pdf_caption_survives_ocr_that_finds_no_text(self):
        photo = Image.new("RGB", (1000, 300), "white")
        nothing = subprocess.CompletedProcess([], 0, stdout=b" \n\x0c", stderr=b"")
        with patch("app.imports.documents.subprocess.run", return_value=nothing) as run:
            pages = self.extract("slides.pdf", pdf_scan_with_footer(photo))
        run.assert_called_once()
        self.assertEqual(pages, [{"locator": {"page": 1}, "text": "Page 1"}])
        # A page without any text still fails, as before.
        stream = BytesIO()
        photo.save(stream, "PDF")
        with patch("app.imports.documents.subprocess.run", return_value=nothing), \
                self.assertRaises(ImportProblem) as error:
            self.extract("blank.pdf", stream.getvalue())
        self.assertEqual((error.exception.code, error.exception.page), ("UNREADABLE_FILE", 1))

    def test_pdf_caption_survives_ocr_timeout_and_failure_with_a_warning(self):
        photo = Image.new("RGB", (1000, 300), "white")
        for failure in (subprocess.TimeoutExpired(["tesseract"], 1), OSError("tesseract is missing")):
            warnings = []
            with self.subTest(failure=type(failure).__name__), \
                    patch("app.imports.documents.subprocess.run", side_effect=failure):
                pages = read_pages("slides.pdf", pdf_scan_with_footer(photo), deadline=time.monotonic() + 25,
                                   warnings=warnings)
                self.assertEqual(pages, [{"locator": {"page": 1}, "text": "Page 1"}])
                self.assertEqual(warnings, ["slides.pdf: не удалось распознать изображение на страницах 1. "
                                            "Сохранён только текстовый слой. Проверьте эти страницы."])
        # Without a text layer the page has nothing to keep, so the file still fails.
        stream = BytesIO()
        photo.save(stream, "PDF")
        with patch("app.imports.documents.subprocess.run", side_effect=subprocess.TimeoutExpired(["tesseract"], 1)), \
                self.assertRaises(ImportProblem) as error:
            self.extract("scan.pdf", stream.getvalue())
        self.assertEqual(error.exception.code, "OCR_TIMEOUT")

    def test_docx_with_bad_name_encoding_or_lzma_data_is_reported_as_docx(self):
        def damaged(data: bytes, find: bytes, replace: bytes) -> bytes:
            self.assertIn(find, data)
            return data.replace(find, replace)

        # A name flagged as UTF-8 that does not decode raises UnicodeDecodeError inside zipfile.
        stream = BytesIO()
        with ZipFile(BytesIO(docx_text())) as source, ZipFile(stream, "w") as target:
            for item in source.infolist():
                target.writestr(item, source.read(item))
            target.writestr("word/é.xml", "<x/>")
        names = damaged(stream.getvalue(), "word/é.xml".encode(), b"word/\xff\xfe.xml")
        # A damaged LZMA stream raises lzma.LZMAError.
        stream = BytesIO()
        with ZipFile(BytesIO(docx_text("<w:p><w:r><w:t>" + "Ключ " * 400 + "</w:t></w:r></w:p>"))) as source, \
                ZipFile(stream, "w", compression=ZIP_LZMA) as target:
            for item in source.infolist():
                target.writestr(item.filename, source.read(item))
        data = bytearray(stream.getvalue())
        start = data.index(b"word/document.xml") + len("word/document.xml") + 40
        data[start:start + 32] = b"\x00" * 32
        for name, payload in (("names.docx", names), ("lzma.docx", bytes(data))):
            with self.subTest(name=name), self.assertRaises(ImportProblem) as error:
                self.extract(name, payload)
            self.assertEqual((error.exception.code, str(error.exception)), ("UNREADABLE_FILE", "Не удалось прочитать DOCX."))

    def test_pasted_control_characters_are_normalized(self):
        text = clean_pasted_text("Что такое\x0bпервичный ключ?\nРепли\x02кация?\x07")
        self.assertEqual(text, "Что такое\nпервичный ключ?\nРепликация?")
        self.assertEqual(detect_format("questions.txt", text.encode()), "txt")

    def test_rule_based_numbering_and_grounded_model_suggestion(self):
        numbered = "Заголовок\n1. Что такое ключ?\nУточните ограничение.\n2) Что такое транзакция?"
        questions, warnings, used = draft_questions(numbered, "q.txt")
        self.assertEqual(questions[0]["text"], "Что такое ключ? Уточните ограничение.")
        self.assertTrue(warnings)
        self.assertFalse(used)
        mixed = "Заголовок\nЧто такое ключ?\nОпишите атомарность"
        questions, _, used = draft_questions(mixed, "q.txt", lambda _: '{"questions":["Что такое ключ?"]}')
        self.assertTrue(used)
        self.assertEqual(len(questions), 1)
        _, _, used = draft_questions(mixed, "q.txt", lambda _: '{"questions":["Выдуманный вопрос"]}')
        self.assertFalse(used)
        with self.assertRaises(ImportProblem) as error:
            draft_questions("я" * 501, "long.txt")
        self.assertEqual(error.exception.code, "QUESTION_TOO_LONG")

    def test_numbered_questions_keep_bullet_subpoints_after_extraction(self):
        source = "\n".join(
            f"{i}. Вопрос {i}?\n  - Первый подпункт\n  • Второй подпункт\n  - Третий подпункт"
            for i in range(1, 17)
        )
        pages = self.extract("questions.txt", source.encode())
        questions, warnings, used = draft_questions(pages[0]["text"], "questions.txt")
        self.assertEqual(questions, [
            {"ordinal": i, "text": f"Вопрос {i}? - Первый подпункт • Второй подпункт - Третий подпункт"}
            for i in range(1, 17)
        ])
        self.assertEqual(warnings, [])
        self.assertFalse(used)

    def test_numbered_subpoints_with_another_delimiter_stay_in_their_question(self):
        def texts(source):
            return [question["text"] for question in draft_questions(source, "questions.txt")[0]]

        source = "1. Нормальные формы:\n   1) первая\n   2) вторая\n2. Индексы?\n   1) B-дерево\n3. Транзакции?"
        pages = self.extract("questions.txt", source.encode())
        self.assertEqual(texts(pages[0]["text"]),
                         ["Нормальные формы: 1) первая 2) вторая", "Индексы? 1) B-дерево", "Транзакции?"])
        # After such runs were seen, a run that ends the text belongs to the last question.
        self.assertEqual(texts("1. Формы:\n1) первая\n2) вторая\n2. Индексы?\n1) B-дерево"),
                         ["Формы: 1) первая 2) вторая", "Индексы? 1) B-дерево"])
        self.assertEqual(texts("1) Ключ?\n1. Первичный\n2. Внешний\n2) Индекс?"),
                         ["Ключ? 1. Первичный 2. Внешний", "Индекс?"])

    def test_separate_numbered_lists_stay_separate_questions(self):
        def texts(source):
            return [question["text"] for question in draft_questions(source, "questions.txt")[0]]

        preamble = ("Требования:\n1) Отвечать устно.\n2) Время 5 минут.\nВопросы:\n"
                    "1. Что такое ключ?\n2. Что такое индекс?\n3. Что такое транзакция?")
        self.assertEqual(texts(preamble), ["Отвечать устно.", "Время 5 минут. Вопросы:", "Что такое ключ?",
                                           "Что такое индекс?", "Что такое транзакция?"])
        practice = ("Теория\n1. Что такое ключ?\n2. Что такое индекс?\n"
                    "Практика\n1) Создайте таблицу.\n2) Добавьте индекс.\n3) Напишите запрос.")
        self.assertEqual(texts(practice), ["Что такое ключ?", "Что такое индекс? Практика", "Создайте таблицу.",
                                           "Добавьте индекс.", "Напишите запрос."])
        self.assertEqual(texts("1. Первый\n2) Второй\n1) Третий\n2) Четвёртый"),
                         ["Первый", "Второй", "Третий", "Четвёртый"])
        # Sections that restart numbering with the same delimiter are still separate questions.
        sections = "1. Что такое ключ?\n2. Что такое индекс?\n1. Создайте таблицу.\n2. Добавьте индекс."
        self.assertEqual(len(texts(sections)), 4)

    def test_damaged_docx_is_unreadable(self):
        stream = BytesIO()
        with ZipFile(BytesIO(docx_text())) as source, ZipFile(stream, "w", ZIP_DEFLATED) as target:
            for name in source.namelist():
                target.writestr(name, source.read(name))
        data = bytearray(stream.getvalue())
        with ZipFile(BytesIO(bytes(data))) as archive:
            entry = archive.getinfo("word/document.xml")
        start = entry.header_offset + 30 + len(entry.filename.encode()) + len(entry.extra)
        # Deflate block type 3 is invalid, so zipfile raises zlib.error instead of BadZipFile.
        data[start:start + entry.compress_size] = b"\xff" * entry.compress_size
        with self.assertRaises(ImportProblem) as error:
            self.extract("questions.docx", bytes(data))
        self.assertEqual((error.exception.code, error.exception.filename), ("UNREADABLE_FILE", "questions.docx"))

    def test_unexpected_parser_error_fails_the_file(self):
        with TemporaryDirectory() as temp:
            storage, import_id, data = Path(temp), UUID(int=1), b"\x89PNG\r\n\x1a\nbroken"
            (storage / str(import_id)).mkdir()
            (storage / str(import_id) / "1.upload").write_bytes(data)
            ref = {"ordinal": 1, "filename": "scan.png", "sha256": sha256(data).hexdigest()}
            with patch("app.imports.service.read_pages", side_effect=struct.error("bad chunk")), \
                    self.assertRaises(ImportProblem) as error:
                extract_all(storage, import_id, [ref])
        self.assertEqual((error.exception.code, error.exception.filename), ("UNREADABLE_FILE", "scan.png"))
        # The organizer sees a plain message. The exception type goes to operation_errors.
        self.assertEqual(error.exception.cause, "PARSER_STRUCT_ERROR")
        self.assertNotIn("cause", error.exception.detail())

    def test_bullet_only_questions_remain_separate(self):
        questions, _, used = draft_questions("- Что такое ключ?\n• Что такое транзакция?", "questions.txt")
        self.assertEqual(questions, [
            {"ordinal": 1, "text": "Что такое ключ?"},
            {"ordinal": 2, "text": "Что такое транзакция?"},
        ])
        self.assertFalse(used)

    def test_word_numbered_questions_keep_styled_list_subpoints(self):
        filename = "questions.docx"
        pages = self.extract(filename, styled_word_questions())
        self.assertEqual(pages[1]["text"], "Подпункт 1 к вопросу 1")
        self.assertEqual(pages[1]["locator"], {"paragraph": 2})
        questions, warnings, used = draft_document_questions(pages, filename)
        self.assertEqual(questions, [
            {"ordinal": i, "text": f"Вопрос {i}? " + " ".join(
                f"• Подпункт {j} к вопросу {i}" for j in range(1, 4)
            )}
            for i in range(1, 17)
        ])
        self.assertFalse(warnings)
        self.assertFalse(used)

    def test_word_multilevel_list_splits_top_level_bullets(self):
        def paragraph(level, text):
            return (f'<w:p><w:pPr><w:numPr><w:ilvl w:val="{level}"/><w:numId w:val="1"/></w:numPr>'
                    f'</w:pPr><w:r><w:t>{text}</w:t></w:r></w:p>')

        body = paragraph(0, "Первый вопрос?") + paragraph(1, "Подпункт") + paragraph(0, "Второй вопрос?")
        numbers = """
            <w:abstractNum w:abstractNumId="0">
                <w:multiLevelType w:val="multilevel"/>
                <w:lvl w:ilvl="0"><w:numFmt w:val="bullet"/><w:lvlText w:val="•"/></w:lvl>
                <w:lvl w:ilvl="1"><w:numFmt w:val="decimal"/><w:lvlText w:val="%2)"/></w:lvl>
            </w:abstractNum>
            <w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>
        """
        filename = "questions.docx"
        pages = self.extract(filename, docx_text(body, numbering=numbers))
        questions, _, _ = draft_document_questions(pages, filename)
        self.assertEqual(questions, [
            {"ordinal": 1, "text": "Первый вопрос? • Подпункт"},
            {"ordinal": 2, "text": "Второй вопрос?"},
        ])

    def test_typed_question_number_between_word_list_items_starts_a_question(self):
        def paragraph(text, level=None):
            props = (f'<w:pPr><w:numPr><w:ilvl w:val="{level}"/><w:numId w:val="1"/></w:numPr></w:pPr>'
                     if level is not None else "")
            return f"<w:p>{props}<w:r><w:t>{text}</w:t></w:r></w:p>"

        numbers = """
            <w:abstractNum w:abstractNumId="0"><w:multiLevelType w:val="multilevel"/>
                <w:lvl w:ilvl="0"><w:numFmt w:val="decimal"/><w:lvlText w:val="%1."/></w:lvl>
                <w:lvl w:ilvl="1"><w:numFmt w:val="bullet"/><w:lvlText w:val="•"/></w:lvl>
            </w:abstractNum>
            <w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>
        """
        body = (paragraph("Первый вопрос?", 0) + paragraph("Подпункт первого", 1)
                + paragraph("2. Второй вопрос?") + paragraph("Подпункт второго", 1)
                + paragraph("1. Пояснение, а не вопрос.") + paragraph("Третий вопрос?", 0))
        filename = "questions.docx"
        questions, _, _ = draft_document_questions(self.extract(filename, docx_text(body, numbering=numbers)), filename)
        self.assertEqual([question["text"] for question in questions], [
            "Первый вопрос? • Подпункт первого",
            "Второй вопрос? • Подпункт второго 1. Пояснение, а не вопрос.",
            "Третий вопрос?",
        ])
        # A typed 1) 2) sublist stays in its question although 2) matches the next question number.
        body = (paragraph("Первый вопрос?", 0) + paragraph("1) первый пункт") + paragraph("2) второй пункт")
                + paragraph("Второй вопрос?", 0))
        questions, _, _ = draft_document_questions(self.extract(filename, docx_text(body, numbering=numbers)), filename)
        self.assertEqual([question["text"] for question in questions],
                         ["Первый вопрос? 1) первый пункт 2) второй пункт", "Второй вопрос?"])
        # A nested Word bullet inside that sublist does not turn the next typed item into a question.
        body = (paragraph("Первый вопрос?", 0) + paragraph("1) первый пункт") + paragraph("Пояснение", 1)
                + paragraph("2) второй пункт") + paragraph("Второй вопрос?", 0))
        questions, _, _ = draft_document_questions(self.extract(filename, docx_text(body, numbering=numbers)), filename)
        self.assertEqual([question["text"] for question in questions],
                         ["Первый вопрос? 1) первый пункт • Пояснение 2) второй пункт", "Второй вопрос?"])

    def test_first_typed_number_keeps_native_question_boundaries_and_subpoints(self):
        def paragraph(text, level=None):
            props = (f'<w:pPr><w:numPr><w:ilvl w:val="{level}"/><w:numId w:val="1"/></w:numPr></w:pPr>'
                     if level is not None else "")
            return f"<w:p>{props}<w:r><w:t>{text}</w:t></w:r></w:p>"

        body = (paragraph("5. Что такое ключ?") + paragraph("Уточните ограничения.", 1)
                + paragraph("Что такое индекс?", 0) + paragraph("Приведите пример.", 1)
                + paragraph("Что такое транзакция?", 0) + paragraph("8. Как устроена блокировка?"))
        for numbering_format in ("decimal", "bullet"):
            with self.subTest(numbering_format=numbering_format):
                numbers = f"""
                    <w:abstractNum w:abstractNumId="0"><w:multiLevelType w:val="multilevel"/>
                        <w:lvl w:ilvl="0"><w:numFmt w:val="{numbering_format}"/></w:lvl>
                        <w:lvl w:ilvl="1"><w:numFmt w:val="bullet"/></w:lvl>
                    </w:abstractNum>
                    <w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>
                """
                filename = "questions.docx"
                pages = self.extract(filename, docx_text(body, numbering=numbers))
                questions, warnings, used = draft_document_questions(pages, filename)
                self.assertEqual(questions, [
                    {"ordinal": 1, "text": "Что такое ключ? • Уточните ограничения."},
                    {"ordinal": 2, "text": "Что такое индекс? • Приведите пример."},
                    {"ordinal": 3, "text": "Что такое транзакция?"},
                    {"ordinal": 4, "text": "Как устроена блокировка?"},
                ])
                self.assertFalse(warnings)
                self.assertFalse(used)

    def test_docx_page_limit_counts_paragraph_page_breaks(self):
        def document(paragraph, count, styles="", tail=""):
            return docx_text("".join(paragraph.format(i=i) for i in range(1, count + 1)) + tail, styles=styles)

        plain = '<w:p><w:r><w:t>Страница {i}</w:t></w:r></w:p>'
        direct = '<w:p><w:pPr><w:pageBreakBefore/></w:pPr><w:r><w:t>Страница {i}</w:t></w:r></w:p>'
        styled = '<w:p><w:pPr><w:pStyle w:val="Chapter"/></w:pPr><w:r><w:t>Глава {i}</w:t></w:r></w:p>'
        chapter = """
            <w:style w:type="paragraph" w:styleId="Break"><w:pPr><w:pageBreakBefore/></w:pPr></w:style>
            <w:style w:type="paragraph" w:styleId="Chapter"><w:basedOn w:val="Break"/></w:style>
        """
        unbroken = chapter.replace('w:styleId="Chapter"><w:basedOn w:val="Break"/>',
                                   'w:styleId="Chapter"><w:basedOn w:val="Break"/><w:pPr><w:pageBreakBefore w:val="false"/></w:pPr>')
        default_style = ('<w:style w:type="paragraph" w:default="1" w:styleId="Normal">'
                         '<w:pPr><w:pageBreakBefore/></w:pPr></w:style>')
        defaults = '<w:docDefaults><w:pPrDefault><w:pPr><w:pageBreakBefore/></w:pPr></w:pPrDefault></w:docDefaults>'
        cyclic = """
            <w:style w:type="paragraph" w:styleId="A"><w:basedOn w:val="B"/></w:style>
            <w:style w:type="paragraph" w:styleId="B"><w:basedOn w:val="A"/></w:style>
        """
        next_page = '<w:p><w:pPr><w:sectPr/></w:pPr><w:r><w:t>Раздел {i}</w:t></w:r></w:p>'
        continuous = ('<w:p><w:pPr><w:sectPr><w:type w:val="continuous"/></w:sectPr></w:pPr>'
                      '<w:r><w:t>Раздел {i}</w:t></w:r></w:p>')
        last_continuous = '<w:sectPr><w:type w:val="continuous"/></w:sectPr>'
        # w:type tells how a section starts: 30 next-page sections ending in a continuous one make 30 pages.
        cases = [
            ("30 direct", document(direct, 30), True),
            ("31 direct", document(direct, 31), False),
            ("inherited style", document(styled, 31, chapter), False),
            ("derived style off", document(styled, 31, unbroken), True),
            ("default style", document(plain, 31, default_style), False),
            ("document defaults", document(plain, 31, defaults), False),
            ("direct off", document('<w:p><w:pPr><w:pageBreakBefore w:val="0"/></w:pPr>'
                                    '<w:r><w:t>{i}</w:t></w:r></w:p>', 31, default_style), True),
            ("cyclic styles", document('<w:p><w:pPr><w:pStyle w:val="A"/></w:pPr><w:r><w:t>{i}</w:t></w:r></w:p>',
                                       31, cyclic), True),
            ("30 sections, continuous last", document(next_page, 30, tail=last_continuous), True),
            ("31 next-page sections", document(next_page, 30), False),
            ("continuous sections", document(continuous, 31), True),
        ]
        for name, data, accepted in cases:
            with self.subTest(name):
                if accepted:
                    self.assertTrue(self.extract("pages.docx", data))
                else:
                    with self.assertRaises(ImportProblem) as error:
                        self.extract("pages.docx", data)
                    self.assertEqual(error.exception.code, "TOO_MANY_PAGES")

    def test_word_literal_question_numbers_keep_native_bullet_subpoints(self):
        body = """
            <w:p><w:r><w:t>1. Первый вопрос?</w:t></w:r></w:p>
            <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr>
                <w:r><w:t>Подпункт</w:t></w:r>
            </w:p>
            <w:p><w:r><w:t>2. Второй вопрос?</w:t></w:r></w:p>
            <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr>
                <w:r><w:t>Третий вопрос?</w:t></w:r>
            </w:p>
        """
        numbers = """
            <w:abstractNum w:abstractNumId="0">
                <w:lvl w:ilvl="0"><w:numFmt w:val="bullet"/><w:lvlText w:val="•"/></w:lvl>
            </w:abstractNum>
            <w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>
        """
        filename = "questions.docx"
        pages = self.extract(filename, docx_text(body, numbering=numbers))
        questions, _, _ = draft_document_questions(pages, filename)
        self.assertEqual(questions, [
            {"ordinal": 1, "text": "Первый вопрос? Подпункт"},
            {"ordinal": 2, "text": "Второй вопрос?"},
            {"ordinal": 3, "text": "Третий вопрос?"},
        ])


@unittest.skipUnless(os.getenv("BILET_TEST_DATABASE_URL"), "Requires a seeded test PostgreSQL")
class ImportJobTests(unittest.TestCase):
    def test_failures_reach_operation_errors_and_retries_are_capped(self):
        def errors(db, job):
            return db.execute("SELECT provider, code FROM operation_errors WHERE job_id = %s ORDER BY id",
                              (job.id,)).fetchall()

        with psycopg.connect(os.environ["BILET_TEST_DATABASE_URL"], autocommit=True) as db, TemporaryDirectory() as temp:
            storage = Path(temp) / "uploads"
            with db.transaction(force_rollback=True):
                cases = [
                    ("parser", patch("app.imports.service.read_pages", side_effect=struct.error("bad chunk")),
                     "UNREADABLE_FILE", "PARSER_STRUCT_ERROR"),
                    # An unexpected error after parsing fails at once instead of leaving the import in processing.
                    ("draft", patch("app.imports.service.draft_document_questions", side_effect=IndexError("bug")),
                     "IMPORT_FAILED", "PARSER_INDEX_ERROR"),
                    ("user", patch("app.imports.service.read_pages",
                                   side_effect=ImportProblem("TEXT_LIMIT", "Много текста.", filename="questions.txt")),
                     "TEXT_LIMIT", "TEXT_LIMIT"),
                ]
                for key, failure, code, recorded in cases:
                    with self.subTest(case=key):
                        imported = create_import(db, COURSE, EDITOR, f"failure-{key}", storage=storage,
                                                 question_text="Что такое ключ?")
                        job = claim_job(db, (IMPORT_JOB_TYPE,), 60)
                        with failure:
                            self.assertEqual(handle_import_job(db, job, storage), "failed")
                        self.assertEqual(read_import(db, UUID(imported["importId"]), EDITOR)["error"]["code"], code)
                        self.assertEqual(errors(db, job), [("import", recorded)])

                # A worker killed during parsing leaves the lease to expire. The fourth claim gives up.
                imported = create_import(db, COURSE, EDITOR, "failure-crash", storage=storage,
                                         question_text="Что такое ключ?")
                job = claim_job(db, (IMPORT_JOB_TYPE,), 60)
                db.execute("UPDATE jobs SET tries = 4 WHERE id = %s", (job.id,))
                self.assertEqual(handle_import_job(db, job, storage), "failed")
                view = read_import(db, UUID(imported["importId"]), EDITOR)
                self.assertEqual((view["status"], view["error"]["code"]), ("failed", "IMPORT_FAILED"))
                self.assertEqual(errors(db, job), [("import", "IMPORT_ATTEMPTS_EXHAUSTED")])
                self.assertFalse((storage / imported["importId"]).exists())

                # An OCR failure on a page with a text layer reaches the organizer as a warning.
                slides = Upload("slides.pdf", pdf_scan_with_footer(Image.new("RGB", (1000, 300), "white")))
                imported = create_import(db, COURSE, EDITOR, "ocr-warning", storage=storage,
                                         question_text="Что такое ключ?", materials=(slides,))
                job = claim_job(db, (IMPORT_JOB_TYPE,), 60)
                with patch("app.imports.documents.subprocess.run", side_effect=OSError("tesseract is missing")):
                    self.assertEqual(handle_import_job(db, job, storage), "done")
                view = read_import(db, UUID(imported["importId"]), EDITOR)
                self.assertEqual(view["status"], "review")
                self.assertIn("slides.pdf: не удалось распознать изображение на страницах 1. "
                              "Сохранён только текстовый слой. Проверьте эти страницы.", view["warnings"])

    def test_word_list_import_reaches_review_with_16_questions(self):
        with psycopg.connect(os.environ["BILET_TEST_DATABASE_URL"], autocommit=True) as db, TemporaryDirectory() as temp:
            storage = Path(temp) / "uploads"
            with db.transaction(force_rollback=True):
                imported = create_import(db, COURSE, EDITOR, "word-list", storage=storage,
                                         question_file=Upload("questions.docx", styled_word_questions()))
                job = claim_job(db, (IMPORT_JOB_TYPE,), 60)
                self.assertEqual(handle_import_job(db, job, storage), "done")
                view = read_import(db, UUID(imported["importId"]), EDITOR)
                self.assertEqual(view["status"], "review")
                self.assertEqual(len(view["questions"]), 16)
                self.assertEqual(view["questions"][0]["text"],
                                 "Вопрос 1? • Подпункт 1 к вопросу 1 • Подпункт 2 к вопросу 1 • Подпункт 3 к вопросу 1")

    def test_import_replay_review_role_checks_and_expiry(self):
        with psycopg.connect(os.environ["BILET_TEST_DATABASE_URL"], autocommit=True) as db, TemporaryDirectory() as temp:
            storage = Path(temp) / "uploads"
            with db.transaction(force_rollback=True):
                upload = Upload("notes.pdf", pdf_text())
                params = {"storage": storage, "question_text": "Что такое ключ?", "materials": (upload,)}
                ack = create_import(db, COURSE, EDITOR, "request-1", **params)
                self.assertEqual(ack, create_import(db, COURSE, EDITOR, "request-1", **params))
                with self.assertRaises(ImportProblem) as conflict:
                    create_import(db, COURSE, EDITOR, "request-1", storage=storage, question_text="Другой вопрос?")
                self.assertEqual(conflict.exception.code, "STATE_CONFLICT")
                with self.assertRaises(ImportProblem) as denied:
                    create_import(db, COURSE, STUDENT_MEMBER, "request-1", **params)
                self.assertEqual(denied.exception.code, "NOT_FOUND")
                import_id = UUID(ack["importId"])
                self.assertTrue((storage / str(import_id) / "0.upload").is_file())
                self.assertIsNone(read_import(db, import_id, STUDENT_MEMBER))
                job = claim_job(db, (IMPORT_JOB_TYPE,), 60)
                self.assertEqual(handle_import_job(db, job, storage), "done")
                self.assertIsNone(claim_job(db, (IMPORT_JOB_TYPE,), 60))
                self.assertEqual(read_import(db, import_id, EDITOR)["questions"],
                                 [{"ordinal": 1, "text": "Что такое ключ?"}])
                self.assertEqual(read_import(db, import_id, EDITOR)["status"], "review")
                self.assertFalse((storage / str(import_id)).exists())
                rows = db.execute("SELECT kind,pages FROM sources WHERE import_id = %s ORDER BY ordinal",
                                  (import_id,)).fetchall()
                self.assertEqual(rows[1], ("material", [{"locator": {"page": 1}, "text": "What is a primary key?"}]))
                self.assertEqual(ack, create_import(db, COURSE, EDITOR, "request-1", **params))

                bad = create_import(db, COURSE, EDITOR, "request-2", storage=storage,
                                    question_file=Upload("bad.pdf", b"%PDF-invalid"))
                self.assertEqual(handle_import_job(db, claim_job(db, (IMPORT_JOB_TYPE,), 60), storage), "failed")
                error = read_import(db, UUID(bad["importId"]), EDITOR)["error"]
                self.assertEqual((error["code"], error["filename"]), ("UNREADABLE_FILE", "bad.pdf"))
                self.assertFalse((storage / bad["importId"]).exists())

                total = create_import(db, COURSE, EDITOR, "request-3", storage=storage, question_text="Вопрос?",
                                      materials=(Upload("first.txt", b"x" * 110_000), Upload("second.txt", b"y" * 110_000)))
                self.assertEqual(handle_import_job(db, claim_job(db, (IMPORT_JOB_TYPE,), 60), storage), "failed")
                error = read_import(db, UUID(total["importId"]), EDITOR)["error"]
                self.assertEqual((error["code"], error["filename"]), ("TEXT_LIMIT", "second.txt"))

                analyzed = create_import(
                    db, COURSE, EDITOR, "request-4", storage=storage,
                    question_text="Заголовок\nЧто такое ключ?\nОпишите атомарность",
                )
                job = claim_job(db, (IMPORT_JOB_TYPE,), 60)
                self.assertEqual(handle_import_job(
                    db, job, storage, suggest=lambda _: '{"questions":["Что такое ключ?"]}', model="mock",
                ), "done")
                model, prompt = db.execute("SELECT model,prompt_version FROM imports WHERE id = %s",
                                           (UUID(analyzed["importId"]),)).fetchone()
                self.assertEqual((model, prompt), ("mock", "import-v1"))

                expired = UUID(create_import(db, COURSE, EDITOR, "request-5", **params)["importId"])
                db.execute("UPDATE imports SET uploads_expire_at = clock_timestamp() WHERE id = %s", (expired,))
                expire_uploads(db, storage)
                self.assertEqual(read_import(db, expired, EDITOR)["error"]["code"], "UPLOAD_EXPIRED")
                self.assertFalse((storage / str(expired)).exists())
