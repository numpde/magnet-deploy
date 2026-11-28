# Requires XeLaTeX, Biber, latexmk and dvisvgm.
# Refreshing saved pool figures also requires jq, Git and the Magnet checkout.
.DEFAULT_GOAL := pdf
SHELL := /bin/bash

TIKZ_FIGURES := nmr-hub architecture-training architecture-inference
FIGURE_SOURCES := $(wildcard figures/*.tex figures/*.pdf)
SVG_OUTPUTS := $(addprefix figures/,$(addsuffix .svg,$(TIKZ_FIGURES)))
TEX_SOURCES := $(wildcard *.tex tables/*.tex listings/*.py) references.bib $(FIGURE_SOURCES)
MANUSCRIPT_PDF := out/main.pdf
MAGNET_DIR ?= ../../../magnet

.PHONY: pdf figures check/figures clean FORCE

pdf: $(MANUSCRIPT_PDF)

# Copy completed calibrated figures for each graph-size feature choice.
# Local explanation.txt files contain proposed captions and manuscript text.
# k10/k64 count generation attempts per input; origins are recorded below.
figures: $(SVG_OUTPUTS)
	@set -euo pipefail; \
	printf '%s\n' '# Local PDF <- source PDF, relative to the manuscript directory.' '# Source checkout is the Magnet revision at copy time; each source path records its producing revision.' > figures/pool-presence.provenance.txt; \
	git -C "$(MAGNET_DIR)" rev-parse HEAD | sed 's/^/# Source checkout: /' >> figures/pool-presence.provenance.txt; \
	for kind in pool_presence pool_presence_fan pool_presence_calibration; do for size in exclude include; do for k in 10 64; do \
		manifest=$$(jq -r 'select(.status == "complete") | [.completed_at_utc, input_filename] | @tsv' \
		  "$(MAGNET_DIR)/src/magnet/stairway/e_02_ch_nmrexp/analysis/results/visualize/$$kind"/data=*/*__dirty=0/phase=test__calibration=sigmoid__graph_size=$${size}__K=$$k/manifest.json | sort | tail -n 1 | cut -f2-); \
		: "$${manifest:?No completed calibrated $$kind result for K=$$k}"; \
		pdf="$${manifest%/*}/$$kind.pdf"; copy="figures/$${kind//_/-}-$$size-k$$k.pdf"; cp "$$pdf" "$$copy"; \
		printf '%s <- %s\n' "$$copy" "$$pdf" >> figures/pool-presence.provenance.txt; \
	done; done; done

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

check/figures:
	@set -eu; tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	mkdir "$$tmp/work"; \
	for name in $(TIKZ_FIGURES); do \
		$(call export_svg,$$name,$$tmp,$$tmp/work); \
		cmp "figures/$$name.svg" "$$tmp/$$name.svg"; \
	done

$(MANUSCRIPT_PDF): $(TEX_SOURCES) $(SVG_OUTPUTS)
	mkdir -p "$(@D)"
	latexmk -pdfxe -interaction=nonstopmode -halt-on-error -file-line-error -outdir="$(@D)" main.tex

FORCE:

clean:
	latexmk -C -outdir=out main.tex
