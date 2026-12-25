"""Keep automatic workspace discovery away from the user's projects."""

import pytest


@pytest.fixture(autouse=True)
def isolated_medlit_paths(tmp_path, monkeypatch):
    # An explicit workspaces_root adds a search location, it does not replace the defaults.
    for name in ("MEDLIT_PROJECTS_ROOT", "MEDLIT_HOME", "MEDLIT_LOCAL_DB_ROOT"):
        monkeypatch.setenv(name, str(tmp_path / name))
