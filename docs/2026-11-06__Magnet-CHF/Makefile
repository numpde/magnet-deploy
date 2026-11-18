# Run inside an existing container with Inkscape, XeLaTeX, Biber and latexmk.
.DEFAULT_GOAL := pdf

FIGURE_SVGS := figures/architecture-training.svg figures/architecture-inference.svg
FIGURE_PDFS := $(FIGURE_SVGS:.svg=.pdf)
TEX_SOURCES := main.tex appendix.tex preamble.tex z-todomech.tex references.bib \
               $(if $(wildcard author.tex),author.tex,author.example.tex)
MANUSCRIPT_PDF := out/main.pdf

.PHONY: pdf figures clean FORCE

pdf: $(MANUSCRIPT_PDF)
figures: $(FIGURE_PDFS)

# The PDFs are tracked, and Git checkout timestamps cannot prove that
# their bytes correspond to the current editable SVGs. Always regenerate.
$(FIGURE_PDFS): FORCE

figures/%.pdf: figures/%.svg
	inkscape "$$PWD/$<" --export-area-page --export-filename="$$PWD/$@"

$(MANUSCRIPT_PDF): $(TEX_SOURCES) $(FIGURE_PDFS)
	mkdir -p "$(@D)"
	latexmk -pdfxe -interaction=nonstopmode -halt-on-error -file-line-error -outdir="$(@D)" main.tex

FORCE:

clean:
	latexmk -C -outdir=out main.tex
