"""Render a cited manuscript as Word fields that Zotero can edit or refresh."""
from __future__ import annotations

import json
from pathlib import Path
import re
import uuid

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.opc.packuri import PackURI
from docx.opc.part import Part
from lxml import etree

from ..domain.enums import IntegrityFlag, MetadataVerificationStatus as Verification, ScreeningDecision
from ..integrations.zotero_citations import find_item_uris
from ..storage.database import normalize_doi
from .library import csl_item

GROUP = re.compile(r"\[\s*@([^\[\]\n]*)\]")
ENTRY = re.compile(r"@([\w.-]+)(?:\s*,\s*(?:p\.|pp\.|tr\.)\s*([\d]+(?:[-–][\d]+)?))?")
CP = "http://schemas.openxmlformats.org/officeDocument/2006/custom-properties"
VT = "http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"


def _prefs(doc):
    prefs = etree.Element("data", {"data-version": "3", "zotero-version": "7.0"})
    etree.SubElement(prefs, "session", id=uuid.uuid4().hex)
    etree.SubElement(prefs, "style", id="http://www.zotero.org/styles/vancouver",
                     hasBibliography="1", bibliographyStyleHasBeenSet="0")
    options = etree.SubElement(prefs, "prefs")
    for name, value in (("fieldType", "Field"), ("noteType", "0"), ("storeReferences", "true")):
        etree.SubElement(options, "pref", name=name, value=value)
    value = etree.tostring(prefs, encoding="unicode")
    props = etree.Element(f"{{{CP}}}Properties", nsmap={None: CP, "vt": VT})
    for n, offset in enumerate(range(0, len(value), 250), 1):
        prop = etree.SubElement(props, f"{{{CP}}}property", name=f"ZOTERO_PREF_{n}", pid=str(n + 1),
                                fmtid="{D5CDD505-2E9C-101B-9397-08002B2CF9AE}")
        etree.SubElement(prop, f"{{{VT}}}lpwstr").text = value[offset:offset + 250]
    package = doc.part.package
    part = Part(PackURI("/docProps/custom.xml"),
                "application/vnd.openxmlformats-officedocument.custom-properties+xml",
                etree.tostring(props, encoding="UTF-8", xml_declaration=True), package)
    package.relate_to(part, "http://schemas.openxmlformats.org/officeDocument/2006/relationships/custom-properties")


def _field(paragraph, command, display):
    def marker(kind):
        char = OxmlElement("w:fldChar")
        char.set(qn("w:fldCharType"), kind)
        paragraph.add_run()._r.append(char)
    marker("begin")
    # Word splits long instruction text into runs. This matters for long author lists.
    for i in range(0, len(command), 220):
        text = OxmlElement("w:instrText")
        text.set(qn("xml:space"), "preserve")
        text.text = command[i:i + 220]
        paragraph.add_run()._r.append(text)
    marker("separate")
    paragraph.add_run(display)
    marker("end")


def render_word(ws, source: Path, *, zotero_data: Path | None = None, bibliography: Path | None = None):
    text = source.read_text(encoding="utf-8-sig")
    papers = {p.paper_id: p for p in ws.list_papers()}
    records = {key: csl_item(p) for key, p in papers.items()}
    if bibliography:
        seen = set()
        for item in json.loads(bibliography.read_text(encoding="utf-8-sig")):
            key = item["id"]
            if key in seen or key not in records or not item.get("title"):
                raise ValueError(f"Mã nguồn không hợp lệ hoặc trùng trong CSL JSON: {key}")
            if normalize_doi(item.get("DOI")) != normalize_doi(papers[key].doi):
                raise ValueError(f"DOI không khớp hồ sơ của {key}. Cần đối chiếu nguồn.")
            seen.add(key)
            records[key] = item
    dois = {normalize_doi(p.doi) for p in papers.values() if p.doi}
    links = find_item_uris(zotero_data, dois) if zotero_data else {}
    doc = Document()
    doc.core_properties.author = "MedLit"
    _prefs(doc)
    cited = {}
    embedded = set()
    for line in text.splitlines():
        if not line.strip():
            continue
        heading = re.match(r"^(#{1,6})\s+", line)
        paragraph = doc.add_heading(level=len(heading[1])) if heading else doc.add_paragraph()
        line = line[heading.end():] if heading else line
        offset = 0
        if re.search(r"\[\s*@", GROUP.sub("", line)):
            raise ValueError("Thiếu dấu đóng cho nhóm trích dẫn.")
        for group in GROUP.finditer(line):
            paragraph.add_run(line[offset:group.start()])
            items, labels = [], []
            for token in ("@" + group[1]).split(";"):
                match = ENTRY.fullmatch(token.strip())
                if not match or match[1] not in papers:
                    raise ValueError(f"Trích dẫn chưa khớp thư viện: {token}")
                key, locator = match.groups()
                paper = papers[key]
                if (paper.screening_decision != ScreeningDecision.INCLUDED
                        or paper.metadata_verification_status not in {Verification.VERIFIED_ACADEMIC, Verification.MANUALLY_VERIFIED_LOCAL}
                        or {IntegrityFlag.RETRACTED, IntegrityFlag.EXPRESSION_OF_CONCERN}.intersection(paper.integrity_flags)):
                    raise ValueError(f"Bài {key} cần duyệt lại trước khi trích dẫn.")
                doi = normalize_doi(paper.doi)
                uri = links.get(doi)
                if not uri:
                    embedded.add(key)
                    uri = f"https://doi.org/{doi}" if doi else f"urn:medlit:{ws.workspace_uuid}:{key}"
                number = cited.setdefault(key, len(cited) + 1)
                item = {"id": key, "uris": [uri], "itemData": records[key]}
                if locator:
                    item.update(label="page", locator=locator)
                items.append(item)
                labels.append(str(number) + (f", tr. {locator}" if locator else ""))
            visible = "[" + "; ".join(labels) + "]"
            payload = {"citationID": uuid.uuid4().hex[:12], "citationItems": items,
                       "properties": {"plainCitation": visible, "formattedCitation": visible, "noteIndex": 0},
                       "schema": "https://github.com/citation-style-language/schema/raw/master/csl-citation.json"}
            _field(paragraph, " ADDIN ZOTERO_ITEM CSL_CITATION " + json.dumps(payload, ensure_ascii=False) + " ", visible)
            offset = group.end()
        paragraph.add_run(line[offset:])
    if not cited:
        raise ValueError("Bản viết cần có ít nhất một trích dẫn dạng [@paper_id].")
    doc.add_heading("Tài liệu tham khảo", level=1)
    refs = []
    for key, n in cited.items():
        item = records[key]
        names = [a.get("literal") or " ".join(filter(None, (a.get("family"), a.get("given"))))
                 for a in item.get("author", [])]
        authors = ", ".join(names[:6]) + (", et al" if len(names) > 6 else "")
        date = (item.get("issued", {}).get("date-parts") or [[]])[0]
        publication = str(date[0]) if date else ""
        if item.get("volume"):
            publication += (";" if publication else "") + str(item["volume"])
        if item.get("issue"):
            publication += f'({item["issue"]})'
        if item.get("page") or item.get("number"):
            publication += ":" + str(item.get("page") or item["number"])
        details = [authors, item["title"], item.get("container-title"), publication,
                   "doi: " + item["DOI"] if item.get("DOI") else ""]
        refs.append(f"{n}. " + ". ".join(str(s).rstrip(".") for s in details if s) + ".")
    _field(doc.add_paragraph(), ' ADDIN ZOTERO_BIBL {"uncited":[],"omitted":[],"custom":[]} CSL_BIBLIOGRAPHY ', "\n".join(refs))
    folder = ws.workspace_dir / "reports"
    folder.mkdir(exist_ok=True)
    target = folder / f"{source.stem}-{uuid.uuid4().hex[:8]}.docx"
    temp = target.with_suffix(".tmp")
    try:
        doc.save(temp)
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)
    return {"docx": str(target), "cited": len(cited), "linked": len(cited) - len(embedded),
            "embedded": sorted(embedded)}


def source_from_report(report: dict) -> str:
    lines = ["# " + report["question"], ""]
    notes = report["citations"]
    for section in report["sections"]:
        lines.extend(["## " + section["heading"], ""])
        for point in section["points"]:
            keys, locators = [], []
            for n in point["sources"]:
                note = notes[n - 1]
                page = re.fullmatch(r"Trang PDF (\d+)", note["locator"])
                key = "@" + note["paper_id"] + (f", p. {page[1]}" if page else "")
                if key not in keys:
                    keys.append(key)
                if note["locator"] not in locators:
                    locators.append(note["locator"])
            lines.extend([point["text"] + " [" + "; ".join(keys) + "] (" + ", ".join(locators) + ")", ""])
    return "\n".join(lines)

