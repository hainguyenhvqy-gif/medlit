"""Install the MedLit skill in native and shared Agent Skills directories."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from ..integrations.paper_search_adapter import SciHubForbiddenError
from ..storage.user_config import UserConfig, get_local_db_root, get_machine_id, get_medlit_home


def repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def medlit_executable_command() -> list[str]:
    root = repo_root()
    if sys.platform == "win32":
        venv_exe = root / ".venv" / "Scripts" / "medlit.exe"
    else:
        venv_exe = root / ".venv" / "bin" / "medlit"
    if venv_exe.is_file():
        return [str(venv_exe)]
    return ["uv", "--directory", str(root), "run", "medlit"]


def default_skill_targets(home_dir: Path | None = None) -> dict[str, Path]:
    home = (home_dir or Path.home()).expanduser().resolve()
    targets: dict[str, Path] = {
        # Codex and DeepSeek Harness both discover this user-level directory.
        "agents_open_standard": home / ".agents" / "skills" / "medlit",
        "antigravity_global": home / ".gemini" / "config" / "skills" / "medlit",
        "claude_code": home / ".claude" / "skills" / "medlit",
    }
    if (home / ".codex").exists():
        targets["codex_legacy"] = home / ".codex" / "skills" / "medlit"
    return targets


def install_global_skill(
    *,
    selected_targets: list[str] | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    root = repo_root()
    src_skill = root / "SKILL.md"
    src_refs = root / "references"
    if not src_skill.is_file():
        raise FileNotFoundError(f"Missing master SKILL.md at {src_skill}")

    targets = default_skill_targets(home_dir=home_dir)
    unknown = set(selected_targets or ()) - targets.keys() - {"all"}
    if unknown:
        raise ValueError("Unknown skill targets: " + ", ".join(sorted(unknown)))
    cmd = medlit_executable_command()
    cmd_str = f'"{cmd[0]}"' if len(cmd) == 1 else " ".join(f'"{c}"' if " " in c else c for c in cmd)

    installed: dict[str, str] = {}
    for name, dest_dir in targets.items():
        if selected_targets and name not in selected_targets and "all" not in selected_targets:
            continue
        dest_dir.mkdir(parents=True, exist_ok=True)

        if src_refs.is_dir():
            shutil.copytree(src_refs, dest_dir / "references", dirs_exist_ok=True)

        raw_md = src_skill.read_text(encoding="utf-8")
        (dest_dir / "SKILL.md").write_text(raw_md.replace("{{MEDLIT_EXEC}}", cmd_str), encoding="utf-8")

        (dest_dir / "launcher.json").write_text(
            json.dumps(
                {"target": name, "repo_root": str(root), "command": cmd},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        installed[name] = str(dest_dir / "SKILL.md")

    return {"installed_targets": installed, "medlit_command": cmd}


def run_skill_doctor(home_dir: Path | None = None) -> dict[str, Any]:
    cfg = UserConfig.load()
    targets = default_skill_targets(home_dir=home_dir)
    target_checks: dict[str, dict[str, Any]] = {}

    for name, dest_dir in targets.items():
        sk_path = dest_dir / "SKILL.md"
        exists = sk_path.is_file()
        has_frontmatter = False
        has_launcher = False
        if exists:
            txt = sk_path.read_text(encoding="utf-8", errors="ignore")
            has_frontmatter = txt.startswith("---\n") and "name: medlit" in txt[:300]
            has_launcher = "{{MEDLIT_EXEC}}" not in txt
        target_checks[name] = {
            "path": str(sk_path),
            "installed": exists,
            "valid_frontmatter": has_frontmatter,
            "resolved_launcher": has_launcher,
            "discoverable": exists and has_frontmatter and has_launcher,
        }

    # Verify Sci-Hub kill switch is genuinely active
    scihub_blocked = False
    try:
        from paper_search_mcp.academic_platforms.sci_hub import SciHubFetcher

        SciHubFetcher()
    except SciHubForbiddenError:
        scihub_blocked = True
    except Exception:
        scihub_blocked = False

    zotero_ok = bool(cfg.zotero_data_dir and (Path(cfg.zotero_data_dir) / "zotero.sqlite").is_file())
    return {
        "medlit_home": str(get_medlit_home()),
        "local_db_root": str(get_local_db_root()),
        "machine_id": get_machine_id(),
        "unpaywall_email_configured": bool(cfg.unpaywall_email),
        "openalex_api_key_configured": bool(cfg.openalex_api_key),
        "ncbi_api_key_configured": bool(cfg.ncbi_api_key),
        "semantic_scholar_api_key_configured": bool(cfg.semantic_scholar_api_key),
        "zotero_local_library_detected": zotero_ok,
        "scihub_kill_switch_active": scihub_blocked,
        "skill_targets": target_checks,
        "all_installed_targets_discoverable": all(
            v["discoverable"] for v in target_checks.values() if v["installed"]
        )
        and any(v["installed"] for v in target_checks.values()),
    }
