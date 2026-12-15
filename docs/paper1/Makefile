# TeX tools run offline in the arXiv-matching TeX Live 2025 snapshot.
# First prepare: make texlive/prepare DOCKER_CONTEXT=<local-context>.
# Builds use the same explicit local Docker context; no host TeX installation.
# Refreshing or checking evaluation figures requires jq, Git, pdftocairo and the Magnet checkout.
.DEFAULT_GOAL := pdf
# Serialize targets within each Make invocation, including when called with -j.
.NOTPARALLEL:
SHELL := /bin/bash
unexport MANUSCRIPT_DOCKER_CONTEXT
ifeq ($(origin DOCKER_CONTEXT),command line)
override export MANUSCRIPT_DOCKER_CONTEXT := $(value DOCKER_CONTEXT)
endif

# Resolve the explicitly selected local engine only when a recipe executes.
define docker_engine
set -euo pipefail; \
: "$${MANUSCRIPT_DOCKER_CONTEXT:?Pass DOCKER_CONTEXT=<local-context> to make}"; \
docker=(env -u DOCKER_HOST -u DOCKER_CONTEXT -u DOCKER_TLS -u DOCKER_TLS_VERIFY -u DOCKER_CERT_PATH docker); \
endpoint=$$("$${docker[@]}" context inspect --format '{{.Endpoints.docker.Host}}' "$$MANUSCRIPT_DOCKER_CONTEXT"); \
if [[ $$endpoint != unix:///* ]]; then \
    printf '%s\n' 'Cannot run manuscript containers: select a Docker context using a local Unix socket.' >&2; exit 2; \
fi; \
docker+=(--host "$$endpoint");
endef

define texlive_engine
$(docker_engine) \
fingerprint=$$(sha256sum containers/texlive/Dockerfile); \
texlive_image="magnet-chf/texlive:$${fingerprint%% *}";
endef

# Only PDF, bundle generation and cleaning may write out/. Sources stay read-only.
# Docker removes the image-defined Biber cache volume when each container exits.
texlive_output = --mount "type=bind,src=$(CURDIR)/out,dst=$(CURDIR)/out"
# Rootless container root maps to the engine owner; rootful engines use caller IDs.
# Biber executes from its prepared cache; /tmp is non-executable scratch.
define texlive_run
$(texlive_engine) \
image=$$("$${docker[@]}" image inspect --format '{{.Id}}' "$$texlive_image"); \
$(if $(2),\
if [[ -L out ]]; then \
    printf '%s\n' 'Cannot mount manuscript outputs: out is a symlink; use a directory in this checkout.' >&2; exit 2; \
fi;) \
worker="$$(id -u):$$(id -g)"; \
security=$$("$${docker[@]}" info --format '{{json .SecurityOptions}}'); \
if jq -e 'index("name=rootless") != null' <<< "$$security" > /dev/null; then worker=0:0; fi; \
"$${docker[@]}" run --rm --init --pull never --network none --read-only \
    --user "$(if $(3),$(3),$$worker)" --cap-drop ALL --security-opt no-new-privileges:true \
    --cpus 2 --memory 2g --memory-swap 2g --pids-limit 128 \
    --tmpfs /tmp:rw,noexec,nosuid,nodev,size=1g \
    --workdir "$(CURDIR)" --mount "type=bind,src=$(CURDIR),dst=$(CURDIR),readonly" \
    $(2) "$$image" make --no-print-directory $(1)
endef

TIKZ_FIGURES := nmr-hub architecture-training architecture-inference
FIGURE_SOURCES := $(wildcard figures/*.tex figures/*.pdf figures/evaluation/*/K=*/graph-size-feature=*/calibration=*/*.pdf)
SVG_OUTPUTS := $(addprefix figures/,$(addsuffix .svg,$(TIKZ_FIGURES)))
# Escape the literal colon in the captured Job reference for Make prerequisites.
JOB_EXAMPLE_SOURCES := $(subst :,\:,$(wildcard job-example/job:*/input.txt))
TEX_SOURCES := $(wildcard *.tex *.dbx tables/*.tex listings/*.py) $(JOB_EXAMPLE_SOURCES) references.bib $(FIGURE_SOURCES)
MANUSCRIPT_PDF := out/main.pdf
MANUSCRIPT_SYNCTEX := $(MANUSCRIPT_PDF:.pdf=.synctex.gz)
MANUSCRIPT_RECORDER := $(MANUSCRIPT_PDF:.pdf=.fls)
MAGNET_DIR ?= ../../../magnet
EVALUATION_PROVENANCE := figures/evaluation/provenance.txt
EVALUATION_ROOT := src/magnet/stairway/e_02_ch_nmrexp/analysis/results/visualize

.PHONY: pdf figures figures/evaluation check/figures check/figures/evaluation clean FORCE

pdf: $(MANUSCRIPT_PDF) $(MANUSCRIPT_SYNCTEX) $(MANUSCRIPT_RECORDER)

# Build in a fresh container directory so the full draft and its auxiliary
# files cannot be reused. Replace the site copy only after verification.
.PHONY: pages/pdf
pages/pdf:
	@set -eu; tmp=$$(mktemp -d .pages.XXXXXX); trap 'rm -rf "$$tmp"' EXIT; \
	$(call texlive_run,container/protected-only) > "$$tmp/main.pdf"; \
	pdfinfo "$$tmp/main.pdf" | awk '/^Author:[[:space:]]*[^[:space:]]/ {exit 1}'; \
	mv "$$tmp/main.pdf" main.pdf; \
	printf 'Built %s/main.pdf (protected-only, no author details)\n' "$(CURDIR)"

.PHONY: texlive/prepare texlive/version texlive/verify check/texlive
texlive/prepare:
	@$(texlive_engine) \
	"$${docker[@]}" build --builder default --platform linux/amd64 --tag "$$texlive_image" - < containers/texlive/Dockerfile

texlive/version:
	@$(call texlive_run,container/version)

check/texlive:
	@$(call texlive_run,container/check)
	@$(call texlive_run,container/check,,65532:65532)

# Repeated toolchain verification uses the same maintained runtime and build lanes.
texlive/verify: check/texlive check/figures/svg arxiv
	@$(MAKE) --no-print-directory check/arxiv

# Upload out/arxiv.zip as TeX source; arXiv runs XeLaTeX and Biber.
# https://info.arxiv.org/help/submit_tex.html
.PHONY: arxiv check/arxiv
arxiv: pdf
	@$(call texlive_run,container/arxiv,$(texlive_output))

# Compare without rewriting the ZIP, then compile only its extracted contents.
check/arxiv: pdf
	@$(call texlive_run,container/check-arxiv)

# These recipes execute inside Docker. Reject accidental direct host calls.
.PHONY: container/guard container/version container/check container/pdf container/arxiv container/check-arxiv container/svg container/clean
container/guard:
	@test -f /.dockerenv || { \
		printf '%s\n' 'Cannot execute container-only TeX recipes on the host; use the public Make targets with DOCKER_CONTEXT=<local-context>.' >&2; \
		exit 2; \
	}

container/version container/check container/pdf container/arxiv container/check-arxiv container/svg container/clean: container/guard

container/version:
	@xelatex --version

container/check:
	@set -euxo pipefail; \
	test ! -w preamble.tex; test ! -w out; test ! -w /etc; \
	test ! -S /var/run/docker.sock; \
	test "$$(ls /sys/class/net)" = lo; \
	grep -Eq '^CapEff:[[:space:]]+0+$$' /proc/self/status; \
	grep -Eq '^NoNewPrivs:[[:space:]]+1$$' /proc/self/status; \
	grep -Eq ' /tmp tmpfs [^ ]*noexec' /proc/mounts; \
	touch /tmp/texlive-write-check; \
	biber --version 2>/tmp/biber.stderr || { \
		status=$$?; cat /tmp/biber.stderr >&2; exit "$$status"; \
	}; \
	cat /tmp/biber.stderr >&2; \
	test ! -s /tmp/biber.stderr; \
	printf '%s\n' 'TeX Live container restrictions verified.'

MANUSCRIPT_LATEXMK := latexmk -g -pdfxe -no-shell-escape -interaction=nonstopmode -halt-on-error -file-line-error

container/pdf:
	@$(MANUSCRIPT_LATEXMK) -synctex=1 -outdir=out main.tex > /tmp/build.log 2>&1 \
		|| { status=$$?; cat /tmp/build.log >&2; exit "$$status"; }
	@grep -E 'Warning:|WARN -|Overfull|Underfull|Missing character' out/main.log out/main.blg >&2 || test $$? -eq 1
	@printf 'Built %s/out/main.pdf\n' "$(CURDIR)"

.PHONY: container/protected-only
container/protected-only: container/guard
	@SOURCE_DATE_EPOCH=0 $(MANUSCRIPT_LATEXMK) -usepretex -pretex='\def\BuildProtectedOnly{}' \
		-outdir=/tmp/pages main.tex > /tmp/build.log 2>&1 \
		|| { status=$$?; cat /tmp/build.log >&2; exit "$$status"; }
	@grep -Fxq 'Protected-only manuscript without author details' /tmp/pages/main.log
	@awk '/^INPUT (.*\/)?author(\.example)?\.tex$$/ {exit 1}' /tmp/pages/main.fls
	@grep -E 'Warning:|WARN -|Overfull|Underfull|Missing character' /tmp/pages/main.log /tmp/pages/main.blg >&2 || test $$? -eq 1
	@cat /tmp/pages/main.pdf

container/arxiv:
	python3 scripts/arxiv-bundle.py

container/check-arxiv:
	python3 scripts/arxiv-bundle.py --check
	@set -euo pipefail; \
	mkdir /tmp/submission; \
	unzip -q out/arxiv.zip -d /tmp/submission; \
	cd /tmp/submission; \
	latexmk -pdfxe -no-shell-escape -interaction=nonstopmode -halt-on-error -file-line-error \
		-outdir=build main.tex > /tmp/build.log 2>&1 || { cat /tmp/build.log >&2; exit 1; }; \
	if grep -nEi 'IO error:|Permission denied|^xdvipdfmx.*(warning|error)' /tmp/build.log; then \
		printf '%s\n' 'arXiv verification failed: runtime or PDF-converter diagnostics remain.' >&2; exit 1; \
	else test "$$?" -eq 1; fi; \
	if grep -nEi 'Warning:|WARN -|ERROR -|Overfull|Underfull|Missing character|^!' build/main.log build/main.blg; then \
		printf '%s\n' 'arXiv verification failed: final LaTeX or Biber diagnostics remain.' >&2; exit 1; \
	else test "$$?" -eq 1; fi; \
	printf '%s\n' 'arXiv bundle compiles without final diagnostics.'

container/svg:
	@set -euo pipefail; \
	export SOURCE_DATE_EPOCH=0 FORCE_SOURCE_DATE=1; \
	xelatex -no-pdf -no-shell-escape -interaction=nonstopmode -halt-on-error -file-line-error \
		-output-directory=/tmp -jobname="$(FIGURE)" scripts/figure-svg.tex > /tmp/build.log 2>&1 \
		|| { cat /tmp/build.log >&2; exit 1; }; \
	dvisvgm --verbosity=0 --no-fonts=1 --linkmark=none --bbox=papersize --stdout "/tmp/$(FIGURE).xdv"

container/clean:
	latexmk -C -outdir=out main.tex

# Capture the paper's example Jobs; credential discovery remains with the API.
override export API_ORIGIN_INPUT := $(value API_ORIGIN)
override export JOB_REF_INPUT := $(value JOB_REF)
override export CLIENT_CREDENTIAL_INPUT := $(value CLIENT_CREDENTIAL)
override export NMR_API_V1_DIR_INPUT := $(value NMR_API_V1_DIR)
override export CA_FILE_INPUT := $(value CA_FILE)
override export OUTPUT_INPUT := $(value OUTPUT)
override export JOB_PYTHON_INPUT := $(if $(filter undefined,$(origin JOB_PYTHON)),python3,$(value JOB_PYTHON))
unexport API_ORIGIN JOB_REF CLIENT_CREDENTIAL NMR_API_V1_DIR CA_FILE OUTPUT JOB_PYTHON

.PHONY: help job/fetch
help:
	@printf '%s\n' \
		'make texlive/prepare DOCKER_CONTEXT=<local-context>  Prepare the TeX dependency image.' \
		'make pdf DOCKER_CONTEXT=<local-context>  Build out/main.pdf offline.' \
		'make pages/pdf DOCKER_CONTEXT=<local-context>  Build main.pdf with only protected and final text and no author block.' \
		'make arxiv DOCKER_CONTEXT=<local-context>  Write out/arxiv.zip.' \
		'make texlive/verify DOCKER_CONTEXT=<local-context>  Check runtime, SVGs and submission build.' \
		'make figures/evaluation  Refresh evaluation PDFs and their SI previews from Magnet.' \
		'make check/figures/evaluation  Compare evaluation PDFs, provenance and SI previews.' \
		'make job/fetch API_ORIGIN=https://nmr.localhost:8443 JOB_REF=job:...' \
		'  Save Job input and indented JSON under job-example/<job-ref>/.' \
		'  Optional: CLIENT_CREDENTIAL, NMR_API_V1_DIR, CA_FILE, OUTPUT and JOB_PYTHON.' \
		'  JOB_PYTHON selects Python >=3.12 with httpx and cryptography.' \
		'make check/job-fetch DOCKER_CONTEXT=<local-context>  Run offline capture checks.' \
		'make job/counts JOB=job:... DOCKER_CONTEXT=<local-context>  Write counts/summary.json.' \
		'make check/job-counts JOB=job:... DOCKER_CONTEXT=<local-context>  Compare saved counts.'

job/fetch:
	@arguments=(--origin "$${API_ORIGIN_INPUT}" --job-ref "$${JOB_REF_INPUT}"); \
	[[ -z "$${CLIENT_CREDENTIAL_INPUT}" ]] || arguments+=(--credential "$${CLIENT_CREDENTIAL_INPUT}"); \
	[[ -z "$${NMR_API_V1_DIR_INPUT}" ]] || arguments+=(--api-dir "$${NMR_API_V1_DIR_INPUT}"); \
	[[ -z "$${CA_FILE_INPUT}" ]] || arguments+=(--ca-file "$${CA_FILE_INPUT}"); \
	[[ -z "$${OUTPUT_INPUT}" ]] || arguments+=(--output "$${OUTPUT_INPUT}"); \
	"$${JOB_PYTHON_INPUT}" -B -P scripts/fetch-nmr-job.py "$${arguments[@]}"

# Capture and count checks share the existing offline Python/RDKit image.
override JOB_INPUT := $(value JOB)
export JOB_INPUT

# Exact script binds are supplied by each caller; results leave through stdout.
job_script_mount = --mount "type=bind,src=$(CURDIR)/scripts/$(1),dst=$(CURDIR)/scripts/$(1),readonly"
define job_run
$(docker_engine) \
image=$$("$${docker[@]}" image inspect --format '{{.Id}}' magnet-deploy/runner-e02-cpu:local); \
"$${docker[@]}" run --rm --init --pull never \
    --network none --read-only --cap-drop ALL --security-opt no-new-privileges:true \
    --user 65532:65532 --cpus 1 --memory 512m --memory-swap 512m --pids-limit 128 \
    --tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m \
    $(2) --workdir "$(CURDIR)/scripts" --entrypoint python "$$image" -B $(1)
endef

.PHONY: check/job-fetch
check/job-fetch:
	@$(call job_run,test_fetch_nmr_job.py,\
		$(call job_script_mount,fetch-nmr-job.py) $(call job_script_mount,test_fetch_nmr_job.py))

.PHONY: test/job-counts
test/job-counts:
	@$(call job_run,test_job_counts.py,\
		$(call job_script_mount,job-counts.py) $(call job_script_mount,test_job_counts.py))

.PHONY: job/counts check/job-counts
job/counts check/job-counts:
	@set -euo pipefail; \
	: "$${JOB_INPUT:?Pass JOB=job:<reference> to select a captured Job}"; \
	tmp=$$(mktemp); trap 'rm -f "$$tmp"' EXIT; \
	jq -s . "job-example/$${JOB_INPUT}"/results/*/*.json | \
	( $(call job_run,job-counts.py,-i $(call job_script_mount,job-counts.py)) ) > "$$tmp"; \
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
	@$(MAKE) --no-print-directory -C si $(if $(filter figures/evaluation,$@),previews,check/previews)

# One export document serves every listed TikZ figure. The manuscript inputs
# their native sources directly; only the web page needs separate SVG files.
define export_svg
$(call texlive_run,container/svg FIGURE="$(1)") > "$(2)/$(1).svg"; \
sed -i -e "s/<a /<a target='_blank' rel='noopener noreferrer' /" -e "s/ xlink:title='[^']*'//" "$(2)/$(1).svg"
endef

$(SVG_OUTPUTS): figures/%.svg: figures/%.tex figures/diagram.tex scripts/figure-svg.tex FORCE
	@set -eu; tmp=$$(mktemp -d figures/.svg.XXXXXX); trap 'rm -rf "$$tmp"' EXIT; \
	$(call export_svg,$*,$$tmp); \
	mv "$$tmp/$*.svg" "figures/$*.svg"

.PHONY: check/figures/svg
check/figures: check/figures/evaluation check/figures/svg

check/figures/svg:
	@set -eu; tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	for name in $(TIKZ_FIGURES); do \
		$(call export_svg,$$name,$$tmp); \
		cmp "figures/$$name.svg" "$$tmp/$$name.svg"; \
	done

# Rebuild an existing PDF if its source-navigation map is missing.
$(MANUSCRIPT_PDF) $(MANUSCRIPT_SYNCTEX) $(MANUSCRIPT_RECORDER) &: Makefile containers/texlive/Dockerfile $(TEX_SOURCES)
	@mkdir -p "$(@D)"
	@$(call texlive_run,container/pdf,$(texlive_output))

FORCE:

clean:
	@$(call texlive_run,container/clean,$(texlive_output))
	rm -f out/arxiv.zip
