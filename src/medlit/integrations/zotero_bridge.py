"""Safe Copy-Then-Read bridge to a user's local Zotero library (NEVER opens live zotero.sqlite in place)."""

from __future__ import annotations

import re
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path

from ..storage.database import normalize_doi, normalize_title_key


@dataclass
class ZoteroPdfMatch:
    item_key: str
    pdf_path: Path
    title: str
    doi: str | None
    pmid: str | None


class ZoteroLocalBridge:
    """Copies zotero.sqlite (+ -wal/-shm) to a temporary directory before querying read-only."""

    def __init__(self, zotero_data_dir: Path | str | None) -> None:
        self.zotero_dir = Path(zotero_data_dir).expanduser().resolve() if zotero_data_dir else None

    def is_available(self) -> bool:
        return bool(
            self.zotero_dir
            and (self.zotero_dir / "zotero.sqlite").is_file()
            and (self.zotero_dir / "storage").is_dir()
        )

    def build_local_pdf_index(self) -> list[ZoteroPdfMatch]:
        if not self.is_available() or self.zotero_dir is None:
            return []

        live_db = self.zotero_dir / "zotero.sqlite"
        storage_root = self.zotero_dir / "storage"
        matches: list[ZoteroPdfMatch] = []

        with tempfile.TemporaryDirectory(prefix="medlit-zotero-copy-") as tmp_dir_str:
            tmp_dir = Path(tmp_dir_str)
            copied_db = tmp_dir / "zotero.sqlite"
            shutil.copy2(live_db, copied_db)
            for suffix in ("-wal", "-shm"):
                aux_src = Path(str(live_db) + suffix)
                if aux_src.is_file():
                    try:
                        shutil.copy2(aux_src, Path(str(copied_db) + suffix))
                    except OSError:
                        pass

            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(copied_db, timeout=5.0)
                conn.row_factory = sqlite3.Row
                chk = conn.execute("PRAGMA quick_check").fetchone()
                if not chk or chk[0] != "ok":
                    return []

                rows = conn.execute(
                    """
                    SELECT
                        parent.itemID AS parent_id,
                        att_items.key AS attachment_key,
                        ia.path AS attachment_path
                    FROM itemAttachments ia
                    JOIN items att_items ON att_items.itemID = ia.itemID
                    JOIN items parent ON parent.itemID = ia.parentItemID
                    WHERE ia.contentType = 'application/pdf'
                      AND ia.path LIKE 'storage:%'
                      AND parent.itemID NOT IN (SELECT itemID FROM deletedItems)
                      AND att_items.itemID NOT IN (SELECT itemID FROM deletedItems)
                    """
                ).fetchall()

                if not rows:
                    return []

                parent_ids = sorted({int(r["parent_id"]) for r in rows})
                placeholders = ",".join("?" for _ in parent_ids)
                meta_rows = conn.execute(
                    f"""
                    SELECT id.itemID, f.fieldName, idv.value
                    FROM itemData id
                    JOIN fields f ON f.fieldID = id.fieldID
                    JOIN itemDataValues idv ON idv.valueID = id.valueID
                    WHERE id.itemID IN ({placeholders})
                      AND f.fieldName IN ('title', 'DOI', 'extra')
                    """,
                    parent_ids,
                ).fetchall()

                meta_by_parent: dict[int, dict[str, str]] = {}
                for mr in meta_rows:
                    meta_by_parent.setdefault(int(mr["itemID"]), {})[str(mr["fieldName"])] = str(
                        mr["value"]
                    )

                for r in rows:
                    att_key = str(r["attachment_key"])
                    rel_name = str(r["attachment_path"]).removeprefix("storage:")
                    pdf_candidate = storage_root / att_key / rel_name
                    if not pdf_candidate.is_file():
                        # Fallback: scan attachment directory for a .pdf
                        att_folder = storage_root / att_key
                        pdfs = list(att_folder.glob("*.pdf")) if att_folder.is_dir() else []
                        if not pdfs:
                            continue
                        pdf_candidate = pdfs[0]

                    p_meta = meta_by_parent.get(int(r["parent_id"]), {})
                    doi = normalize_doi(p_meta.get("DOI"))
                    extra = p_meta.get("extra", "")
                    m_pmid = re.search(r"\bPMID\s*:\s*(\d{6,9})\b", extra, flags=re.IGNORECASE)
                    pmid = m_pmid.group(1) if m_pmid else None
                    matches.append(
                        ZoteroPdfMatch(
                            item_key=att_key,
                            pdf_path=pdf_candidate,
                            title=p_meta.get("title", ""),
                            doi=doi,
                            pmid=pmid,
                        )
                    )
            except sqlite3.Error:
                return []
            finally:
                if conn is not None:
                    conn.close()
        return matches

    @staticmethod
    def match_paper(
        index: list[ZoteroPdfMatch],
        *,
        doi: str | None,
        pmid: str | None,
        title: str,
    ) -> ZoteroPdfMatch | None:
        norm_d = normalize_doi(doi)
        if norm_d:
            for entry in index:
                if entry.doi and entry.doi == norm_d:
                    return entry
        if pmid:
            for entry in index:
                if entry.pmid and entry.pmid == pmid:
                    return entry
        norm_t = normalize_title_key(title)
        if len(norm_t) >= 20:
            for entry in index:
                if entry.title and normalize_title_key(entry.title) == norm_t:
                    return entry
        return None
