"""Behavioral test for automatically generated transparent citation previews."""

import subprocess
import tempfile
import unittest
from pathlib import Path

import pymupdf as fitz

from citation_hover import annotate, read_bibliography


BIB = r"""
@article{VanTilborg-2026-ChemicalSpace,
 author={van Tilborg, Derek and Rossen, Luke and Grisoni, Francesca},
 title={Molecular deep learning at the edge of chemical space},
 journal={Nature Machine Intelligence}, year={2026}, doi={10.1038/s42256-026-01216-w}}
@online{RA-2026-GrimacePy,
 author={{RA}}, year={2026},
 title={Rust-backed {\texttt{grimace-py}} package for {\SMILES} enumeration},
 url={https://github.com/numpde/grimace-py}}
"""
TEX = r"""
\documentclass{article}
\usepackage[backend=biber,style=numeric,sorting=none]{biblatex}
\addbibresource{references.bib}
\usepackage[colorlinks=true,citecolor=blue]{hyperref}
\newcommand{\SMILES}{SMILES}
\begin{document}
First \cite{VanTilborg-2026-ChemicalSpace} and \cite{RA-2026-GrimacePy}.
Multiple \cite{VanTilborg-2026-ChemicalSpace,RA-2026-GrimacePy}.
With a postnote \cite[section 2]{VanTilborg-2026-ChemicalSpace}.
\begin{table}
\begin{tabular}{ll} Model & \cite{VanTilborg-2026-ChemicalSpace}\\\end{tabular}
\caption{Comparison with \cite{RA-2026-GrimacePy}}
\end{table}
\printbibliography
\end{document}
"""


class CitationHoverTests(unittest.TestCase):
    def test_sources_and_pdf_links(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bib = root / "references.bib"
            bib.write_text(BIB, encoding="utf-8")
            metadata = read_bibliography(bib)
            self.assertIn("Derek van Tilborg", metadata["VanTilborg-2026-ChemicalSpace"])
            self.assertIn("(2026)", metadata["VanTilborg-2026-ChemicalSpace"])
            self.assertIn("RA (2026)", metadata["RA-2026-GrimacePy"])
            self.assertIn("SMILES enumeration", metadata["RA-2026-GrimacePy"])

            (root / "main.tex").write_text(TEX, encoding="utf-8")
            build = subprocess.run(
                ["latexmk", "-xelatex", "-interaction=nonstopmode", "-halt-on-error", "-outdir=out", "main.tex"],
                cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False,
            )
            self.assertEqual(build.returncode, 0, build.stdout[-5000:])
            source = root / "out/main.pdf"
            interactive = root / "out/main-hover.pdf"
            added = annotate(source, metadata, interactive)
            with fitz.open(source) as standard, fitz.open(interactive) as hover:
                original_links = [link.get("nameddest") for page in standard for link in page.get_links() if link.get("nameddest", "").startswith("cite.")]
                enhanced_links = [link.get("nameddest") for page in hover for link in page.get_links() if link.get("nameddest", "").startswith("cite.")]
                annotations = [annot for page in hover for annot in (page.annots() or [])]
                self.assertEqual(7, added)
                self.assertEqual(len(original_links), added)
                self.assertEqual(original_links, enhanced_links)
                self.assertEqual(len(annotations), added)
                self.assertTrue(all(a.opacity == 0 for a in annotations))
                self.assertTrue(all(a.info["content"] for a in annotations))
                self.assertEqual([p.get_text() for p in standard], [p.get_text() for p in hover])
            invalid = root / "out/partial.pdf"
            with self.assertRaisesRegex(ValueError, "no bibliography entry"):
                annotate(source, {}, invalid)
            self.assertFalse(invalid.exists())


if __name__ == "__main__":
    unittest.main()
