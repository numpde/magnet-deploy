# PDF builds require XeLaTeX, Biber and latexmk; SVG exports also need dvisvgm.
# Refreshing or checking evaluation figures requires Git and the Magnet checkout.
.DEFAULT_GOAL := pdf
SHELL := /bin/bash

TIKZ_FIGURES := nmr-hub architecture-training architecture-inference
FIGURE_SOURCES := $(wildcard figures/*.tex figures/*.pdf)
SVG_OUTPUTS := $(addprefix figures/,$(addsuffix .svg,$(TIKZ_FIGURES)))
TEX_SOURCES := $(wildcard *.tex tables/*.tex listings/*.py) references.bib $(FIGURE_SOURCES)
MANUSCRIPT_PDF := out/main.pdf
MAGNET_DIR ?= ../../../magnet
EVALUATION_PROVENANCE := figures/evaluation-figures.provenance.txt
EVALUATION_REVISION := $(shell sed -n 's/^\# Source checkout: //p' $(EVALUATION_PROVENANCE))

.PHONY: pdf figures figures/evaluation check/figures check/figures/evaluation clean FORCE

pdf: $(MANUSCRIPT_PDF)

# Restore or compare the exact reviewed PDFs recorded in the provenance file.
# A new evaluation is adopted by updating that inventory and its source revision.
figures: $(SVG_OUTPUTS) figures/evaluation

figures/evaluation: EVALUATION_ACTION := cp
check/figures/evaluation: EVALUATION_ACTION := cmp
figures/evaluation check/figures/evaluation:
	@set -euo pipefail; tmp=$$(mktemp); trap 'rm -f "$$tmp"' EXIT; \
	while read -r copy arrow source; do \
		git -C "$(MAGNET_DIR)" show "$(EVALUATION_REVISION):$$source" > "$$tmp"; \
		$(EVALUATION_ACTION) "$$tmp" "$$copy"; \
	done < <(sed -n '/^figures\//p' $(EVALUATION_PROVENANCE))

# One export document serves every listed TikZ figure. The manuscript inputs
# their native sources directly; only the web page needs separate SVG files.
define export_svg
SOURCE_DATE_EPOCH=0 FORCE_SOURCE_DATE=1 xelatex -no-pdf -interaction=nonstopmode -halt-on-error -file-line-error -output-directory="$(3)" -jobname="$(1)" scripts/figure-svg.tex > "$(3)/build.log" 2>&1 || { cat "$(3)/build.log" >&2; exit 1; }; \
dvisvgm --no-fonts=1 --linkmark=none --bbox=papersize --output="$(2)/$(1).svg" "$(3)/$(1).xdv"; \
sed -i -e "s/<a /<a target='_blank' rel='noopener noreferrer' /" -e "s/ xlink:title='[^']*'//" "$(2)/$(1).svg"
endef

$(SVG_OUTPUTS): figures/%.svg: figures/%.tex figures/diagram.tex scripts/figure-svg.tex FORCE
	@set -eu; tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	$(call export_svg,$*,figures,$$tmp)

check/figures: check/figures/evaluation
	@set -eu; tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	mkdir "$$tmp/work"; \
	for name in $(TIKZ_FIGURES); do \
		$(call export_svg,$$name,$$tmp,$$tmp/work); \
		cmp "figures/$$name.svg" "$$tmp/$$name.svg"; \
	done

$(MANUSCRIPT_PDF): $(TEX_SOURCES)
	mkdir -p "$(@D)"
	latexmk -pdfxe -interaction=nonstopmode -halt-on-error -file-line-error -outdir="$(@D)" main.tex

FORCE:

clean:
	latexmk -C -outdir=out main.tex
