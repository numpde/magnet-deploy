# The generator follows scripts/nmrexp_snapshot.py's data/run/settings layout.
# Only its output family is writable; checks mount the same family read-only.
SHELL := /bin/bash
.DEFAULT_GOAL := check/examples
SI_DIR := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
EXAMPLE_IMAGE ?= magnet-deploy/runner-e02-cpu:local
unexport EXAMPLE_CONTEXT
ifeq ($(origin DOCKER_CONTEXT),command line)
override export EXAMPLE_CONTEXT := $(value DOCKER_CONTEXT)
endif
export EXAMPLE_IMAGE

.PHONY: check/walkthroughs
check/walkthroughs:
	@set -euo pipefail; \
	: "$${EXAMPLE_CONTEXT:?Pass DOCKER_CONTEXT=<local-context> to select the local engine}"; \
	docker=(env -u DOCKER_HOST -u DOCKER_CONTEXT -u DOCKER_TLS -u DOCKER_TLS_VERIFY -u DOCKER_CERT_PATH docker); \
	endpoint=$$("$${docker[@]}" context inspect --format '{{.Endpoints.docker.Host}}' "$$EXAMPLE_CONTEXT"); \
	if [[ $$endpoint != unix:///* ]]; then \
		printf '%s\n' 'Cannot check the walkthroughs: select a Docker context using a local Unix socket.' >&2; exit 2; \
	fi; \
	docker+=(--host "$$endpoint"); \
	"$${docker[@]}" run --rm --pull never \
		--network none --read-only --cap-drop ALL --security-opt no-new-privileges \
		--user 65532:65532 --cpus 1 --memory 1g --pids-limit 128 \
		--tmpfs /tmp:rw,nosuid,nodev,size=64m \
		--mount "type=bind,src=$(SI_DIR)/tests/walkthrough-reference.py,dst=/review/reference.py,readonly" \
		--entrypoint python "$$EXAMPLE_IMAGE" -B /review/reference.py \
	| node "$(SI_DIR)/tests/walkthrough.cjs"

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

.PHONY: examples check/examples
examples check/examples:
	@set -euo pipefail; \
	: "$${EXAMPLE_CONTEXT:?Pass DOCKER_CONTEXT=<local-context> to select the local engine}"; \
	docker=(env -u DOCKER_HOST -u DOCKER_CONTEXT -u DOCKER_TLS -u DOCKER_TLS_VERIFY -u DOCKER_CERT_PATH docker); \
	endpoint=$$("$${docker[@]}" context inspect --format '{{.Endpoints.docker.Host}}' "$$EXAMPLE_CONTEXT"); \
	if [[ $$endpoint != unix:///* ]]; then \
		printf '%s\n' 'Cannot record SI examples: select a Docker context using a local Unix socket.' >&2; exit 2; \
	fi; \
	docker+=(--host "$$endpoint"); \
	image=$$("$${docker[@]}" image inspect --format '{{.Id}}' "$$EXAMPLE_IMAGE"); \
	export EXAMPLE_RUNNER_IMAGE_ID="$$image"; \
	arguments=(); access=,readonly; worker=65532:65532; \
	if [[ $@ == examples ]]; then \
		access=; worker="$$(id -u):$$(id -g)"; \
		security=$$("$${docker[@]}" info --format '{{json .SecurityOptions}}'); \
		if jq -e 'index("name=rootless") != null' <<< "$$security" >/dev/null; then worker=0:0; fi; \
	else \
		data_path=$$(sed -n 's|.*src="../scripts/generate-examples/\([^"]*\)".*|\1|p' "$(SI_DIR)/index.html"); \
		: "$${data_path:?Cannot check SI examples: index.html must link a generated replay snapshot}"; \
		arguments=(--check "/review/scripts/generate-examples/$$data_path"); \
	fi; \
	export EXAMPLE_GIT_COMMIT=$$(git -C "$(SI_DIR)" rev-parse HEAD); \
	export EXAMPLE_GIT_DIRTY=$$(if [[ -n $$(git -C "$(SI_DIR)" status --porcelain --untracked-files=no) ]]; then printf 1; else printf 0; fi); \
	"$${docker[@]}" run --rm --init --pull never \
		--network none --read-only --cap-drop ALL --security-opt no-new-privileges \
		--user "$$worker" --cpus 1 --memory 1g --memory-swap 1g --pids-limit 128 \
		--tmpfs /tmp:rw,nosuid,nodev,size=64m \
		--env EXAMPLE_GIT_COMMIT --env EXAMPLE_GIT_DIRTY --env EXAMPLE_RUNNER_IMAGE_ID \
		--mount "type=bind,src=$(SI_DIR)/../scripts/generate-examples.py,dst=/review/scripts/generate-examples.py,readonly" \
		--mount "type=bind,src=$(SI_DIR)/../scripts/generate-examples,dst=/review/scripts/generate-examples$$access" \
		--entrypoint python "$$image" -B /review/scripts/generate-examples.py "$${arguments[@]}"
