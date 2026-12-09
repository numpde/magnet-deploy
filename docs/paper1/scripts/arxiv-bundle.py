"""Package the manuscript's recorded inputs for arXiv's XeLaTeX/Biber build.

Run through ``make arxiv`` after LaTeX has refreshed out/main.fls. Include only
local build inputs, the author fallback and references.bib. arXiv regenerates
the bibliography to avoid depending on the local Biber format. Standard TeX
packages and fonts are provided by arXiv. See https://info.arxiv.org/help/submit_tex.html.
"""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
import re
import stat
import sys
import tempfile
import zipfile


ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / "out" / "arxiv.zip"


def submission_files() -> dict[str, bytes]:
    """Collect local source inputs and rewrite renamed file references in TeX.

    The recorder also lists system packages and generated auxiliary files;
    neither belongs in a source submission. Colon-containing capture paths
    need portable names because arXiv renames unsupported filename characters.
    Rewrite exact braced file references, preserving manuscript hyperlinks.
    """
    # arXiv scans both branches of main.tex's author-file fallback.
    sources = {Path("references.bib"), Path("author.example.tex")}
    for line in (ROOT / "out" / "main.fls").read_text().splitlines():
        if not line.startswith("INPUT "):
            continue
        path = (ROOT / line.removeprefix("INPUT ")).resolve()
        if not path.is_relative_to(ROOT) or path.is_relative_to(ROOT / "out"):
            continue
        sources.add(path.relative_to(ROOT))

    names: dict[str, Path] = {}
    for path in sorted(sources):
        name = re.sub(r"[^A-Za-z0-9_+.,=/\-]", "_", path.as_posix())
        if name in names:
            raise ValueError(
                f"Manuscript inputs {names[name]} and {path} both map to {name}; "
                "choose distinct filenames using characters supported by arXiv."
            )
        names[name] = path

    files = {}
    for name, path in names.items():
        content = (ROOT / path).read_bytes()
        if path.suffix == ".tex":
            for destination, source in names.items():
                if source.as_posix() != destination:
                    content = content.replace(
                        ("{" + source.as_posix() + "}").encode(),
                        ("{" + destination + "}").encode(),
                    )
        files[name] = content

    # Declare the actual top-level document; figure sources are not documents.
    instructions = {
        "process": {"compiler": "xelatex"},
        "sources": [{"filename": "main.tex", "usage": "toplevel"}],
    }
    files["00README.json"] = (json.dumps(instructions, indent=2) + "\n").encode()
    return files


def archive_bytes(files: dict[str, bytes]) -> bytes:
    """Produce identical ZIP bytes for identical inputs, regardless of mtimes."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in sorted(files.items()):
            entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(entry, content, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    return buffer.getvalue()


def main() -> None:
    """Write the bundle atomically, or compare it without changing the archive."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Check the existing ZIP without rewriting it.")
    args = parser.parse_args()
    content = archive_bytes(submission_files())
    if args.check:
        if OUTPUT.read_bytes() != content:
            raise ValueError("out/arxiv.zip differs from the current manuscript inputs; run make arxiv.")
        print("out/arxiv.zip matches the current manuscript inputs.")
        return

    with tempfile.TemporaryDirectory(dir=OUTPUT.parent, prefix=".arxiv-") as directory:
        temporary = Path(directory) / OUTPUT.name
        temporary.write_bytes(content)
        temporary.replace(OUTPUT)
    print(f"Wrote {OUTPUT.relative_to(ROOT)} ({len(content):,} bytes).")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as error:
        sys.exit(f"Cannot prepare arXiv submission: {error}")
