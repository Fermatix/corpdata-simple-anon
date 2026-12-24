from __future__ import annotations

import csv
import html
import io
import json
import re
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree as ET

from .entities import Unsupported

TEXT_SUFFIXES = {
    ".txt",
    ".md",
    ".rst",
    ".log",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".diff",
    ".patch",
    ".sql",
}
OFFICE_SUFFIXES = {".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp"}
STREAM_SUFFIXES = TEXT_SUFFIXES | {".jsonl", ".ndjson", ".csv", ".tsv", ".html", ".htm"}
SUPPORTED_SUFFIXES = STREAM_SUFFIXES | OFFICE_SUFFIXES | {".json", ".pdf", ".xml", ".svg"}
JSON_LIMIT = 64 * 1024 * 1024
RECORD_LIMIT = 8 * 1024 * 1024
OFFICE_PART_LIMIT = 32 * 1024 * 1024


def encoding_for(path: Path) -> str:
    with path.open("rb") as stream:
        sample = stream.read(65536)
    if sample.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    if b"\x00" in sample:
        raise Unsupported("binary_text")
    try:

        import codecs

        codecs.getincrementaldecoder("utf-8-sig")().decode(sample, final=False)
        return "utf-8-sig"
    except UnicodeDecodeError:
        if b"\x00" in sample:
            raise Unsupported("binary_text") from None
        return "cp1251"


def read_json(path: Path):
    if path.stat().st_size > JSON_LIMIT:
        raise Unsupported("json_over_64mb_convert_to_jsonl")
    with path.open(encoding=encoding_for(path)) as stream:
        return json.load(stream)


def jsonl_rows(path: Path):
    with path.open(encoding=encoding_for(path)) as stream:
        while True:
            line = stream.readline(RECORD_LIMIT + 1)
            if not line:
                break
            if len(line) > RECORD_LIMIT:
                raise Unsupported("record_over_8m_chars")
            if line.strip():
                yield json.loads(line)


def visit_records(path: Path, callback):
    suffix = path.suffix.lower()
    if suffix == ".json":
        callback(read_json(path))
    elif suffix in {".jsonl", ".ndjson"}:
        for row in jsonl_rows(path):
            callback(row)
    elif suffix in {".csv", ".tsv"}:
        csv.field_size_limit(RECORD_LIMIT)
        with path.open(encoding=encoding_for(path), newline="") as stream:
            for row in csv.DictReader(stream, dialect=csv_dialect(path)):
                callback(row)


def csv_dialect(path: Path):
    if path.suffix.lower() == ".tsv":
        return csv.excel_tab
    with path.open(encoding=encoding_for(path), newline="") as stream:
        sample = stream.read(65536)
    try:
        return csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        return csv.excel


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _office_xml(data: bytes, text):
    if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise Unsupported("xml_entities")

    namespaces = []
    for _, pair in ET.iterparse(io.BytesIO(data), events=("start-ns",)):
        prefix, uri = pair
        if not re.fullmatch(r"ns\d+", prefix):
            ET.register_namespace(prefix, uri)
        namespaces.append(pair)
    root = ET.fromstring(data)
    processed = set()
    for container in root.iter():
        if _local(container.tag) not in {"p", "si", "is"}:
            continue
        if container.tag.startswith("{urn:oasis:names:tc:opendocument:xmlns:text:"):
            slots = []

            def collect(node):
                if node.text and (id(node), "text") not in processed:
                    slots.append((node, "text"))
                for child in node:
                    collect(child)
                    if child.tail and (id(child), "tail") not in processed:
                        slots.append((child, "tail"))

            collect(container)
            if slots:
                original = "".join(getattr(node, slot) for node, slot in slots)
                replaced = text(original)
                if original != replaced:
                    for index, (node, slot) in enumerate(slots):
                        setattr(node, slot, replaced if index == 0 else "")
                processed.update((id(node), slot) for node, slot in slots)
            continue
        nodes = [
            node
            for node in container.iter()
            if _local(node.tag) in {"t", "span"}
            and node.text
            and not list(node)
            and (id(node), "text") not in processed
        ]
        if nodes:
            original = "".join(node.text for node in nodes)
            replaced = text(original)
            if original != replaced:
                nodes[0].text = replaced
                nodes[0].set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
                for node in nodes[1:]:
                    node.text = ""
            processed.update((id(node), "text") for node in nodes)
    for node in root.iter():
        if node.text and (id(node), "text") not in processed:
            node.text = text(node.text)
        if node.tail and node.tail.strip() and (id(node), "tail") not in processed:
            node.tail = text(node.tail)
        for key, value in list(node.attrib.items()):
            if _local(key) not in {"id", "type", "Id", "Type", "Ignorable"}:
                node.set(key, text(value))

    for cell in root.iter():
        if _local(cell.tag) != "c" or cell.get("t") in {"s", "b", "inlineStr", "e"}:
            continue
        value = next((child for child in cell if _local(child.tag) == "v"), None)
        if (
            value is not None
            and value.text
            and not re.fullmatch(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", value.text)
        ):
            namespace = cell.tag.rsplit("}", 1)[0] + "}" if "}" in cell.tag else ""
            cell.remove(value)
            for formula in list(cell):
                if _local(formula.tag) == "f":
                    cell.remove(formula)
            cell.set("t", "inlineStr")
            ET.SubElement(ET.SubElement(cell, namespace + "is"), namespace + "t").text = value.text
    result = ET.tostring(root, encoding="utf-8", xml_declaration=True)

    opening_end = result.index(b">", result.index(b"?>") + 2)
    declarations = b"".join(
        f' xmlns:{prefix}="{uri}"'.encode()
        for prefix, uri in dict(namespaces).items()
        if prefix and b"xmlns:" + prefix.encode() + b"=" not in result[:opening_end]
    )
    position = opening_end - 1 if result[opening_end - 1 : opening_end] == b"/" else opening_end
    return result[:position] + declarations + result[position:]


def office_file(path: Path, output: Path | None, text) -> list[str]:
    notes = []
    with zipfile.ZipFile(path) as source:
        if len(source.infolist()) > 10000:
            raise Unsupported("office_too_many_parts")
        if sum(info.file_size for info in source.infolist()) > 512 * 1024 * 1024:
            raise Unsupported("office_expanded_over_512mb")
        target = zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) if output else None
        names = set()
        try:
            for info in source.infolist():
                name = info.filename
                new_name = text(name)
                if new_name in names:
                    raise Unsupported("office_colliding_part_names")
                names.add(new_name)
                if info.flag_bits & 1:
                    raise Unsupported("encrypted_office")
                if name.endswith((".xml", ".rels")):
                    if info.file_size > OFFICE_PART_LIMIT:
                        raise Unsupported("office_xml_over_32mb")
                    data = _office_xml(source.read(info), text)
                    if target:
                        target.writestr(new_name, data)
                else:
                    if "/media/" in name or name.startswith("Pictures/"):
                        notes.append("embedded_images_not_ocr_checked")
                    if "/embeddings/" in name or name.endswith((".bin", ".vbaProject")):
                        raise Unsupported("office_embedded_binary")
                    if target:
                        with source.open(info) as inp, target.open(new_name, "w", force_zip64=True) as out:
                            while block := inp.read(1024 * 1024):
                                out.write(block)
        finally:
            if target:
                target.close()
    return sorted(set(notes))


class CleanHTML(HTMLParser):
    def __init__(self, text, output):
        super().__init__(convert_charrefs=True)
        self.text, self.output = text, output
        self.raw_tag = None

    def emit(self, value):
        if self.output:
            self.output.write(value)

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.raw_tag = tag
        self.emit(
            "<"
            + tag
            + "".join(
                " " + key + ("" if value is None else '="' + html.escape(self.text(value), quote=True) + '"')
                for key, value in attrs
            )
            + ">"
        )

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        self.emit("</" + tag + ">")
        if tag == self.raw_tag:
            self.raw_tag = None

    def handle_data(self, data):
        value = self.text(data)
        self.emit(value if self.raw_tag else html.escape(value, quote=False))

    def handle_comment(self, data):
        self.emit("<!--" + self.text(data) + "-->")

    def handle_decl(self, decl):
        self.emit("<!" + decl + ">")

    def handle_entityref(self, name):
        self.handle_data(html.unescape("&" + name + ";"))

    def handle_charref(self, name):
        self.handle_data(html.unescape("&#" + name + ";"))


def pdf_file(path: Path, output: Path | None, text, spans) -> list[str]:
    try:
        import pymupdf
    except ImportError:
        raise Unsupported("pdf_extra_not_installed") from None
    notes = []
    with pymupdf.open(path) as document:
        if document.needs_pass:
            raise Unsupported("encrypted_pdf")
        for page in document:
            original = page.get_text()
            if not original.strip():
                raise Unsupported("pdf_without_text_layer")
            if len(original) > RECORD_LIMIT:
                raise Unsupported("pdf_page_too_large")
            if page.get_images():
                notes.append("embedded_images_not_ocr_checked")
            if output is None:
                text(original)
                continue
            for start, end, token, _ in spans(original):
                rects = page.search_for(original[start:end])
                if not rects:
                    raise Unsupported("pdf_identifier_not_locatable")
                for index, rect in enumerate(rects):
                    page.add_redact_annot(rect, text=token if index == 0 else "", fontsize=6, fill=(1, 1, 1))
            page.apply_redactions()
            for annotation in list(page.annots() or []):
                page.delete_annot(annotation)
            for link in page.get_links():
                page.delete_link(link)
        if output:

            for name in document.embfile_names():
                document.embfile_del(name)
            document.set_metadata({})
            document.del_xml_metadata()
            document.set_toc([])
            document.save(output, garbage=4, deflate=True, clean=True)
    return sorted(set(notes))


def transform_file(path: Path, output: Path | None, text, record, spans=None) -> list[str]:
    suffix = path.suffix.lower()
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
    if suffix in OFFICE_SUFFIXES:
        return office_file(path, output, text)
    if suffix == ".pdf":
        try:
            return pdf_file(path, output, text, spans)
        except (RuntimeError, ValueError):
            raise Unsupported("invalid_pdf") from None
    if suffix in {".xml", ".svg"}:
        if path.stat().st_size > OFFICE_PART_LIMIT:
            raise Unsupported("xml_over_32mb")
        result = _office_xml(path.read_bytes(), text)
        if output:
            output.write_bytes(result)
        return []
    if suffix in {".html", ".htm"}:
        out = output.open("w", encoding="utf-8") if output else None
        try:
            parser = CleanHTML(text, out)
            with path.open(encoding=encoding_for(path)) as inp:
                while block := inp.read(65536):
                    parser.feed(block)
            parser.close()
        finally:
            if out:
                out.close()
        return []
    if suffix == ".json":
        result = record(read_json(path))
        if output:
            with output.open("w", encoding="utf-8") as out:
                json.dump(result, out, ensure_ascii=False, indent=2)
                out.write("\n")
        return []
    if suffix in {".jsonl", ".ndjson"}:
        out = output.open("w", encoding="utf-8") if output else None
        try:
            for row in jsonl_rows(path):
                result = record(row)
                if out:
                    out.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
        finally:
            if out:
                out.close()
        return []
    if suffix in {".csv", ".tsv"}:
        csv.field_size_limit(RECORD_LIMIT)
        out = output.open("w", encoding="utf-8", newline="") if output else None
        try:
            with path.open(encoding=encoding_for(path), newline="") as inp:
                dialect = csv_dialect(path)
                reader = csv.reader(inp, dialect=dialect)
                header = next(reader, [])
                if len(set(header)) != len(header):
                    raise Unsupported("duplicate_csv_columns")
                writer = csv.writer(out, dialect=dialect) if out else None
                new_header = [text(value) for value in header]
                if len(set(new_header)) != len(new_header):
                    raise Unsupported("colliding_csv_columns")
                if writer:
                    writer.writerow(new_header)
                for row in reader:
                    if len(row) != len(header):
                        raise Unsupported("inconsistent_csv_columns")
                    result = record(dict(zip(header, row)))
                    if writer:
                        writer.writerow(result.values())
        finally:
            if out:
                out.close()
        return []
    if suffix in TEXT_SUFFIXES:
        out = output.open("w", encoding="utf-8", newline="") if output else None
        try:
            with path.open(encoding=encoding_for(path), newline="") as inp:

                tail = ""
                while block := inp.read(65536):
                    value = tail + block
                    boundary = value.rfind("\n", 0, max(0, len(value) - 1024))
                    if boundary < 0:
                        boundary = max(0, len(value) - 1024)

                        while boundary > 0 and not value[boundary - 1].isspace():
                            boundary -= 1
                        if boundary == 0 and len(value) > RECORD_LIMIT:
                            raise Unsupported("text_without_boundaries_over_8m_chars")
                    # Never send the unfinished suffix to a provider. Buffer a full
                    # line when it contains a credential assignment or header.
                    if boundary and value[boundary] != "\n" and (":" in value or "=" in value):
                        boundary = 0
                    if boundary and spans:
                        for start, end, _, _ in spans(value):
                            if start < boundary < end:
                                boundary = start
                    if not boundary and len(value) > RECORD_LIMIT:
                        raise Unsupported('text_without_safe_boundary_over_8m_chars')
                    if boundary:
                        replaced = text(value[:boundary])
                        if out:
                            out.write(replaced)
                    tail = value[boundary:]
                replaced = text(tail)
                if out:
                    out.write(replaced)
        finally:
            if out:
                out.close()
        return []
    raise Unsupported("unsupported_format")


FILE_ERRORS = (
    Unsupported,
    UnicodeError,
    json.JSONDecodeError,
    csv.Error,
    ET.ParseError,
    zipfile.BadZipFile,
    RecursionError,
)
