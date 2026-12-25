"""Deterministic paper deduplication, preprint-published linking, and cohort-overlap clustering."""

from __future__ import annotations

from difflib import SequenceMatcher
import hashlib
import re
import uuid

from ..domain.enums import (
    EvidenceAccessLevel,
    IntegrityFlag,
    MetadataVerificationStatus,
)
from ..domain.models import PaperProvenance, PaperRecord
from ..storage.database import MedLitWorkspace, normalize_doi, normalize_title_key
from .report_importer import RawCandidateReference


PREPRINT_VENUES = ("medrxiv", "biorxiv", "arxiv", "research square", "ssrn", "preprints.org", "preprint")
TRIAL_ID_PATTERN = re.compile(
    r"\b(NCT\d{8}|ISRCTN\d{8}|ChiCTR[-A-Z0-9]+|UMIN\d{6,9}|jRCT\w+|EudraCT\s*\d{4}-\d{6}-\d{2})\b",
    re.IGNORECASE,
)
YEAR_SPAN_PATTERN = re.compile(r"\b(20\d\d)\s*(?:[-–—]|to|and|through)\s*(20\d\d)\b", re.IGNORECASE)


def _first_author_surname(authors: list[str]) -> str:
    if not authors:
        return ""
    first = authors[0].strip()
    if "," in first:
        surname = first.split(",", 1)[0].strip()
    else:
        parts = first.split()
        # Handle PubMed "Surname Initials" vs "First Last"
        if len(parts) >= 2 and len(parts[-1]) <= 2 and parts[-1].isupper():
            surname = parts[0]
        else:
            surname = parts[-1] if parts else ""
    return re.sub(r"[^\w]", "", surname.lower())


def _is_preprint(cand_or_paper: RawCandidateReference | PaperRecord) -> bool:
    doi = (cand_or_paper.doi or "").lower()
    journal = (cand_or_paper.journal or "").lower()
    if any(k in doi for k in ("10.1101/", "10.48550/arxiv", "10.21203/", "10.20944/preprints")):
        return True
    return any(v in journal for v in PREPRINT_VENUES)


def extract_cohort_signature(title: str, abstract: str, authors: list[str]) -> str:
    """Builds a heuristic cohort hint without falsely merging distinct papers."""
    combined = f"{title} {abstract}"
    trials = sorted({m.upper().replace(" ", "") for m in TRIAL_ID_PATTERN.findall(combined)})
    if trials:
        return "trial:" + "+".join(trials)

    # Check shared public datasets
    for ds in ("TCIA", "SEER", "MIMIC-IV", "MIMIC-III", "UK Biobank", "NCDB", "TCGA"):
        if re.search(rf"\b{re.escape(ds)}\b", combined, flags=re.IGNORECASE):
            return f"dataset:{ds.upper()}"

    # Check recruitment window + first/last author overlap hint
    spans = YEAR_SPAN_PATTERN.findall(combined)
    if spans and len(authors) >= 2:
        y1, y2 = spans[0]
        lead = _first_author_surname(authors[:1])
        senior = _first_author_surname(authors[-1:])
        if lead and senior:
            return f"window:{y1}-{y2}:{senior}"
    return ""


def _titles_match_strictly(t1: str, t2: str) -> bool:
    n1 = normalize_title_key(t1)
    n2 = normalize_title_key(t2)
    if not n1 or not n2 or len(n1) < 16 or len(n2) < 16:
        return False
    if n1 == n2:
        return True
    return SequenceMatcher(None, n1, n2).ratio() >= 0.94


def merge_candidates_into_workspace(
    ws: MedLitWorkspace,
    candidates: list[RawCandidateReference],
    *,
    default_verification_status: MetadataVerificationStatus = MetadataVerificationStatus.UNVERIFIED_GHOST,
    query_or_report_id: str = "",
) -> dict[str, int]:
    """
    Deduplicates and merges RawCandidateReferences into workspace SQLite:
    1. DOI
    2. PMID
    3. PMCID
    4. Title + FirstAuthorSurname + Year (NEVER merging two distinct non-null DOIs or PMIDs!)
    """
    existing = ws.list_papers()
    by_doi: dict[str, PaperRecord] = {}
    by_pmid: dict[str, PaperRecord] = {}
    by_pmcid: dict[str, PaperRecord] = {}
    by_id: dict[str, PaperRecord] = {}

    for p in existing:
        by_id[p.paper_id] = p
        if p.doi:
            by_doi[p.doi] = p
        if p.pmid:
            by_pmid[p.pmid] = p
        if p.pmcid:
            by_pmcid[p.pmcid.upper()] = p

    inserted = 0
    merged = 0

    with ws.conn:
        for cand in candidates:
            c_doi = normalize_doi(cand.doi)
            c_pmid = cand.pmid.strip() if cand.pmid and cand.pmid.strip().isdigit() else None
            c_pmcid = cand.pmcid.strip().upper() if cand.pmcid else None

            matched: PaperRecord | None = None
            preprint_link_target: PaperRecord | None = None

            if c_doi and c_doi in by_doi:
                matched = by_doi[c_doi]
            elif c_pmid and c_pmid in by_pmid:
                candidate_match = by_pmid[c_pmid]
                if not (c_doi and candidate_match.doi and c_doi != candidate_match.doi):
                    matched = candidate_match
            elif c_pmcid and c_pmcid in by_pmcid:
                candidate_match = by_pmcid[c_pmcid]
                if not (c_doi and candidate_match.doi and c_doi != candidate_match.doi):
                    matched = candidate_match

            if matched is None and cand.title:
                c_surname = _first_author_surname(cand.authors)
                for p in by_id.values():
                    if not _titles_match_strictly(cand.title, p.title):
                        continue
                    # Check if one is preprint and the other is published version (different DOIs)
                    if c_doi and p.doi and c_doi != p.doi:
                        if _is_preprint(cand) != _is_preprint(p):
                            preprint_link_target = p
                        # Never merge two distinct DOIs into one record!
                        continue
                    if c_pmid and p.pmid and c_pmid != p.pmid:
                        continue
                    p_surname = _first_author_surname(p.authors)
                    year_ok = (cand.year is None or p.year is None or abs(cand.year - p.year) <= 1)
                    author_ok = (not c_surname or not p_surname or c_surname == p_surname)
                    if year_ok and author_ok:
                        matched = p
                        break

            if matched is not None:
                merged += 1
                _enrich_existing_paper(matched, cand, default_verification_status)
                ws._upsert_paper_no_export(matched)
                if matched.doi:
                    by_doi[matched.doi] = matched
                if matched.pmid:
                    by_pmid[matched.pmid] = matched
                if matched.pmcid:
                    by_pmcid[matched.pmcid.upper()] = matched
                target_paper_id = matched.paper_id
            else:
                inserted += 1
                paper_id = f"pap_{uuid.uuid4().hex[:10]}"
                access = (
                    EvidenceAccessLevel.L2_ABSTRACT_AVAILABLE
                    if len(cand.abstract.strip()) >= 60
                    else (
                        EvidenceAccessLevel.L1_METADATA_ONLY
                        if (
                            default_verification_status == MetadataVerificationStatus.VERIFIED_ACADEMIC
                            or c_doi
                            or c_pmid
                        )
                        and cand.title
                        else EvidenceAccessLevel.L0_MENTIONED_ONLY
                    )
                )
                flags: list[IntegrityFlag] = []
                if cand.is_retracted_hint:
                    flags.append(IntegrityFlag.RETRACTED)
                elif _is_preprint(cand):
                    flags.append(IntegrityFlag.PREPRINT)
                if preprint_link_target is not None:
                    if IntegrityFlag.PUBLISHED_VERSION_LINKED not in flags:
                        flags.append(IntegrityFlag.PUBLISHED_VERSION_LINKED)
                if not flags:
                    flags.append(IntegrityFlag.CLEAN)

                related_links: list[dict[str, str]] = []
                if preprint_link_target is not None:
                    rel_kind = "preprint_of" if _is_preprint(cand) else "published_version_of"
                    related_links.append(
                        {
                            "relation": rel_kind,
                            "target_paper_id": preprint_link_target.paper_id,
                            "target_doi": preprint_link_target.doi or "",
                        }
                    )
                    preprint_link_target.related_work_links.append(
                        {
                            "relation": "published_version" if _is_preprint(cand) else "preprint_version",
                            "target_paper_id": paper_id,
                            "target_doi": c_doi or "",
                        }
                    )
                    ws._upsert_paper_no_export(preprint_link_target)

                hint = extract_cohort_signature(cand.title, cand.abstract, cand.authors)
                new_paper = PaperRecord(
                    paper_id=paper_id,
                    title=cand.title or cand.raw_citation_text or (c_doi or c_pmid or "Untitled Reference"),
                    authors=cand.authors,
                    year=cand.year,
                    journal=cand.journal, volume=cand.volume, issue=cand.issue,
                    pages=cand.pages, article_number=cand.article_number,
                    abstract=cand.abstract,
                    doi=c_doi,
                    pmid=c_pmid,
                    pmcid=c_pmcid,
                    pii=cand.pii,
                    publication_types=cand.publication_types,
                    publisher_url=f"https://doi.org/{c_doi}" if c_doi else cand.url,
                    pubmed_url=f"https://pubmed.ncbi.nlm.nih.gov/{c_pmid}/" if c_pmid else "",
                    pmc_url=f"https://pmc.ncbi.nlm.nih.gov/articles/{c_pmcid}/" if c_pmcid else "",
                    metadata_verification_status=default_verification_status,
                    evidence_access_level=access,
                    integrity_flags=flags,
                    related_work_links=related_links,
                    cohort_signature_hint=hint,
                )
                ws._upsert_paper_no_export(new_paper)
                by_id[paper_id] = new_paper
                if new_paper.doi:
                    by_doi[new_paper.doi] = new_paper
                if new_paper.pmid:
                    by_pmid[new_paper.pmid] = new_paper
                if new_paper.pmcid:
                    by_pmcid[new_paper.pmcid.upper()] = new_paper
                target_paper_id = paper_id

            prov = PaperProvenance(
                provenance_id=f"prv_{uuid.uuid4().hex[:12]}",
                paper_id=target_paper_id,
                provider_id=cand.provider_id,
                source_name=cand.source_name,
                query_or_report_id=query_or_report_id,
                raw_reference=cand.raw_citation_text[:500],
                raw_url=cand.url,
            )
            ws.add_provenance_no_export(prov)

        # Update cohort_cluster_id across distinct papers sharing a non-empty cohort_signature_hint
        _assign_cohort_clusters(ws, list(by_id.values()))

    from ..domain.enums import DiscoveryState

    if ws.get_discovery_state() == DiscoveryState.PROTOCOL_READY and candidates:
        ws.transition_discovery_state(DiscoveryState.SEARCHING, action_note="enter_searching", export=False)

    ws.export_revision(f"merge_candidates_{len(candidates)}")
    return {"total_input": len(candidates), "inserted": inserted, "merged_duplicates": merged}


def _enrich_existing_paper(
    paper: PaperRecord,
    cand: RawCandidateReference,
    incoming_status: MetadataVerificationStatus,
) -> None:
    c_doi = normalize_doi(cand.doi)
    if not paper.doi and c_doi:
        paper.doi = c_doi
        paper.publisher_url = f"https://doi.org/{c_doi}"
    if not paper.pmid and cand.pmid and cand.pmid.strip().isdigit():
        paper.pmid = cand.pmid.strip()
        paper.pubmed_url = f"https://pubmed.ncbi.nlm.nih.gov/{paper.pmid}/"
    if not paper.pmcid and cand.pmcid:
        paper.pmcid = cand.pmcid.strip().upper()
        paper.pmc_url = f"https://pmc.ncbi.nlm.nih.gov/articles/{paper.pmcid}/"
    if not paper.pii and cand.pii:
        paper.pii = cand.pii
    if len(cand.title) > len(paper.title) and paper.title.startswith(("10.", "http", "Untitled")):
        paper.title = cand.title
    if not paper.authors and cand.authors:
        paper.authors = cand.authors
    if paper.year is None and cand.year is not None:
        paper.year = cand.year
    for field in ("volume", "issue", "pages", "article_number"):
        if not getattr(paper, field) and getattr(cand, field):
            setattr(paper, field, getattr(cand, field))
    if not paper.journal and cand.journal:
        paper.journal = cand.journal
    if len(cand.abstract) > len(paper.abstract):
        paper.abstract = cand.abstract
        if (
            len(paper.abstract.strip()) >= 60
            and paper.evidence_access_level
            in {EvidenceAccessLevel.L0_MENTIONED_ONLY, EvidenceAccessLevel.L1_METADATA_ONLY}
        ):
            paper.evidence_access_level = EvidenceAccessLevel.L2_ABSTRACT_AVAILABLE
    if incoming_status == MetadataVerificationStatus.VERIFIED_ACADEMIC:
        paper.metadata_verification_status = MetadataVerificationStatus.VERIFIED_ACADEMIC
        if paper.evidence_access_level == EvidenceAccessLevel.L0_MENTIONED_ONLY:
            paper.evidence_access_level = EvidenceAccessLevel.L1_METADATA_ONLY
    if cand.is_retracted_hint and IntegrityFlag.RETRACTED not in paper.integrity_flags:
        paper.integrity_flags = [
            f for f in paper.integrity_flags if f != IntegrityFlag.CLEAN
        ] + [IntegrityFlag.RETRACTED]
    if not paper.cohort_signature_hint:
        paper.cohort_signature_hint = extract_cohort_signature(
            paper.title, paper.abstract, paper.authors
        )


def _assign_cohort_clusters(ws: MedLitWorkspace, papers: list[PaperRecord]) -> None:
    by_hint: dict[str, list[PaperRecord]] = {}
    for p in papers:
        if p.cohort_signature_hint:
            by_hint.setdefault(p.cohort_signature_hint, []).append(p)
    for hint, group in by_hint.items():
        if len(group) >= 2:
            cid = "coh_" + hashlib.sha256(hint.encode("utf-8")).hexdigest()[:10]
            for p in group:
                if p.cohort_cluster_id != cid:
                    p.cohort_cluster_id = cid
                    ws._upsert_paper_no_export(p)
