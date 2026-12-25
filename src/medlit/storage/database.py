"""SQLite repository, OneDrive-safe external Working DB, and immutable Revision DAG sync."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..domain.enums import (
    ActorType,
    DiscoveryState,
    DownloadStatus,
    EvidenceAccessLevel,
    ExclusionReasonCode,
    IntegrityFlag,
    MetadataVerificationStatus,
    P1MissingResolution,
    PriorityTier,
    ScreeningDecision,
    ScreeningStage,
)
from ..domain.models import (
    SCHEMA_VERSION,
    DiscoveryClaim,
    DocumentAsset,
    EligibilityProtocol,
    PaperProvenance,
    PaperRecord,
    PrismaCounts,
    PromptRecord,
    ScreeningLogEntry,
    utc_now_iso,
)
from ..domain.state_machine import validate_discovery_transition
from .user_config import get_local_db_root, get_machine_id
from .vault import DocumentVault, sha256_file


class SyncConflictError(RuntimeError):
    """Raised when two machines or local vs backup branches diverge."""


class DuplicateWorkspaceUuidError(RuntimeError):
    """Raised when a workspace directory was cloned on the same machine sharing workspace_uuid."""


@dataclass
class BackupNode:
    revision: int
    revision_id: str
    parent_revision_id: str | None
    machine_id: str
    action: str
    created_at: str
    db_sha256: str
    sqlite_path: Path


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS project_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_revisions (
    revision INTEGER PRIMARY KEY,
    revision_id TEXT NOT NULL UNIQUE,
    parent_revision_id TEXT,
    machine_id TEXT NOT NULL,
    action TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eligibility_protocols (
    protocol_version INTEGER PRIMARY KEY,
    data_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS prompts (
    prompt_sha256 TEXT PRIMARY KEY,
    prompt_text TEXT NOT NULL,
    purpose TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS search_runs (
    run_id TEXT PRIMARY KEY,
    provider_id TEXT NOT NULL,
    source_name TEXT NOT NULL,
    query_text TEXT NOT NULL,
    filters_json TEXT NOT NULL,
    result_count INTEGER NOT NULL,
    status TEXT NOT NULL,
    error_text TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS discovery_reports (
    report_id TEXT PRIMARY KEY,
    source_tool TEXT NOT NULL,
    filename TEXT NOT NULL,
    format TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    extracted_ref_count INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS discovery_claims (
    claim_id TEXT PRIMARY KEY,
    report_id TEXT NOT NULL REFERENCES discovery_reports(report_id) ON DELETE CASCADE,
    data_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS papers (
    paper_id TEXT PRIMARY KEY,
    doi_norm TEXT,
    pmid TEXT,
    pmcid TEXT,
    title_norm TEXT NOT NULL,
    year INTEGER,
    effective_priority TEXT NOT NULL,
    screening_decision TEXT NOT NULL,
    evidence_access_level TEXT NOT NULL,
    data_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_papers_doi ON papers(doi_norm) WHERE doi_norm IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_papers_pmid ON papers(pmid) WHERE pmid IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_papers_pmcid ON papers(pmcid) WHERE pmcid IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_papers_title_year ON papers(title_norm, year);

CREATE VIRTUAL TABLE IF NOT EXISTS papers_fts USING fts5(
    paper_id UNINDEXED,
    title,
    abstract,
    authors,
    journal,
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS paper_provenance (
    provenance_id TEXT PRIMARY KEY,
    paper_id TEXT NOT NULL REFERENCES papers(paper_id) ON DELETE CASCADE,
    provider_id TEXT NOT NULL,
    source_name TEXT NOT NULL,
    query_or_report_id TEXT NOT NULL,
    data_json TEXT NOT NULL,
    discovered_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS screening_logs (
    log_id TEXT PRIMARY KEY,
    paper_id TEXT NOT NULL REFERENCES papers(paper_id) ON DELETE CASCADE,
    stage TEXT NOT NULL,
    protocol_version INTEGER NOT NULL,
    decision TEXT NOT NULL,
    priority TEXT,
    actor_type TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    prompt_sha256 TEXT REFERENCES prompts(prompt_sha256),
    data_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS document_assets (
    asset_id TEXT PRIMARY KEY,
    paper_id TEXT NOT NULL REFERENCES papers(paper_id) ON DELETE CASCADE,
    asset_role TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    data_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS download_attempts (
    attempt_id TEXT PRIMARY KEY,
    paper_id TEXT NOT NULL REFERENCES papers(paper_id) ON DELETE CASCADE,
    source_channel TEXT NOT NULL,
    url TEXT NOT NULL,
    outcome TEXT NOT NULL,
    error_detail TEXT NOT NULL,
    attempted_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS corpus_versions (
    manifest_version INTEGER PRIMARY KEY,
    status TEXT NOT NULL,
    signature_status TEXT NOT NULL,
    manifest_rel_path TEXT NOT NULL,
    data_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".tmp-{uuid.uuid4().hex}.json"
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def normalize_doi(doi: str | None) -> str | None:
    if not doi:
        return None
    cleaned = doi.strip()
    cleaned = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^doi\s*:\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.strip().rstrip(".,;)]>")
    if not re.match(r"^10\.\d{4,9}/\S+$", cleaned, flags=re.IGNORECASE):
        return None
    return cleaned.lower()


def normalize_title_key(title: str) -> str:
    lowered = title.lower()
    tokens = re.findall(r"[\w]+", lowered, flags=re.UNICODE)
    return " ".join(tokens)


def _read_backup_head_from_sqlite(sqlite_file: Path) -> BackupNode | None:
    """Reads the latest sync_revisions row directly from an immutable rev-*.sqlite file."""
    if not sqlite_file.is_file() or sqlite_file.stat().st_size < 4096:
        return None
    conn: sqlite3.Connection | None = None
    try:
        uri = sqlite_file.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        chk = conn.execute("PRAGMA quick_check").fetchone()
        if not chk or chk[0] != "ok":
            return None
        row = conn.execute(
            "SELECT revision, revision_id, parent_revision_id, machine_id, action, created_at "
            "FROM sync_revisions ORDER BY revision DESC LIMIT 1"
        ).fetchone()
        if not row:
            return None
        return BackupNode(
            revision=int(row[0]),
            revision_id=str(row[1]),
            parent_revision_id=str(row[2]) if row[2] else None,
            machine_id=str(row[3]),
            action=str(row[4]),
            created_at=str(row[5]),
            db_sha256=sha256_file(sqlite_file),
            sqlite_path=sqlite_file,
        )
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()


def scan_immutable_backups(backups_dir: Path) -> dict[str, BackupNode]:
    """Reconstructs the full revision DAG directly from immutable rev-*.sqlite files."""
    nodes: dict[str, BackupNode] = {}
    if not backups_dir.is_dir():
        return nodes
    for file in sorted(backups_dir.glob("rev-*.sqlite")):
        node = _read_backup_head_from_sqlite(file)
        if node is not None:
            nodes[node.revision_id] = node
    return nodes


def find_dag_heads(nodes: dict[str, BackupNode]) -> list[BackupNode]:
    if not nodes:
        return []
    parents = {n.parent_revision_id for n in nodes.values() if n.parent_revision_id}
    heads = [n for rev_id, n in nodes.items() if rev_id not in parents]
    return sorted(heads, key=lambda n: (n.revision, n.revision_id))


def is_ancestor(
    ancestor_id: str | None,
    descendant_id: str | None,
    nodes: dict[str, BackupNode],
) -> bool:
    if ancestor_id is None:
        return True
    if descendant_id is None:
        return False
    cursor: str | None = descendant_id
    visited: set[str] = set()
    while cursor and cursor not in visited:
        if cursor == ancestor_id:
            return True
        visited.add(cursor)
        node = nodes.get(cursor)
        cursor = node.parent_revision_id if node else None
    return False


class MedLitWorkspace:
    """Manages a portable workspace folder and its external OneDrive-safe Working SQLite DB."""

    def __init__(self, workspace_dir: Path, conn: sqlite3.Connection, meta: dict[str, Any]) -> None:
        self.workspace_dir = workspace_dir.resolve()
        self.conn = conn
        self.conn.row_factory = sqlite3.Row
        self.workspace_meta = meta
        self.workspace_uuid = str(meta["workspace_uuid"])
        self.slug = str(meta["slug"])
        self.vault = DocumentVault(self.workspace_dir)
        self.local_slot_dir = get_local_db_root() / self.workspace_uuid

    @classmethod
    def init_workspace(
        cls,
        workspace_dir: Path,
        *,
        slug: str,
        title: str,
        research_question: str = "",
    ) -> MedLitWorkspace:
        ws_dir = workspace_dir.resolve()
        ws_file = ws_dir / "workspace.json"
        if ws_file.is_file():
            return cls.open_workspace(ws_dir)

        for sub in ("inbox", "vault/pdf", "library", "reports", "backups", "snapshots", "manifests", "outputs"):
            (ws_dir / sub).mkdir(parents=True, exist_ok=True)

        ws_uuid = str(uuid.uuid4())
        meta = {
            "schema_version": SCHEMA_VERSION,
            "workspace_uuid": ws_uuid,
            "slug": slug,
            "title": title,
            "created_at": utc_now_iso(),
        }
        _atomic_write_json(ws_file, meta)

        slot_dir = get_local_db_root() / ws_uuid
        slot_dir.mkdir(parents=True, exist_ok=True)
        db_file = slot_dir / "medlit.sqlite"
        conn = sqlite3.connect(db_file, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.executescript(SCHEMA_SQL)

        initial_meta = {
            "workspace_uuid": ws_uuid,
            "slug": slug,
            "title": title,
            "research_question": research_question or title,
            "discovery_state": DiscoveryState.DRAFT.value,
            "failed_from_state": "",
            "checkpoint_cursor": "",
            "ai_fulltext_screening_consent": "",
            "active_protocol_version": "0",
        }
        with conn:
            for k, v in initial_meta.items():
                conn.execute("INSERT OR REPLACE INTO project_meta(key, value) VALUES (?, ?)", (k, v))

        ws = cls(ws_dir, conn, meta)
        ws._write_binding(last_exported_revision_id=None)
        ws.export_revision("init_workspace")
        return ws

    @classmethod
    def open_workspace(cls, workspace_dir: Path) -> MedLitWorkspace:
        ws_dir = workspace_dir.resolve()
        ws_file = ws_dir / "workspace.json"
        if not ws_file.is_file():
            raise FileNotFoundError(f"No MedLit workspace.json found in {ws_dir}")
        meta = json.loads(ws_file.read_text(encoding="utf-8"))
        ws_uuid = str(meta["workspace_uuid"])

        for sub in ("inbox", "vault/pdf", "library", "reports", "backups", "snapshots", "manifests", "outputs"):
            (ws_dir / sub).mkdir(parents=True, exist_ok=True)

        slot_dir = get_local_db_root() / ws_uuid
        slot_dir.mkdir(parents=True, exist_ok=True)
        binding_file = slot_dir / "binding.json"
        db_file = slot_dir / "medlit.sqlite"

        norm_current = os.path.normcase(str(ws_dir))
        binding: dict[str, Any] = {}
        if binding_file.is_file():
            binding = json.loads(binding_file.read_text(encoding="utf-8"))
            bound_path_str = str(binding.get("canonical_path") or "")
            if bound_path_str and os.path.normcase(bound_path_str) != norm_current:
                if Path(bound_path_str).exists():
                    raise DuplicateWorkspaceUuidError(
                        f"DUPLICATE_WORKSPACE_UUID: workspace_uuid {ws_uuid} is already bound to active folder "
                        f"'{bound_path_str}', while trying to open '{ws_dir}'. "
                        f"Run 'medlit workspace fork --workspace \"{ws_dir}\"' to assign a distinct UUID to the copy."
                    )

        # Scan immutable backup DAG in workspace/backups/
        backup_nodes = scan_immutable_backups(ws_dir / "backups")
        backup_heads = find_dag_heads(backup_nodes)
        if len(backup_heads) > 1:
            summary = "; ".join(
                f"{h.revision_id} (rev={h.revision}, machine={h.machine_id}, at={h.created_at})"
                for h in backup_heads
            )
            raise SyncConflictError(
                f"SYNC_CONFLICT: Multiple divergent backup heads detected in {ws_dir / 'backups'}: {summary}"
            )
        backup_head = backup_heads[0] if backup_heads else None

        if not db_file.is_file():
            if backup_head is None:
                raise RuntimeError(
                    f"Local working DB missing and no valid immutable backups found in {ws_dir / 'backups'}."
                )
            cls._restore_sqlite_from_backup(backup_head.sqlite_path, db_file)
            conn = cls._connect_working_db(db_file)
            ws = cls(ws_dir, conn, meta)
            ws._write_binding(last_exported_revision_id=backup_head.revision_id)
            return ws

        # Local working DB exists: inspect its head revision vs backup_head
        conn = cls._connect_working_db(db_file)
        local_row = conn.execute(
            "SELECT revision, revision_id, parent_revision_id, machine_id FROM sync_revisions "
            "ORDER BY revision DESC LIMIT 1"
        ).fetchone()
        local_head_id = str(local_row["revision_id"]) if local_row else None
        last_exported_id = binding.get("last_exported_revision_id")

        if backup_head is not None and local_head_id != backup_head.revision_id:
            # Check if backup_head is strictly newer and local DB has not diverged
            local_unexported_change = (
                last_exported_id is not None and local_head_id != last_exported_id
            )
            if (
                not local_unexported_change
                and is_ancestor(local_head_id, backup_head.revision_id, backup_nodes)
            ):
                # Fast-forward local DB to newer backup from another machine!
                conn.close()
                cls._restore_sqlite_from_backup(backup_head.sqlite_path, db_file)
                conn = cls._connect_working_db(db_file)
                ws = cls(ws_dir, conn, meta)
                ws._write_binding(last_exported_revision_id=backup_head.revision_id)
                return ws

            # Check if local DB contains backup_head in its own sync_revisions table (local is strictly ahead)
            local_has_backup_as_ancestor = (
                conn.execute(
                    "SELECT 1 FROM sync_revisions WHERE revision_id = ?",
                    (backup_head.revision_id,),
                ).fetchone()
                is not None
            )
            if not local_has_backup_as_ancestor:
                conn.close()
                raise SyncConflictError(
                    f"SYNC_CONFLICT: Local working DB head ({local_head_id}) and workspace backup head "
                    f"({backup_head.revision_id} from {backup_head.machine_id}) have diverged."
                )

        ws = cls(ws_dir, conn, meta)
        ws._write_binding(last_exported_revision_id=local_head_id or last_exported_id)
        return ws

    @classmethod
    def fork_cloned_workspace(cls, workspace_dir: Path) -> MedLitWorkspace:
        """Assigns a fresh workspace_uuid to a copied workspace folder and restores its backups into a new DB slot."""
        ws_dir = workspace_dir.resolve()
        ws_file = ws_dir / "workspace.json"
        if not ws_file.is_file():
            raise FileNotFoundError(f"No workspace.json in {ws_dir}")
        meta = json.loads(ws_file.read_text(encoding="utf-8"))
        new_uuid = str(uuid.uuid4())
        meta["forked_from_workspace_uuid"] = meta.get("workspace_uuid")
        meta["workspace_uuid"] = new_uuid
        meta["forked_at"] = utc_now_iso()
        _atomic_write_json(ws_file, meta)
        return cls.open_workspace(ws_dir)

    @staticmethod
    def _connect_working_db(db_file: Path) -> sqlite3.Connection:
        conn = sqlite3.connect(db_file, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.executescript(SCHEMA_SQL)
        return conn

    @staticmethod
    def _restore_sqlite_from_backup(backup_file: Path, target_db_file: Path) -> None:
        target_db_file.parent.mkdir(parents=True, exist_ok=True)
        for wal_ext in ("-wal", "-shm"):
            aux = Path(str(target_db_file) + wal_ext)
            if aux.exists():
                aux.unlink(missing_ok=True)
        tmp = target_db_file.with_suffix(".restore.tmp")
        src = sqlite3.connect(backup_file.resolve().as_uri() + "?mode=ro", uri=True)
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        os.replace(tmp, target_db_file)

    def _write_binding(self, *, last_exported_revision_id: str | None) -> None:
        binding_file = self.local_slot_dir / "binding.json"
        _atomic_write_json(
            binding_file,
            {
                "workspace_uuid": self.workspace_uuid,
                "canonical_path": str(self.workspace_dir),
                "last_exported_revision_id": last_exported_revision_id,
                "machine_id": get_machine_id(),
                "updated_at": utc_now_iso(),
            },
        )

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------------
    # Project metadata & State Machine
    # ------------------------------------------------------------------

    def get_meta(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM project_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO project_meta(key, value) VALUES (?, ?)",
            (key, str(value)),
        )

    def get_discovery_state(self) -> DiscoveryState:
        raw = self.get_meta("discovery_state", DiscoveryState.DRAFT.value)
        return DiscoveryState(raw)

    def get_head_revision(self) -> tuple[int, str]:
        row = self.conn.execute(
            "SELECT revision, revision_id FROM sync_revisions ORDER BY revision DESC LIMIT 1"
        ).fetchone()
        if not row:
            return 0, ""
        return int(row["revision"]), str(row["revision_id"])

    def export_revision(self, action: str) -> tuple[int, str]:
        """Atomically records a new sync_revisions entry and exports immutable backup + snapshot files."""
        machine_id = get_machine_id()
        prev_rev, prev_id = self.get_head_revision()
        next_rev = prev_rev + 1
        short_id = uuid.uuid4().hex[:8]
        rev_id = f"rev_{next_rev:04d}_{short_id}"
        now = utc_now_iso()

        with self.conn:
            self.conn.execute(
                "INSERT INTO sync_revisions(revision, revision_id, parent_revision_id, machine_id, action, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (next_rev, rev_id, prev_id or None, machine_id, action, now),
            )

        backup_name = f"rev-{next_rev:04d}-{short_id}-{machine_id}.sqlite"
        backup_path = self.workspace_dir / "backups" / backup_name
        tmp_backup = self.workspace_dir / "backups" / f".tmp-{short_id}.sqlite"
        dst = sqlite3.connect(tmp_backup)
        try:
            self.conn.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE;")
            dst.commit()
        finally:
            dst.close()
        os.replace(tmp_backup, backup_path)
        db_hash = sha256_file(backup_path)

        prisma = self.compute_prisma_counts()
        snapshot_name = f"state-rev-{next_rev:04d}-{short_id}-{machine_id}.json"
        snapshot_payload = {
            "schema_version": SCHEMA_VERSION,
            "workspace_uuid": self.workspace_uuid,
            "slug": self.slug,
            "revision": next_rev,
            "revision_id": rev_id,
            "parent_revision_id": prev_id or None,
            "machine_id": machine_id,
            "action": action,
            "created_at": now,
            "backup_filename": backup_name,
            "db_sha256": db_hash,
            "discovery_state": self.get_discovery_state().value,
            "active_protocol_version": int(self.get_meta("active_protocol_version", "0") or 0),
            "prisma_counts": prisma.model_dump(),
        }
        _atomic_write_json(self.workspace_dir / "snapshots" / snapshot_name, snapshot_payload)
        self._write_binding(last_exported_revision_id=rev_id)
        from ..outputs.bib_exporter import export_bibtex_and_ris
        export_bibtex_and_ris(self, project_library=True)
        return next_rev, rev_id

    def transition_discovery_state(
        self,
        target: DiscoveryState,
        *,
        action_note: str = "state_transition",
        error_cursor: str = "",
        export: bool = True,
    ) -> DiscoveryState:
        current = self.get_discovery_state()
        failed_from_raw = self.get_meta("failed_from_state", "")
        failed_from = DiscoveryState(failed_from_raw) if failed_from_raw else None
        consent_raw = self.get_meta("ai_fulltext_screening_consent", "")
        consent = True if consent_raw == "true" else (False if consent_raw == "false" else None)
        papers = self.list_papers() if target == DiscoveryState.READY_FOR_LOCK else None

        validate_discovery_transition(
            current,
            target,
            failed_from_state=failed_from,
            ai_fulltext_screening_consent=consent,
            papers=papers,
        )
        with self.conn:
            if target == DiscoveryState.FAILED_RETRYABLE and current != DiscoveryState.FAILED_RETRYABLE:
                self.set_meta("failed_from_state", current.value)
                self.set_meta("checkpoint_cursor", error_cursor)
            elif current == DiscoveryState.FAILED_RETRYABLE and target != DiscoveryState.FAILED_RETRYABLE:
                self.set_meta("failed_from_state", "")
                self.set_meta("checkpoint_cursor", "")
            self.set_meta("discovery_state", target.value)
        if export:
            self.export_revision(action_note)
        return target

    # ------------------------------------------------------------------
    # Protocols & Full Prompt Logging
    # ------------------------------------------------------------------

    def save_protocol(self, protocol_input: dict[str, Any]) -> EligibilityProtocol:
        row = self.conn.execute(
            "SELECT COALESCE(MAX(protocol_version), 0) AS max_v FROM eligibility_protocols"
        ).fetchone()
        next_ver = int(row["max_v"]) + 1
        payload = {**protocol_input, "protocol_version": next_ver, "actor_type": ActorType.AGENT_RELAY}
        protocol = EligibilityProtocol.model_validate(payload)
        with self.conn:
            self.conn.execute(
                "INSERT INTO eligibility_protocols(protocol_version, data_json, created_at) VALUES (?, ?, ?)",
                (protocol.protocol_version, protocol.model_dump_json(), protocol.created_at),
            )
            self.set_meta("active_protocol_version", str(protocol.protocol_version))
            self.set_meta("research_question", protocol.research_question)
            # Mark papers screened under an older protocol version as PENDING again
            if next_ver > 1:
                for p in self.list_papers():
                    if p.screening_protocol_version and p.screening_protocol_version < next_ver:
                        p.screening_decision = ScreeningDecision.PENDING
                        p.screening_stage = ScreeningStage.UNSCREENED
                        self._upsert_paper_no_export(p)
        self.transition_discovery_state(
            DiscoveryState.PROTOCOL_READY, action_note=f"save_protocol_v{next_ver}"
        )
        return protocol

    def get_active_protocol(self) -> EligibilityProtocol | None:
        ver = int(self.get_meta("active_protocol_version", "0") or 0)
        if ver <= 0:
            return None
        row = self.conn.execute(
            "SELECT data_json FROM eligibility_protocols WHERE protocol_version = ?", (ver,)
        ).fetchone()
        return EligibilityProtocol.model_validate_json(row["data_json"]) if row else None

    def save_prompt(self, prompt_text: str, purpose: str = "screening") -> PromptRecord:
        record = PromptRecord(prompt_text=prompt_text, prompt_sha256="", purpose=purpose)
        with self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO prompts(prompt_sha256, prompt_text, purpose, created_at) VALUES (?, ?, ?, ?)",
                (record.prompt_sha256, record.prompt_text, record.purpose, record.created_at),
            )
        return record

    def get_prompt(self, prompt_sha256: str) -> PromptRecord | None:
        row = self.conn.execute(
            "SELECT prompt_sha256, prompt_text, purpose, created_at FROM prompts WHERE prompt_sha256 = ?",
            (prompt_sha256,),
        ).fetchone()
        if not row:
            return None
        return PromptRecord(
            prompt_sha256=row["prompt_sha256"],
            prompt_text=row["prompt_text"],
            purpose=row["purpose"],
            created_at=row["created_at"],
        )

    # ------------------------------------------------------------------
    # Papers, Provenance, Assets, Screening & PRISMA 2020
    # ------------------------------------------------------------------

    def _upsert_paper_no_export(self, paper: PaperRecord) -> PaperRecord:
        paper.doi = normalize_doi(paper.doi) if paper.doi else None
        paper.updated_at = utc_now_iso()
        title_norm = normalize_title_key(paper.title)
        self.conn.execute(
            """
            INSERT INTO papers(
                paper_id, doi_norm, pmid, pmcid, title_norm, year,
                effective_priority, screening_decision, evidence_access_level, data_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(paper_id) DO UPDATE SET
                doi_norm=excluded.doi_norm,
                pmid=excluded.pmid,
                pmcid=excluded.pmcid,
                title_norm=excluded.title_norm,
                year=excluded.year,
                effective_priority=excluded.effective_priority,
                screening_decision=excluded.screening_decision,
                evidence_access_level=excluded.evidence_access_level,
                data_json=excluded.data_json,
                updated_at=excluded.updated_at
            """,
            (
                paper.paper_id,
                paper.doi,
                paper.pmid,
                paper.pmcid,
                title_norm,
                paper.year,
                paper.effective_priority.value,
                paper.screening_decision.value,
                paper.evidence_access_level.value,
                paper.model_dump_json(),
                paper.updated_at,
            ),
        )
        self.conn.execute("DELETE FROM papers_fts WHERE paper_id = ?", (paper.paper_id,))
        self.conn.execute(
            "INSERT INTO papers_fts(paper_id, title, abstract, authors, journal) VALUES (?, ?, ?, ?, ?)",
            (
                paper.paper_id,
                paper.title,
                paper.abstract,
                ", ".join(paper.authors),
                paper.journal,
            ),
        )
        return paper

    def save_paper(self, paper: PaperRecord, *, action_note: str = "save_paper") -> PaperRecord:
        with self.conn:
            self._upsert_paper_no_export(paper)
        self.export_revision(action_note)
        return paper

    def get_paper(self, paper_id: str) -> PaperRecord | None:
        row = self.conn.execute("SELECT data_json FROM papers WHERE paper_id = ?", (paper_id,)).fetchone()
        return PaperRecord.model_validate_json(row["data_json"]) if row else None

    def list_papers(self) -> list[PaperRecord]:
        rows = self.conn.execute(
            "SELECT data_json FROM papers ORDER BY effective_priority ASC, COALESCE(year, 0) DESC, paper_id ASC"
        ).fetchall()
        return [PaperRecord.model_validate_json(r["data_json"]) for r in rows]

    def add_provenance_no_export(self, prov: PaperProvenance) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO paper_provenance(
                provenance_id, paper_id, provider_id, source_name, query_or_report_id, data_json, discovered_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                prov.provenance_id,
                prov.paper_id,
                prov.provider_id,
                prov.source_name,
                prov.query_or_report_id,
                prov.model_dump_json(),
                prov.discovered_at,
            ),
        )

    def list_provenance(self, paper_id: str | None = None) -> list[PaperProvenance]:
        if paper_id:
            rows = self.conn.execute(
                "SELECT data_json FROM paper_provenance WHERE paper_id = ? ORDER BY discovered_at ASC",
                (paper_id,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT data_json FROM paper_provenance ORDER BY discovered_at ASC"
            ).fetchall()
        return [PaperProvenance.model_validate_json(r["data_json"]) for r in rows]

    def add_asset_no_export(self, asset: DocumentAsset) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO document_assets(
                asset_id, paper_id, asset_role, sha256, relative_path, data_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                asset.asset_id,
                asset.paper_id,
                asset.asset_role.value,
                asset.sha256,
                asset.relative_path,
                asset.model_dump_json(),
                asset.created_at,
            ),
        )

    def list_assets(self, paper_id: str | None = None) -> list[DocumentAsset]:
        if paper_id:
            rows = self.conn.execute(
                "SELECT data_json FROM document_assets WHERE paper_id = ? ORDER BY created_at ASC",
                (paper_id,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT data_json FROM document_assets ORDER BY created_at ASC"
            ).fetchall()
        return [DocumentAsset.model_validate_json(r["data_json"]) for r in rows]

    def record_download_attempt_no_export(
        self,
        paper_id: str,
        source_channel: str,
        url: str,
        outcome: str,
        error_detail: str = "",
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO download_attempts(attempt_id, paper_id, source_channel, url, outcome, error_detail, attempted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"dl_{uuid.uuid4().hex[:12]}",
                paper_id,
                source_channel,
                url,
                outcome,
                error_detail,
                utc_now_iso(),
            ),
        )

    def record_search_run_no_export(
        self,
        *,
        run_id: str,
        provider_id: str,
        source_name: str,
        query_text: str,
        filters: dict[str, Any],
        result_count: int,
        status: str = "ok",
        error_text: str = "",
    ) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO search_runs(
                run_id, provider_id, source_name, query_text, filters_json, result_count, status, error_text, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                provider_id,
                source_name,
                query_text,
                json.dumps(filters, ensure_ascii=False),
                result_count,
                status,
                error_text,
                utc_now_iso(),
            ),
        )

    def record_discovery_report_no_export(
        self,
        *,
        report_id: str,
        source_tool: str,
        filename: str,
        fmt: str,
        sha256: str,
        extracted_ref_count: int,
        claims: list[DiscoveryClaim],
    ) -> None:
        now = utc_now_iso()
        self.conn.execute(
            """
            INSERT OR REPLACE INTO discovery_reports(
                report_id, source_tool, filename, format, sha256, extracted_ref_count, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (report_id, source_tool, filename, fmt, sha256, extracted_ref_count, now),
        )
        for claim in claims:
            self.conn.execute(
                "INSERT OR REPLACE INTO discovery_claims(claim_id, report_id, data_json, created_at) VALUES (?, ?, ?, ?)",
                (claim.claim_id, report_id, claim.model_dump_json(), claim.created_at),
            )

    def register_local_non_doi_paper(
        self,
        *,
        title: str,
        authors: list[str],
        year: int | None,
        journal: str,
        source_file: Path,
        priority: PriorityTier = PriorityTier.P2,
        notes: str = "",
    ) -> PaperRecord:
        """Registers a non-DOI local paper (e.g. Vietnamese journal). Mandatory real file -> PENDING_HUMAN_CONFIRMATION."""
        if not source_file.is_file():
            raise ValueError(
                "Non-DOI local papers MUST attach an existing source file; ghost entries without a file are prohibited."
            )
        from ..domain.enums import AssetRole

        digest, rel_path, size = self.vault.store_file(source_file)
        paper_id = f"local_{digest[:12]}"
        paper = PaperRecord(
            paper_id=paper_id,
            title=title,
            authors=authors,
            year=year,
            journal=journal,
            metadata_verification_status=MetadataVerificationStatus.PENDING_HUMAN_CONFIRMATION,
            screening_stage=ScreeningStage.TITLE_ABSTRACT,
            screening_decision=ScreeningDecision.INCLUDED,
            priority=priority,
            priority_rationale="Tài liệu địa phương kèm tệp gốc, chờ người nghiên cứu ký xác nhận.",
            evidence_access_level=EvidenceAccessLevel.L3_PARTIAL_OR_SUPPLEMENT,
            download_status=DownloadStatus.IMPORTED_MANUALLY,
            ai_cloud_permitted=False,
            notes=notes,
        )
        asset = DocumentAsset(
            asset_id=f"ast_{uuid.uuid4().hex[:10]}",
            paper_id=paper_id,
            asset_role=AssetRole.LOCAL_SOURCE_DOCUMENT,
            relative_path=rel_path,
            sha256=digest,
            byte_size=size,
            source_origin=str(source_file.name),
        )
        prov = PaperProvenance(
            provenance_id=f"prv_{uuid.uuid4().hex[:10]}",
            paper_id=paper_id,
            provider_id="manual_local",
            source_name="local_file_import",
            raw_reference=title,
        )
        with self.conn:
            self._upsert_paper_no_export(paper)
            self.add_asset_no_export(asset)
            self.add_provenance_no_export(prov)
        self.export_revision("register_local_non_doi_paper")
        return paper

    def compute_prisma_counts(self) -> PrismaCounts:
        prov_rows = self.conn.execute(
            "SELECT provider_id, COUNT(*) AS cnt FROM paper_provenance GROUP BY provider_id"
        ).fetchall()
        prov_by_type = {str(r["provider_id"]): int(r["cnt"]) for r in prov_rows}
        total_raw_hits = sum(prov_by_type.values())
        from_ai = sum(v for k, v in prov_by_type.items() if k.endswith("_report"))
        from_bib = sum(v for k, v in prov_by_type.items() if k in {"ris_import", "bibtex_import", "nbib_import"})
        from_db = total_raw_hits - from_ai - from_bib

        papers = self.list_papers()
        unique_count = len(papers)
        duplicates_removed = max(0, total_raw_hits - unique_count)

        screened_ta = [p for p in papers if p.screening_stage != ScreeningStage.UNSCREENED]
        excluded_ta = [
            p
            for p in screened_ta
            if p.screening_stage == ScreeningStage.TITLE_ABSTRACT
            and p.screening_decision == ScreeningDecision.EXCLUDED
        ]
        sought = [
            p
            for p in screened_ta
            if not (
                p.screening_stage == ScreeningStage.TITLE_ABSTRACT
                and p.screening_decision == ScreeningDecision.EXCLUDED
            )
            and p.screening_decision != ScreeningDecision.PENDING
            or p.screening_stage == ScreeningStage.FULLTEXT
        ]
        # More exact reconciliation:
        # Every paper screened at T/A that was NOT excluded at T/A and is not still T/A-PENDING is sought for retrieval:
        sought = [
            p
            for p in papers
            if p.screening_stage in {ScreeningStage.TITLE_ABSTRACT, ScreeningStage.FULLTEXT}
            and not (
                p.screening_stage == ScreeningStage.TITLE_ABSTRACT
                and p.screening_decision in {ScreeningDecision.EXCLUDED, ScreeningDecision.PENDING}
            )
        ]
        not_retrieved = [
            p for p in sought if p.evidence_access_level != EvidenceAccessLevel.L4_FULLTEXT_VALIDATED
        ]
        retrieved_l4 = [
            p for p in sought if p.evidence_access_level == EvidenceAccessLevel.L4_FULLTEXT_VALIDATED
        ]
        awaiting_ft = [
            p
            for p in retrieved_l4
            if p.screening_stage != ScreeningStage.FULLTEXT
            or p.screening_decision == ScreeningDecision.PENDING
        ]
        assessed_ft = [
            p
            for p in retrieved_l4
            if p.screening_stage == ScreeningStage.FULLTEXT
            and p.screening_decision in {ScreeningDecision.INCLUDED, ScreeningDecision.EXCLUDED}
        ]
        excluded_ft = [p for p in assessed_ft if p.screening_decision == ScreeningDecision.EXCLUDED]
        ft_reasons: dict[str, int] = {}
        for p in excluded_ft:
            code = p.exclusion_reason_code.value if p.exclusion_reason_code else ExclusionReasonCode.OTHER.value
            ft_reasons[code] = ft_reasons.get(code, 0) + 1

        # Included reports: fulltext-included + explicitly accepted abstract-only P1s (or T/A included awaiting FT)
        included_reports = [
            p
            for p in papers
            if (
                p.screening_stage == ScreeningStage.FULLTEXT
                and p.screening_decision == ScreeningDecision.INCLUDED
            )
            or (
                p.p1_missing_resolution == P1MissingResolution.ACCEPT_ABSTRACT_ONLY_WITH_LIMITATION
                and p.screening_decision != ScreeningDecision.EXCLUDED
            )
        ]
        cohort_keys = {
            p.cohort_cluster_id if p.cohort_cluster_id else p.paper_id for p in included_reports
        }
        audit_sample_cnt = sum(1 for p in papers if p.is_exclusion_audit_sample)

        return PrismaCounts(
            records_identified=total_raw_hits,
            records_from_databases=from_db,
            records_from_ai_reports=from_ai,
            records_from_bibliographic_imports=from_bib,
            duplicates_removed=duplicates_removed,
            records_screened_title_abstract=len(screened_ta),
            records_excluded_title_abstract=len(excluded_ta),
            reports_sought_for_retrieval=len(sought),
            reports_not_retrieved=len(not_retrieved),
            reports_assessed_fulltext=len(assessed_ft),
            reports_awaiting_fulltext_screening=len(awaiting_ft),
            reports_excluded_fulltext=len(excluded_ft),
            fulltext_exclusion_reasons=ft_reasons,
            reports_included_total=len(included_reports),
            studies_included_independent_cohorts=len(cohort_keys),
            exclusion_audit_sample_count=audit_sample_cnt,
        )

    def compute_provider_provenance_matrix(self) -> dict[str, dict[str, int]]:
        all_prov = self.list_provenance()
        papers_by_id = {p.paper_id: p for p in self.list_papers()}
        papers_to_providers: dict[str, set[str]] = {}
        for prv in all_prov:
            papers_to_providers.setdefault(prv.paper_id, set()).add(prv.provider_id)

        stats: dict[str, dict[str, int]] = {}
        for prv in all_prov:
            bucket = stats.setdefault(
                prv.provider_id,
                {
                    "raw_mentions": 0,
                    "unique_papers_found": 0,
                    "exclusive_papers": 0,
                    "exclusive_p1": 0,
                    "unverified_or_drift": 0,
                    "fulltext_l4_available": 0,
                },
            )
            bucket["raw_mentions"] += 1

        for pid, providers in papers_to_providers.items():
            paper = papers_by_id.get(pid)
            if not paper:
                continue
            is_exclusive = len(providers) == 1
            is_drift_or_ghost = paper.metadata_verification_status in {
                MetadataVerificationStatus.METADATA_DRIFT,
                MetadataVerificationStatus.UNVERIFIED_GHOST,
            }
            is_l4 = paper.evidence_access_level == EvidenceAccessLevel.L4_FULLTEXT_VALIDATED
            for prov_id in providers:
                bucket = stats[prov_id]
                bucket["unique_papers_found"] += 1
                if is_exclusive:
                    bucket["exclusive_papers"] += 1
                    if paper.effective_priority == PriorityTier.P1:
                        bucket["exclusive_p1"] += 1
                if is_drift_or_ghost:
                    bucket["unverified_or_drift"] += 1
                if is_l4:
                    bucket["fulltext_l4_available"] += 1
        return stats
