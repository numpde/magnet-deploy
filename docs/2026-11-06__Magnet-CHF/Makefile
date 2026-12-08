# PDF builds require XeLaTeX, Biber and latexmk; SVG exports also need dvisvgm.
# Refreshing or checking evaluation figures requires jq, Git and the Magnet checkout.
.DEFAULT_GOAL := pdf
SHELL := /bin/bash

TIKZ_FIGURES := nmr-hub architecture-training architecture-inference
FIGURE_SOURCES := $(wildcard figures/*.tex figures/*.pdf figures/evaluation/*/K=*/graph-size-feature=*/calibration=*/*.pdf)
SVG_OUTPUTS := $(addprefix figures/,$(addsuffix .svg,$(TIKZ_FIGURES)))
# Escape the literal colon in the captured Job reference for Make prerequisites.
JOB_EXAMPLE_SOURCES := $(subst :,\:,$(wildcard job-example/job:*/input.txt))
TEX_SOURCES := $(wildcard *.tex tables/*.tex listings/*.py) $(JOB_EXAMPLE_SOURCES) references.bib $(FIGURE_SOURCES)
MANUSCRIPT_PDF := out/main.pdf
MANUSCRIPT_SYNCTEX := $(MANUSCRIPT_PDF:.pdf=.synctex.gz)
MANUSCRIPT_RECORDER := $(MANUSCRIPT_PDF:.pdf=.fls)
MAGNET_DIR ?= ../../../magnet
EVALUATION_PROVENANCE := figures/evaluation/provenance.txt
EVALUATION_ROOT := src/magnet/stairway/e_02_ch_nmrexp/analysis/results/visualize

.PHONY: pdf figures figures/evaluation check/figures check/figures/evaluation clean FORCE

pdf: $(MANUSCRIPT_PDF) $(MANUSCRIPT_SYNCTEX) $(MANUSCRIPT_RECORDER)

# Upload out/arxiv.zip as TeX source; arXiv runs XeLaTeX and Biber.
# https://info.arxiv.org/help/submit_tex.html
.PHONY: arxiv check/arxiv
arxiv: pdf
	python3 -B scripts/arxiv-bundle.py

# Compare without rewriting the ZIP, then compile only its extracted contents.
check/arxiv: pdf
	python3 -B scripts/arxiv-bundle.py --check
	@set -euo pipefail; tmp=$$(mktemp -d "$(CURDIR)/out/arxiv-check.XXXXXX"); \
	trap 'rm -rf "$$tmp"' EXIT; \
	unzip -q out/arxiv.zip -d "$$tmp"; \
	cd "$$tmp"; \
	latexmk -pdfxe -interaction=nonstopmode -halt-on-error -file-line-error \
		-outdir=build main.tex > build.log 2>&1 || { cat build.log >&2; exit 1; }; \
	printf '%s\n' 'arXiv bundle compiles from its extracted contents.'

# Recompute the example counts from a captured Job in the offline RDKit image.
override JOB_INPUT := $(value JOB)
override COUNTS_CONTEXT := $(value DOCKER_CONTEXT)
export JOB_INPUT COUNTS_CONTEXT
.PHONY: test/job-counts
test/job-counts:
	@docker --context "$${COUNTS_CONTEXT:?Pass DOCKER_CONTEXT=<local-context>}" run --rm --pull never \
		--network none --read-only --cap-drop ALL --security-opt no-new-privileges \
		--user 65532:65532 --cpus 1 --memory 512m --pids-limit 128 \
		--tmpfs /tmp:rw,nosuid,nodev,size=64m \
		--volume "$(CURDIR)/scripts:/review:ro" \
		--entrypoint python magnet-deploy/runner-e02-cpu:local -B /review/test_job_counts.py

.PHONY: job/counts check/job-counts
job/counts check/job-counts:
	@set -euo pipefail; \
	: "$${JOB_INPUT:?Pass JOB=job:<reference> to select a captured Job}"; \
	: "$${COUNTS_CONTEXT:?Pass DOCKER_CONTEXT=<local-context> for the RDKit container}"; \
	tmp=$$(mktemp); trap 'rm -f "$$tmp"' EXIT; \
	jq -s . "job-example/$${JOB_INPUT}"/results/*/*.json | \
	docker --context "$${COUNTS_CONTEXT}" run --rm -i --pull never \
		--network none --read-only --cap-drop ALL --security-opt no-new-privileges \
		--user 65532:65532 --cpus 1 --memory 512m --pids-limit 128 \
		--tmpfs /tmp:rw,nosuid,nodev,size=64m \
		--volume "$(CURDIR)/scripts/job-counts.py:/review/job-counts.py:ro" \
		--entrypoint python magnet-deploy/runner-e02-cpu:local /review/job-counts.py > "$$tmp"; \
	output="job-example/$${JOB_INPUT}/counts/summary.json"; \
	if [[ "$@" == check/job-counts ]]; then cmp "$$tmp" "$$output"; \
	else mkdir -p "$${output%/*}"; cat "$$tmp" > "$$output"; printf '%s\n' "$$output"; fi

# Discover the latest completed clean evaluation for each manuscript figure.
figures: $(SVG_OUTPUTS) figures/evaluation

figures/evaluation: EVALUATION_ACTION := cp
check/figures/evaluation: EVALUATION_ACTION := cmp
figures/evaluation check/figures/evaluation:
	@set -euo pipefail; tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	shopt -s nullglob; root="$(MAGNET_DIR)/$(EVALUATION_ROOT)"; record="$$tmp/provenance.txt"; \
	printf '%s\n' '# Evaluation figures copied from numpde/magnet.' \
		'# Source repository: https://github.com/numpde/magnet' \
		'# Selection: latest completed clean evaluation; graph_size=include; calibration=sigmoid.' \
		'# Local paths are manuscript-relative; source paths are Magnet-relative.' > "$$record"; \
	for kind in pool_presence pool_presence_fan pool_presence_calibration reliability_bins; do \
		case $$kind in \
			pool_presence) figure=precision-coverage ;; \
			pool_presence_fan) figure=precision-coverage-by-size ;; \
			pool_presence_calibration) figure=selected-sample-calibration ;; \
			reliability_bins) figure=binned-calibration ;; \
		esac; \
		for source in nmrexp nmrbank; do for k in 10 64; do \
			if [[ $$kind == reliability_bins && $$k == 10 ]]; then continue; fi; \
			manifests=("$$root/$$kind"/data=$${source}__*/*__dirty=0/phase=evaluation__K=$${k}__calibration=sigmoid__graph_size=include/manifest.json); \
			: "$${manifests[0]:?Cannot refresh evaluation figures: no $$kind manifests for $$source K=$$k under $$root}"; \
			manifest=$$(jq -r 'select(.status == "complete" and .git.tracked_dirty == false) | [.completed_at_utc, input_filename] | @tsv' \
				"$${manifests[@]}" \
				| sort | tail -n 1 | cut -f2-); \
			: "$${manifest:?Cannot refresh evaluation figures: no completed clean $$kind result for $$source K=$$k}"; \
			pdf="$${manifest%/*}/$$kind.pdf"; \
			name="evaluation/$$source/K=$$k/graph-size-feature=on/calibration=sigmoid/$$figure.pdf"; \
			mkdir -p "$$tmp/figures/$${name%/*}"; cp "$$pdf" "$$tmp/figures/$$name"; \
			printf '\nfigures/%s <- %s\n# Source manifest: %s\n# Completed: %s\n# Git blob: %s\n' \
				"$$name" "$${pdf#$(MAGNET_DIR)/}" "$${manifest#$(MAGNET_DIR)/}" \
				"$$(jq -r .completed_at_utc "$$manifest")" "$$(git hash-object "$$pdf")" >> "$$record"; \
		done; done; \
	done; \
	while read -r copy arrow source; do \
		if [[ $(EVALUATION_ACTION) == cp ]]; then mkdir -p "$${copy%/*}"; fi; \
		$(EVALUATION_ACTION) "$$tmp/$$copy" "$$copy"; \
	done < <(sed -n '/^figures\//p' "$$record"); \
	$(EVALUATION_ACTION) "$$record" "$(EVALUATION_PROVENANCE)"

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

# Rebuild an existing PDF if its source-navigation map is missing.
$(MANUSCRIPT_PDF) $(MANUSCRIPT_SYNCTEX) $(MANUSCRIPT_RECORDER) &: Makefile $(TEX_SOURCES)
	mkdir -p "$(@D)"
	latexmk $(if $(and $(wildcard $(MANUSCRIPT_SYNCTEX)),$(wildcard $(MANUSCRIPT_RECORDER))),,-g) -pdfxe -synctex=1 -interaction=nonstopmode -halt-on-error -file-line-error -outdir="$(@D)" main.tex

FORCE:

clean:
	latexmk -C -outdir=out main.tex
	rm -f out/arxiv.zip
