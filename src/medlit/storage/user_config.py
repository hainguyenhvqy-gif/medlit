"""User configuration, machine identity, and OS-local storage paths (outside workspace & Git)."""

from __future__ import annotations

import os
import sys
import tomllib
import re
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import tomli_w


def get_projects_root() -> Path:
    override = os.environ.get("MEDLIT_PROJECTS_ROOT")
    if override:
        return Path(override).expanduser().resolve()
    base = Path("D:/") if sys.platform == "win32" and Path("D:/").is_dir() else Path.home()
    return base / "MedLit" / "projects"


def project_directory(title: str, root: Path | None = None) -> Path:
    ascii_name = unicodedata.normalize("NFKD", title.lower().replace("đ", "d")).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_name).strip("-")[:64].rstrip("-") or "nghien-cuu"
    if slug in {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}:
        slug = "project-" + slug
    return (root or get_projects_root()).expanduser().resolve() / slug


def get_medlit_home() -> Path:
    override = os.environ.get("MEDLIT_HOME")
    if override:
        path = Path(override).expanduser().resolve()
    else:
        path = (Path.home() / ".medlit").resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_local_db_root() -> Path:
    override = os.environ.get("MEDLIT_LOCAL_DB_ROOT")
    if override:
        root = Path(override).expanduser().resolve()
    elif sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        root = (Path(local_app) / "MedLit" / "workspaces").resolve()
    elif sys.platform == "darwin":
        root = (Path.home() / "Library" / "Application Support" / "MedLit" / "workspaces").resolve()
    else:
        xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
        root = (Path(xdg) / "medlit" / "workspaces").resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def get_machine_id() -> str:
    env_mid = os.environ.get("MEDLIT_MACHINE_ID", "").strip()
    if env_mid:
        return env_mid
    home = get_medlit_home()
    mid_file = home / "machine_id"
    if mid_file.is_file():
        val = mid_file.read_text(encoding="utf-8").strip()
        if val:
            return val
    generated = "m_" + uuid.uuid4().hex[:10]
    tmp = mid_file.with_suffix(".tmp")
    tmp.write_text(generated, encoding="utf-8")
    os.replace(tmp, mid_file)
    return generated


def _read_dotenv_fallback() -> dict[str, str]:
    env_file = Path.home() / ".env"
    values: dict[str, str] = {}
    if not env_file.is_file():
        return values
    try:
        for raw_line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            values[key.strip()] = val.strip().strip("'\"")
    except OSError:
        pass
    return values


@dataclass
class UserConfig:
    unpaywall_email: str = ""
    openalex_api_key: str = ""
    ncbi_api_key: str = ""
    semantic_scholar_api_key: str = ""
    zotero_data_dir: str = ""
    token_cost_per_1m_input_usd: float = 2.50
    token_cost_per_1m_output_usd: float = 10.00

    @classmethod
    def load(cls) -> UserConfig:
        home = get_medlit_home()
        cfg_path = home / "config.toml"
        raw: dict[str, Any] = {}
        if cfg_path.is_file():
            try:
                raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
            except Exception:
                raw = {}
        dotenv = _read_dotenv_fallback()

        def pick(toml_key: str, *env_keys: str, default: Any = "") -> Any:
            for ek in env_keys:
                if os.environ.get(ek):
                    return os.environ[ek]
            if raw.get(toml_key):
                return raw[toml_key]
            for ek in env_keys:
                if dotenv.get(ek):
                    return dotenv[ek]
            return default

        default_zotero = str(Path.home() / "Zotero") if (Path.home() / "Zotero").is_dir() else ""
        return cls(
            unpaywall_email=str(
                pick(
                    "unpaywall_email",
                    "UNPAYWALL_EMAIL",
                    "PAPER_SEARCH_MCP_UNPAYWALL_EMAIL",
                    "PAPER_SEARCH_CONTACT_EMAIL",
                )
            ).strip(),
            openalex_api_key=str(pick("openalex_api_key", "OPENALEX_API_KEY")).strip(),
            ncbi_api_key=str(pick("ncbi_api_key", "NCBI_API_KEY", "PUBMED_API_KEY")).strip(),
            semantic_scholar_api_key=str(
                pick("semantic_scholar_api_key", "SEMANTIC_SCHOLAR_API_KEY")
            ).strip(),
            zotero_data_dir=str(pick("zotero_data_dir", "MEDLIT_ZOTERO_DIR", default=default_zotero)).strip(),
            token_cost_per_1m_input_usd=float(raw.get("token_cost_per_1m_input_usd", 2.50)),
            token_cost_per_1m_output_usd=float(raw.get("token_cost_per_1m_output_usd", 10.00)),
        )

    def save(self) -> Path:
        home = get_medlit_home()
        cfg_path = home / "config.toml"
        data = {
            "unpaywall_email": self.unpaywall_email,
            "openalex_api_key": self.openalex_api_key,
            "ncbi_api_key": self.ncbi_api_key,
            "semantic_scholar_api_key": self.semantic_scholar_api_key,
            "zotero_data_dir": self.zotero_data_dir,
            "token_cost_per_1m_input_usd": self.token_cost_per_1m_input_usd,
            "token_cost_per_1m_output_usd": self.token_cost_per_1m_output_usd,
        }
        tmp = cfg_path.with_suffix(".toml.tmp")
        tmp.write_bytes(tomli_w.dumps(data).encode("utf-8"))
        os.replace(tmp, cfg_path)
        return cfg_path

    def apply_to_environ_for_subsystems(self) -> None:
        """Exports non-secret / API configuration variables expected by paper-search-mcp."""
        if self.unpaywall_email:
            os.environ["UNPAYWALL_EMAIL"] = self.unpaywall_email
            os.environ["PAPER_SEARCH_MCP_UNPAYWALL_EMAIL"] = self.unpaywall_email
        if self.openalex_api_key:
            os.environ["OPENALEX_API_KEY"] = self.openalex_api_key
        if self.ncbi_api_key:
            os.environ["NCBI_API_KEY"] = self.ncbi_api_key
        if self.semantic_scholar_api_key:
            os.environ["SEMANTIC_SCHOLAR_API_KEY"] = self.semantic_scholar_api_key
