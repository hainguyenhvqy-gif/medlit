"""Export a named project collection in the Zotero RDF exchange format."""
from pathlib import Path
import xml.etree.ElementTree as ET
from urllib.parse import quote

from .library import csl_item, write_generated

NS = {
    "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "bib": "http://purl.org/net/biblio#",
    "dc": "http://purl.org/dc/elements/1.1/",
    "dcterms": "http://purl.org/dc/terms/",
    "foaf": "http://xmlns.com/foaf/0.1/",
    "prism": "http://prismstandard.org/namespaces/1.2/basic/",
    "z": "http://www.zotero.org/namespaces/export#",
}


def tag(name):
    prefix, local = name.split(":")
    return f"{{{NS[prefix]}}}{local}"


def write_collection(path: Path, title: str, papers) -> None:
    for prefix, uri in NS.items():
        ET.register_namespace(prefix, uri)

    def element(parent, name, text=None, **attrs):
        node = ET.SubElement(parent, tag(name), {tag("rdf:" + k): v for k, v in attrs.items()})
        if text is not None:
            node.text = str(text)
        return node

    root = ET.Element(tag("rdf:RDF"))
    collection = element(root, "z:Collection", about="#project")
    element(collection, "dc:title", title)
    for p in papers:
        ref = "#item_" + quote(p.paper_id, safe="")
        element(collection, "dcterms:hasPart", resource=ref)
        article = element(root, "bib:Article", about=ref)
        element(article, "z:itemType", "journalArticle")
        element(article, "dc:title", p.title)
        if p.year:
            element(article, "dc:date", p.year)
        if p.pages or p.article_number:
            element(article, "bib:pages", p.pages or p.article_number)
        journal = element(element(article, "dcterms:isPartOf"), "bib:Journal")
        for name, value in (("dc:title", p.journal), ("prism:volume", p.volume), ("prism:number", p.issue),
                            ("dc:identifier", f"DOI {p.doi}" if p.doi else "")):
            if value:
                element(journal, name, value)
        if p.pmid:
            element(article, "dc:description", "PMID: " + p.pmid)
        if p.publisher_url:
            element(element(element(article, "dc:identifier"), "dcterms:URI"), "rdf:value", p.publisher_url)
        if p.authors:
            sequence = element(element(article, "bib:authors"), "rdf:Seq")
            for author in csl_item(p).get("author", []):
                person = element(element(sequence, "rdf:li"), "foaf:Person")
                element(person, "foaf:surname", author.get("family") or author.get("literal"))
                if author.get("given"):
                    element(person, "foaf:givenName", author["given"])
    ET.indent(root)
    write_generated(path, ET.tostring(root, encoding="unicode", xml_declaration=True))
