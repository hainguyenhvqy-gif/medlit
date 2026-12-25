"""Portable library metadata. The MedLit paper ID stays stable across exports."""
from __future__ import annotations

import json
import os
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path


def write_generated(path: Path, content: str) -> None:
    data = content.encode("utf-8")
    if path.is_file() and path.read_bytes() == data:
        return
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temp.write_bytes(data)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def csl_item(paper) -> dict:
    item = {"id": paper.paper_id, "type": "article-journal", "title": paper.title}
    for name, value in (("container-title", paper.journal), ("DOI", paper.doi), ("PMID", paper.pmid),
                        ("URL", paper.publisher_url), ("volume", paper.volume), ("issue", paper.issue),
                        ("page", paper.pages), ("number", paper.article_number)):
        if value:
            item[name] = value
    if paper.year:
        item["issued"] = {"date-parts": [[paper.year]]}
    authors = []
    for author in paper.authors:
        family, comma, given = author.partition(",")
        if family.strip():
            # A legacy/collective name without structured parts is kept as supplied.
            authors.append({"family": family.strip(), "given": given.strip()} if comma else {"literal": family.strip()})
    if authors:
        item["author"] = authors
    return item


def write_csl(path: Path, papers) -> None:
    write_generated(path, json.dumps([csl_item(p) for p in papers], indent=2, ensure_ascii=False) + "\n")


def write_endnote(ws, path: Path, papers) -> None:
    from ..domain.enums import AssetRole

    records = ET.Element("records")
    pdfs = {}
    for asset in ws.list_assets():
        if asset.asset_role == AssetRole.PRIMARY_FULLTEXT_PDF:
            file = ws.vault.resolve_relative(asset.relative_path)
            if ws.vault.is_asset_location(file) and file.is_file():
                pdfs.setdefault(asset.paper_id, []).append(file.as_uri())
    for p in papers:
        record = ET.SubElement(records, "record")
        ET.SubElement(record, "ref-type", name="Journal Article").text = "17"
        authors = ET.SubElement(ET.SubElement(record, "contributors"), "authors")
        for name in p.authors:
            ET.SubElement(authors, "author").text = name
        titles = ET.SubElement(record, "titles")
        ET.SubElement(titles, "title").text = p.title
        if p.journal:
            ET.SubElement(titles, "secondary-title").text = p.journal
            ET.SubElement(ET.SubElement(record, "periodical"), "full-title").text = p.journal
        for tag, value in (("volume", p.volume), ("number", p.issue), ("pages", p.pages or p.article_number),
                           ("electronic-resource-num", p.doi), ("accession-num", p.pmid), ("label", p.paper_id)):
            if value:
                ET.SubElement(record, tag).text = str(value)
        if p.year:
            ET.SubElement(ET.SubElement(record, "dates"), "year").text = str(p.year)
        urls = ET.SubElement(record, "urls")
        if p.publisher_url:
            ET.SubElement(ET.SubElement(urls, "related-urls"), "url").text = p.publisher_url
        if p.paper_id in pdfs:
            group = ET.SubElement(urls, "pdf-urls")
            for uri in pdfs[p.paper_id]:
                ET.SubElement(group, "url").text = uri
    root = ET.Element("xml")
    root.append(records)
    ET.indent(root)
    write_generated(path, ET.tostring(root, encoding="unicode", xml_declaration=True))
