"""BibTeX (.bib) and RIS (.ris) bibliography exporters for Zotero, EndNote, Word, and LaTeX."""

from __future__ import annotations

from typing import TYPE_CHECKING
from .zotero_rdf import write_collection
from .library import write_generated, write_csl, write_endnote
import re
from pathlib import Path

from ..domain.enums import ScreeningDecision
from ..domain.models import PaperRecord
if TYPE_CHECKING:
    from ..storage.database import MedLitWorkspace


def _bibtex_key(paper: PaperRecord, used: set[str]) -> str:
    first_author = next((a.strip() for a in paper.authors if a.strip()), "anon")
    surname = re.sub(r"[^a-zA-Z]", "", first_author.partition(",")[0]).lower() or "anon"
    yr = str(paper.year or "nd")
    title_words = [w for w in re.findall(r"[a-zA-Z]{4,}", paper.title.lower()) if w not in {"with", "from", "that", "this"}]
    word = title_words[0] if title_words else "paper"
    base = f"{surname}{yr}{word}"
    key = base
    suffix = 2
    while key in used:
        key = f"{base}_{suffix}"
        suffix += 1
    used.add(key)
    return key


def _escape_bib(text: str) -> str:
    return text.replace("{", "\\{").replace("}", "\\}").replace("\n", " ").strip()


def export_bibtex_and_ris(
    ws: MedLitWorkspace,
    *,
    include_excluded: bool = False,
    project_library: bool = False,
) -> dict[str, str | int]:
    out_dir = ws.workspace_dir / ("library" if project_library else "outputs")
    out_dir.mkdir(parents=True, exist_ok=True)
    papers = [
        p
        for p in ws.list_papers()
        if include_excluded or p.screening_decision != ScreeningDecision.EXCLUDED
    ]

    bib_lines: list[str] = []
    ris_lines: list[str] = []
    used_keys: set[str] = set()

    for p in papers:
        key = p.paper_id if project_library else _bibtex_key(p, used_keys)
        authors_bib = " and ".join(p.authors) if p.authors else "Unknown"
        bib_fields = [
            f"  title = {{{_escape_bib(p.title)}}}",
            f"  author = {{{_escape_bib(authors_bib)}}}",
        ]
        if p.journal:
            bib_fields.append(f"  journal = {{{_escape_bib(p.journal)}}}")
        if p.year:
            bib_fields.append(f"  year = {{{p.year}}}")
        for field, value in (("volume", p.volume), ("number", p.issue), ("pages", p.pages), ("eid", p.article_number)):
            if value:
                bib_fields.append(f"  {field} = {{{_escape_bib(value)}}}")
        if p.doi:
            bib_fields.append(f"  doi = {{{p.doi}}}")
        if p.pmid:
            bib_fields.append(f"  pmid = {{{p.pmid}}}")
        if p.publisher_url:
            bib_fields.append(f"  url = {{{p.publisher_url}}}")
        bib_fields.append(
            f"  note = {{MedLit Priority: {p.effective_priority.value}; Access: {p.evidence_access_level.value}}}"
        )
        bib_lines.append(f"@article{{{key},\n" + ",\n".join(bib_fields) + "\n}\n")

        ris_lines.extend(["TY  - JOUR", f"ID  - {p.paper_id}"])
        for tag, value in (("VL", p.volume), ("IS", p.issue), ("C7", p.article_number)):
            if value:
                ris_lines.append(f"{tag}  - {value}")
        if p.pages:
            page_range = re.split(r"[-–—]", p.pages, maxsplit=1)
            ris_lines.append(f"SP  - {page_range[0]}")
            if len(page_range) > 1:
                ris_lines.append(f"EP  - {page_range[1]}")
        ris_lines.append(f"TI  - {p.title}")
        for au in p.authors:
            ris_lines.append(f"AU  - {au}")
        if p.year:
            ris_lines.append(f"PY  - {p.year}")
        if p.journal:
            ris_lines.append(f"JO  - {p.journal}")
        if p.doi:
            ris_lines.append(f"DO  - {p.doi}")
        if p.pmid:
            ris_lines.append(f"AN  - {p.pmid}")
        if p.publisher_url:
            ris_lines.append(f"UR  - {p.publisher_url}")
        if p.abstract:
            ris_lines.append(f"AB  - {' '.join(p.abstract.split())}")
        ris_lines.append(f"N1  - MedLit Priority={p.effective_priority.value}; Access={p.evidence_access_level.value}")
        ris_lines.append("ER  - \n")

    bib_path = out_dir / "references.bib"
    ris_path = out_dir / "references.ris"
    write_generated(bib_path, "\n".join(bib_lines))
    write_generated(ris_path, "\n".join(ris_lines))
    if project_library:
        write_collection(out_dir / "zotero.rdf", ws.get_meta("title", ws.slug), papers)
        write_csl(out_dir / "references.json", papers)
        write_endnote(ws, out_dir / "endnote.xml", papers)
    return {"bib_path": str(bib_path), "ris_path": str(ris_path), "count": len(papers)}
