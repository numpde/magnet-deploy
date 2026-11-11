# Automatic citation previews

Normal BibLaTeX citation commands remain unchanged: `\cite{...}`, multicites,
postnotes, citations in tables, and citations in captions.

The supported build is run from this directory:

    python3 -m pip install -r scripts/requirements-hover.txt
    latexmk -xelatex -outdir=out main.tex

The local `.latexmkrc` automatically creates `out/main-hover.pdf` after
a successful build. Open that file in Okular to test reference-on-hover
annotations. The ordinary `out/main.pdf` remains unchanged for submission
and PDF viewers that expose annotation outlines.

The previews are derived from `references.bib` by Biber and attached to
the compiled PDF's named citation links. There is no second bibliography
to maintain or special citation command to learn.

To test the toolchain and link-preservation behavior:

    python3 -m unittest discover -s scripts -p test_citation_hover.py

Direct `xelatex main.tex` bypasses the latexmk post-build hook. The PDF
annotations are transparent, but hover behavior and annotation overlays
depend on the viewer. Okular's actual hover/click interaction still
requires graphical verification on the target system.
