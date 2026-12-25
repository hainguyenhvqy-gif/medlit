import json
from pathlib import Path
import sqlite3
import xml.etree.ElementTree as ET
from zipfile import ZipFile

import pytest
from docx import Document

from medlit.domain.models import PaperRecord
from medlit.interfaces.cli import main
from medlit.outputs.manuscript import render_word
from medlit.storage.database import MedLitWorkspace


def test_plan_and_confirm_project(tmp_path, monkeypatch, capsys):
    for name in ("MEDLIT_HOME", "MEDLIT_LOCAL_DB_ROOT", "MEDLIT_PROJECTS_ROOT"):
        monkeypatch.setenv(name, str(tmp_path / name))
    options = ["--title", "Đề tài PET/CT"]
    assert main(["workspace", "plan", *options]) == 0
    path = Path(json.loads(capsys.readouterr().out)["path"])
    assert path.name == "de-tai-pet-ct" and not path.parent.exists()
    assert main(["workspace", "create", *options, "--confirmed-path", str(tmp_path)]) == 1
    assert not path.exists()
    args = ["workspace", "create", *options, "--confirmed-path", str(path)]
    assert main(args) == 0
    meta = (path / "workspace.json").read_bytes()
    assert (path / "vault/pdf").is_dir() and (path / "reports").is_dir()
    assert (path / "library/zotero.rdf").is_file()
    assert main(args) == 1 and (path / "workspace.json").read_bytes() == meta


def test_library_and_editable_word(tmp_path, monkeypatch):
    for name in ("MEDLIT_HOME", "MEDLIT_LOCAL_DB_ROOT"):
        monkeypatch.setenv(name, str(tmp_path / name))
    ws = MedLitWorkspace.init_workspace(tmp_path / "project", slug="unit", title="Test")
    try:
        paper = PaperRecord(paper_id="paper_a", title="Synthetic source", authors=["Alpha, An"],
                            year=2020, pages="3-8", issue="1", volume="2", doi="10.5555/test",
                            screening_decision="INCLUDED", metadata_verification_status="VERIFIED_ACADEMIC")
        ws.save_paper(paper)
        lib = ws.workspace_dir / "library"
        assert ET.parse(lib / "endnote.xml").findtext(".//electronic-resource-num") == paper.doi
        rdf = ET.parse(lib / "zotero.rdf")
        assert rdf.find(".//{http://purl.org/dc/terms/}hasPart").get(
            "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}resource") == "#item_paper_a"
        data = json.loads((lib / "references.json").read_text(encoding="utf-8"))
        assert data[0]["volume"] == "2"
        path = ws.workspace_dir / "reports" / "draft.md"
        path.write_text("A [@paper_a]. Another [@paper_a, p. 4].", encoding="utf-8")
        first = render_word(ws, path)
        before = Path(first["docx"]).read_bytes()
        assert first["embedded"] == ["paper_a"] and first["linked"] == 0
        zot = tmp_path / "zotero"
        zot.mkdir()
        db = sqlite3.connect(zot / "zotero.sqlite")
        db.executescript("""
            CREATE TABLE settings(setting,key,value);
            INSERT INTO settings VALUES ('account','userID','123456');
            CREATE TABLE items(itemID,key,libraryID);
            INSERT INTO items VALUES(5,'ABCDEFGH',1);
            CREATE TABLE libraries(libraryID,type);
            INSERT INTO libraries VALUES(1,'user');
            CREATE TABLE groups(libraryID,groupID);
            CREATE TABLE itemData(itemID,fieldID,valueID);
            INSERT INTO itemData VALUES(5,1,1);
            CREATE TABLE fields(fieldID,fieldName);
            INSERT INTO fields VALUES(1,'DOI');
            CREATE TABLE itemDataValues(valueID,value);
            INSERT INTO itemDataValues VALUES(1,'10.5555/test');
            CREATE TABLE deletedItems(itemID);
        """)
        db.close()
        data[0]["page"] = "3-9"
        changes = lib / "corrected.json"
        changes.write_text(json.dumps(data), encoding="utf-8")
        second = render_word(ws, path, zotero_data=zot, bibliography=changes)
        assert first["docx"] != second["docx"] and Path(first["docx"]).read_bytes() == before
        assert second["linked"] == 1
        with ZipFile(second["docx"]) as doc:
            props = doc.read("docProps/custom.xml")
            assert b"ZOTERO_PREF_1" in props
            xml = ET.fromstring(doc.read("word/document.xml"))
            code = "".join(n.text or "" for n in xml.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}instrText"))
            parts = code.split(" ADDIN ZOTERO_ITEM CSL_CITATION ")[1:]
            assert len(parts) == 2 and "ADDIN ZOTERO_BIBL " in code
            item = json.loads(parts[1].split(" ADDIN ZOTERO_BIBL ")[0])["citationItems"][0]
            assert item["locator"] == "4" and item["itemData"]["page"] == "3-9"
            assert item["uris"] == ["http://zotero.org/users/123456/items/ABCDEFGH"]
        assert any("3-9" in p.text for p in Document(second["docx"]).paragraphs)
        path.write_text("A [@missing].", encoding="utf-8")
        with pytest.raises(ValueError, match="missing"):
            render_word(ws, path)
    finally:
        ws.close()
