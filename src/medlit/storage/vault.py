"""Content-addressable immutable full-text & supplement vault using POSIX relative paths."""

from __future__ import annotations

import hashlib
import os
import uuid
from pathlib import Path


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


class DocumentVault:
    """Stores PDFs, JATS XMLs, and supplementary files immutably by SHA-256."""

    def __init__(self, workspace_dir: Path) -> None:
        self.workspace_dir = workspace_dir.resolve()
        self.vault_dir = self.workspace_dir / "vault"
        self.vault_dir.mkdir(parents=True, exist_ok=True)

    def store_bytes(self, data: bytes, suffix: str = ".pdf") -> tuple[str, str, int]:
        """Stores bytes atomically in vault/<sha256><suffix>. Returns (sha256, relative_posix_path, byte_size)."""
        clean_suffix = suffix if suffix.startswith(".") else f".{suffix}"
        digest = sha256_bytes(data)
        folder = self.vault_dir / "pdf" if clean_suffix.lower() == ".pdf" else self.vault_dir
        if folder.resolve() != folder or Path(clean_suffix).name != clean_suffix:
            raise ValueError("Invalid vault location")
        folder.mkdir(exist_ok=True)
        target = folder / f"{digest}{clean_suffix}"
        if not target.is_file():
            tmp = folder / f".tmp-{uuid.uuid4().hex}{clean_suffix}"
            try:
                tmp.write_bytes(data)
                os.replace(tmp, target)
            finally:
                if tmp.exists():
                    tmp.unlink(missing_ok=True)
        rel_posix = target.relative_to(self.workspace_dir).as_posix()
        return digest, rel_posix, len(data)

    def is_asset_location(self, path: Path) -> bool:
        # Older projects stored PDFs next to XML in vault/.
        return path.parent == self.vault_dir or (
            path.parent == self.vault_dir / "pdf" and path.suffix.lower() == ".pdf"
        )

    def store_file(self, source_file: Path, suffix: str | None = None) -> tuple[str, str, int]:
        ext = suffix or source_file.suffix.lower() or ".bin"
        data = source_file.read_bytes()
        return self.store_bytes(data, suffix=ext)

    def resolve_relative(self, relative_posix_path: str) -> Path:
        candidate = (self.workspace_dir / Path(relative_posix_path)).resolve()
        if not candidate.is_relative_to(self.workspace_dir):
            raise ValueError(f"Path traversal blocked outside workspace: {relative_posix_path}")
        return candidate

    def verify_integrity(self, relative_posix_path: str, expected_sha256: str) -> bool:
        target = self.resolve_relative(relative_posix_path)
        if not target.is_file():
            return False
        return sha256_file(target) == expected_sha256
