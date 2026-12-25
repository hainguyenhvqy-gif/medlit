"""Match project DOIs to existing Zotero records on a private database copy."""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
import shutil
import sqlite3
import tempfile

from ..storage.database import normalize_doi


def find_item_uris(data_dir: Path, dois: set[str]) -> dict[str, str]:
    db = data_dir / "zotero.sqlite"
    if not db.is_file():
        raise ValueError(f"Chưa tìm thấy {db}")
    with tempfile.TemporaryDirectory(prefix="medlit-zotero-") as folder:
        copy = Path(folder) / "zotero.sqlite"
        shutil.copyfile(db, copy)
        wal = db.with_name("zotero.sqlite-wal")
        if wal.is_file():
            shutil.copyfile(wal, copy.with_name("zotero.sqlite-wal"))
        conn = sqlite3.connect(copy)
        try:
            if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("Hãy đóng Zotero rồi thử liên kết lại.")
            account = dict(conn.execute("SELECT key,value FROM settings WHERE setting='account'"))
            user = account.get("userID")
            local = account.get("localUserKey")
            personal = f"users/{user}" if user else (f"users/local/{local}" if local else "")
            rows = conn.execute("""
                SELECT v.value, i.key, l.type, g.groupID FROM items i
                JOIN libraries l ON l.libraryID=i.libraryID
                JOIN itemData d ON d.itemID=i.itemID
                JOIN fields f ON f.fieldID=d.fieldID AND f.fieldName='DOI'
                JOIN itemDataValues v ON v.valueID=d.valueID
                LEFT JOIN groups g ON g.libraryID=i.libraryID
                WHERE i.itemID NOT IN (SELECT itemID FROM deletedItems)
            """)
            matches = defaultdict(set)
            for raw_doi, key, kind, group in rows:
                doi = normalize_doi(raw_doi)
                owner = f"groups/{group}" if group else (personal if kind == "user" else "")
                if doi in dois and owner:
                    matches[doi].add(f"http://zotero.org/{owner}/items/{key}")
            return {doi: next(iter(uris)) for doi, uris in matches.items() if len(uris) == 1}
        finally:
            conn.close()
