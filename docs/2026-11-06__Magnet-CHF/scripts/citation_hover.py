#!/usr/bin/env python3
r"""Add invisible Okular citation previews to an ordinary BibLaTeX PDF.

Run after XeLaTeX/Biber. Existing \cite commands and their links are unchanged.
Biber is the sole parser for references.bib, avoiding a parallel BibTeX parser.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

try:
    import pymupdf as fitz
except ImportError:
    sys.exit("Citation previews require PyMuPDF: python3 -m pip install pymupdf")

BIBLATEX_XML = "{http://biblatex-biber.sourceforge.net/biblatexml}"
CITATION_LINK = re.compile(r"^cite\.[^@]+@(.+)$")
SUPERSCRIPTS = str.maketrans("0123456789+-", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻")


def plain(value: str) -> str:
    """Flatten the small amount of TeX markup retained in Biber's XML."""
    value = re.sub(r"\$?\^\{([0-9+-]+)\}\$?", lambda m: m[1].translate(SUPERSCRIPTS), value)
    value = re.sub(r"\\(?:texttt|textsc|textbf|emph|mathrm|textit)\s*\{([^{}]*)\}", r"\1", value)
    value = re.sub(r"\\(?:ce)\s*\{([^{}]*)\}", r"\1", value)
    value = re.sub(r"\\([A-Za-z]+)\b", r"\1", value)
    return " ".join(value.replace("{", "").replace("}", "").replace("$", "").split())


def field(entry: ET.Element, name: str) -> str:
    elem = entry.find(BIBLATEX_XML + name)
    return plain(" ".join(elem.itertext())) if elem is not None else ""


def authors(entry: ET.Element) -> str:
    container = entry.find(f"{BIBLATEX_XML}names[@type='author']")
    if container is None:
        container = entry.find(f"{BIBLATEX_XML}names[@type='editor']")
    if container is None:
        return ""
    names: list[str] = []
    more = False
    for name in container.findall(BIBLATEX_XML + "name"):
        parts = {part.get("type"): plain(part.text or "") for part in name.findall(BIBLATEX_XML + "namepart")}
        name_text = " ".join(filter(None, (parts.get("given", ""), parts.get("prefix", ""), parts.get("family", ""))))
        if name_text.lower() == "others":
            more = True
            break
        if name_text:
            names.append(name_text)
    return ", ".join(names[:3]) + (", et al." if more or len(names) > 3 else "")


def preview(entry: ET.Element) -> str:
    """Short complete reference, taken from Biber-normalized source fields."""
    title = field(entry, "title")
    if not title:
        raise ValueError(f"Bibliography entry {entry.get('id')} has no title")
    date = field(entry, "date")
    year = date[:4] if date else "n.d."
    names = authors(entry)
    head = f"{names} ({year})." if names else f"({year})."
    venue = next((field(entry, name) for name in ("journaltitle", "booktitle", "publisher", "institution") if field(entry, name)), "")
    volume = field(entry, "volume")
    number = field(entry, "number")
    pages = field(entry, "pages") or field(entry, "eid")
    extra = f"{volume}({number})" if volume and number else volume
    if pages:
        extra = ", ".join(filter(None, (extra, pages)))
    venue = ", ".join(filter(None, (venue, extra)))
    identifier = field(entry, "doi")
    link = "DOI: " + identifier if identifier else field(entry, "url")
    return " ".join(f"{item.rstrip('.')}." for item in (head, title, venue, link) if item)


def read_bibliography(path: Path) -> dict[str, str]:
    with tempfile.TemporaryDirectory(prefix="biblatex-hover-") as tmp:
        xml_file = Path(tmp) / "references.xml"
        command = ["biber", "--tool", "--output-format=biblatexml", "--no-bltxml-schema", f"--output-file={xml_file}", str(path.resolve())]
        result = subprocess.run(command, cwd=tmp, capture_output=True, text=True, check=False)
        if result.returncode:
            raise RuntimeError(f"Biber could not parse {path}:\n{result.stdout}\n{result.stderr}")
        root = ET.parse(xml_file).getroot()
    return {entry.get("id"): preview(entry) for entry in root.findall(BIBLATEX_XML + "entry")}


def annotate(source: Path, bibliography: dict[str, str], destination: Path) -> int:
    if source.resolve() == destination.resolve():
        raise ValueError("Keep the standard PDF unchanged; choose a distinct -hover.pdf file")
    document = fitz.open(source)
    count = 0
    try:
        for page in document:
            for link in page.get_links():
                match = CITATION_LINK.match(link.get("nameddest", ""))
                if not match:
                    continue
                key = match[1]
                if key not in bibliography:
                    raise ValueError(f"Citation PDF link has no bibliography entry: {key}")
                rect = link["from"]
                if rect.is_empty:
                    raise ValueError(f"Citation link has no rectangle: {key}")
                marker = page.add_highlight_annot(rect)
                marker.set_info(title="Reference", subject="Citation", content=bibliography[key])
                marker.set_opacity(0)
                marker.update()
                count += 1
        if count == 0:
            raise ValueError(f"No BibLaTeX citation links found in {source}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        document.save(destination, garbage=3, deflate=True)
    finally:
        document.close()
    return count


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("out/main.pdf"))
    parser.add_argument("--bib", type=Path, default=Path("references.bib"))
    parser.add_argument("--output", type=Path, help="default: SOURCE with -hover.pdf suffix")
    args = parser.parse_args()
    try:
        output = args.output or args.source.with_name(args.source.stem + "-hover.pdf")
        count = annotate(args.source, read_bibliography(args.bib), output)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"citation-hover: {exc}\n")
    print(f"citation-hover: annotated {count} citations -> {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
