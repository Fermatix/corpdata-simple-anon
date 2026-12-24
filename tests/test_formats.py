import json
import zipfile
from xml.etree import ElementTree as ET

import pytest
from tools.bundles import open_data

from corpdata_simple_anon.runner import run


def test_docx_split_runs_header_metadata_and_namespaces(tmp_path, provider):
    source = tmp_path / "sample.docx"
    word_xml = b"""<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"
        xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml" mc:Ignorable="w14">
        <w:body><w:p><w:r><w:t>John </w:t></w:r><w:r><w:t>Smith</w:t></w:r></w:p></w:body></w:document>"""
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("word/document.xml", word_xml)
        archive.writestr("word/header1.xml", "<root><p><t>Email: john@example.test</t></p></root>")
        archive.writestr("docProps/core.xml", "<root><creator>John Smith</creator></root>")
        archive.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        )
    manifest = run(source, tmp_path / "out", tmp_path / "state", provider, progress=lambda _: None)
    assert manifest["status"] == "complete"
    with open_data(tmp_path / "out") as outer:
        import io

        with zipfile.ZipFile(io.BytesIO(outer.read("sample.docx"))) as inner:
            document = inner.read("word/document.xml")
            assert b"PERSON_NAME_" in document
            assert b"Smith" not in document
            assert b"xmlns:w14=" in document
            for name in inner.namelist():
                value = inner.read(name)
                assert b"john@example.test" not in value
                assert b"John Smith" not in value
                ET.fromstring(value)


def test_xlsx_numeric_phone_is_text_after_masking(tmp_path, provider):
    source = tmp_path / "sample.xlsx"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet xmlns="urn:test"><sheetData><row><c r="A1"><v>89991234567</v></c></row></sheetData></worksheet>',
        )
    manifest = run(source, tmp_path / "out", tmp_path / "state", provider, progress=lambda _: None)
    assert manifest["status"] == "complete"
    with open_data(tmp_path / "out") as outer:
        import io

        with zipfile.ZipFile(io.BytesIO(outer.read("sample.xlsx"))) as inner:
            xml = inner.read("xl/worksheets/sheet1.xml")
            assert b"89991234567" not in xml
            assert b"inlineStr" in xml
            assert b"PHONE_REDACTED" in xml


def test_embedded_image_is_marked_partial(tmp_path, provider):
    source = tmp_path / "sample.docx"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("word/document.xml", "<root><p><t>John Smith</t></p></root>")
        archive.writestr("word/media/image.png", b"image")
    manifest = run(source, tmp_path / "out", tmp_path / "state", provider, progress=lambda _: None)
    assert manifest["status"] == "partial"
    assert manifest["files_need_review"] == 1


def test_large_json_is_excluded_but_jsonl_streams(tmp_path, provider, monkeypatch):
    import corpdata_simple_anon.formats as formats

    monkeypatch.setattr(formats, "JSON_LIMIT", 100)
    root = tmp_path / "input"
    root.mkdir()
    row = {"text": "John Smith", "email": "john@example.test", "padding": "x" * 100}
    (root / "big.json").write_text(json.dumps([row] * 100))
    (root / "stream.jsonl").write_text((json.dumps(row) + "\n") * 1000)
    manifest = run(root, tmp_path / "out", tmp_path / "state", provider, progress=lambda _: None)
    assert manifest["status"] == "partial"
    assert manifest["files_processed"] == 1
    with open_data(tmp_path / "out") as archive:
        rows = archive.read("stream.jsonl").splitlines()
        assert len(rows) == 1000
        assert all(json.loads(row)["email"] == "EMAIL_REDACTED" for row in rows)


def test_pdf_redaction_rewrites_original_and_metadata(tmp_path, provider):
    pymupdf = pytest.importorskip("pymupdf")
    source = tmp_path / "sample.pdf"
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text((72, 72), "John Smith john@example.test +7 (999) 123-45-67", fontsize=12)
        document.set_metadata({"author": "John Smith"})
        document.embfile_add("secret.txt", b"source-secret")
        document.save(source)
    manifest = run(source, tmp_path / "out", tmp_path / "state", provider, progress=lambda _: None)
    assert manifest["status"] == "complete"
    with open_data(tmp_path / "out") as outer:
        with pymupdf.open(stream=outer.read("sample.pdf"), filetype="pdf") as document:
            text = "".join(page.get_text() for page in document)
            assert "John" not in text
            assert "Smith" not in text
            assert "john@example.test" not in text
            assert "123-45-67" not in text
            assert not document.metadata["author"]
            assert not document.embfile_names()


def test_scan_is_excluded(tmp_path, provider):
    pymupdf = pytest.importorskip("pymupdf")
    source = tmp_path / "scan.pdf"
    with pymupdf.open() as document:
        document.new_page()
        document.save(source)
    manifest = run(source, tmp_path / "out", tmp_path / "state", provider, progress=lambda _: None)
    assert manifest["files_excluded"] == 1
    assert manifest["status"] == "partial"


def test_odt_name_split_between_paragraph_and_span(tmp_path, provider):
    source = tmp_path / "sample.odt"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        archive.writestr(
            "content.xml",
            '<root xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"><text:p>John <text:span>Smith</text:span> test</text:p></root>',
        )
    manifest = run(source, tmp_path / "out", tmp_path / "state", provider, progress=lambda _: None)
    assert manifest["status"] == "complete"
    with open_data(tmp_path / "out") as outer:
        import io

        with zipfile.ZipFile(io.BytesIO(outer.read("sample.odt"))) as inner:
            xml = inner.read("content.xml")
            assert b"PERSON_NAME_" in xml
            assert b"John" not in xml and b"Smith" not in xml


def test_html_encoded_email_and_literal_angle_brackets(tmp_path, provider):
    source = tmp_path / "sample.html"
    source.write_text(
        "<!doctype html><p>john&#64;example.test &lt;example&gt;</p><script>const x = 1 < 2;</script>"
    )
    manifest = run(source, tmp_path / "out", tmp_path / "state", provider, progress=lambda _: None)
    assert manifest["status"] == "complete"
    with open_data(tmp_path / "out") as outer:
        html = outer.read("sample.html").decode()
        assert "EMAIL_REDACTED" in html
        assert "john" not in html
        assert "&lt;example&gt;" in html
        assert "1 < 2" in html
