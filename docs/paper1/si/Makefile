SHELL := /bin/bash
.DEFAULT_GOAL := check/walkthroughs
SI_DIR := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
REFERENCE_IMAGE ?= magnet-deploy/runner-e02-cpu:local
unexport REFERENCE_CONTEXT
ifeq ($(origin DOCKER_CONTEXT),command line)
override export REFERENCE_CONTEXT := $(value DOCKER_CONTEXT)
endif
export REFERENCE_IMAGE

.PHONY: check/funnel
check/funnel:
	@node "$(SI_DIR)/tests/generation-funnel.cjs"

reference_mount = --mount "type=bind,src=$(SI_DIR)/$(1),dst=/review/$(1),readonly"
define reference_run
set -euo pipefail; \
	: "$${REFERENCE_CONTEXT:?Pass DOCKER_CONTEXT=<local-context> to select the local engine}"; \
	docker=(env -u DOCKER_HOST -u DOCKER_CONTEXT -u DOCKER_TLS -u DOCKER_TLS_VERIFY -u DOCKER_CERT_PATH docker); \
	endpoint=$$("$${docker[@]}" context inspect --format '{{.Endpoints.docker.Host}}' "$$REFERENCE_CONTEXT"); \
	if [[ $$endpoint != unix:///* ]]; then \
		printf '%s\n' 'Cannot run the reference check: select a Docker context using a local Unix socket.' >&2; exit 2; \
	fi; \
	docker+=(--host "$$endpoint"); \
	image=$$("$${docker[@]}" image inspect --format '{{.Id}}' "$$REFERENCE_IMAGE"); \
	"$${docker[@]}" run --rm --init --pull never \
		--network none --read-only --cap-drop ALL --security-opt no-new-privileges \
		--user 65532:65532 --cpus 1 --memory 1g --memory-swap 1g --pids-limit 128 \
		--tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m \
		$(call reference_mount,tests/$(1)) $(2) \
		--entrypoint python "$$image" -B /review/tests/$(1) $(3)
endef

.PHONY: check/walkthroughs
check/walkthroughs:
	@$(call reference_run,walkthrough-reference.py) | node "$(SI_DIR)/tests/walkthrough.cjs"

.PHONY: check/funnel-reference
check/funnel-reference:
	@$(call reference_run,funnel-reference.py,$(call reference_mount,index.html),/review/index.html)

# Browser previews preserve the retained PDF plots, including axes and legends.
EVALUATION_PDFS := $(wildcard $(SI_DIR)/../figures/evaluation/*/K=*/graph-size-feature=on/calibration=sigmoid/*.pdf)
.PHONY: previews check/previews
previews check/previews:
	@set -euo pipefail; tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	for pdf in $(EVALUATION_PDFS); do \
		pdftocairo -svg "$$pdf" "$$tmp/preview.svg"; \
		if [[ $@ == check/previews ]]; then cmp "$${pdf%.pdf}.svg" "$$tmp/preview.svg"; \
		else mv "$$tmp/preview.svg" "$${pdf%.pdf}.svg"; fi; \
	done
