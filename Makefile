# Public operator and verification index. Deployment and runner operations
# delegate to repository-owned scripts; Make directly owns the explicit
# build/check recipes and captures command-line inputs without reinterpreting
# them.
SHELL := bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := help
override REPOSITORY_ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))

override TEST_COMPOSE_PROJECT := magnet-deploy-test
override TEST_COMPOSE_FILE := compose/test.yml
# Default checks are unattended even when Make itself has a controlling
# terminal; code under test must not turn fixture inputs into operator prompts.
override IMAGE_PLATFORM := linux/amd64
override TEST_BASE_IMAGE := $(shell scripts/test-base-image.sh)
override NMR_API_V1_REVISION := 27c8b94075961ffb057f1ad28e5d52e9f991acd6
override INSTALLED_TEST_TARGETS := check/container-posture test/unit test/contract test/integration
# One optional, exact test module on the existing suite goals. Capture a
# literal command-line value without expanding Make syntax supplied by users.
override SELECTED_TEST_INPUT := $(value TEST)
override SELECTED_TEST_ORIGIN := $(origin TEST)
unexport TEST
export SELECTED_TEST_INPUT SELECTED_TEST_ORIGIN
# Aggregate make test must not silently become a partial run, even with -j.
ifneq ($(filter test,$(MAKECMDGOALS)),)
ifneq ($(SELECTED_TEST_ORIGIN),undefined)
$(error Cannot select a test: aggregate make test always runs every module; use one installed suite target with TEST=test_<module>.py)
endif
endif
export TEST_BASE_IMAGE IMAGE_PLATFORM

# Command-line inputs are untrusted Make syntax. Capture their literal values
# once; operation owners validate them before using them as paths or selectors.
override RUNNER_INPUT := $(value RUNNER)
override TARGET_INPUT := $(value TARGET)
override PRODUCT_INPUT := $(value PRODUCT)
override PRODUCT_INPUT_ORIGIN := $(origin PRODUCT)
ifneq ($(origin SHARED_SETTINGS),undefined)
$(error SHARED_SETTINGS is not used; set delivery.project and delivery.socket_group_id in config/deployments/<name>/provider.toml)
endif
override WHEELHOUSE_INPUT := $(value WHEELHOUSE)
override WHEELHOUSE_INPUT_ORIGIN := $(origin WHEELHOUSE)
unexport WHEELHOUSE
export WHEELHOUSE_INPUT WHEELHOUSE_INPUT_ORIGIN
ifneq ($(WHEELHOUSE_INPUT_ORIGIN),undefined)
ifneq ($(filter-out help packages/wheelhouse test-image/base/build build,$(MAKECMDGOALS)),)
$(error Cannot use WHEELHOUSE: select packages/wheelhouse, test-image/base/build, build or help)
endif
endif
override PROVIDER_CORE_ARTIFACTS_INPUT := $(value PROVIDER_CORE_ARTIFACTS)
override PROVIDER_CORE_ARTIFACTS_INPUT_ORIGIN := $(origin PROVIDER_CORE_ARTIFACTS)
unexport PROVIDER_CORE_ARTIFACTS
export PROVIDER_CORE_ARTIFACTS_INPUT PROVIDER_CORE_ARTIFACTS_INPUT_ORIGIN
ifneq ($(PROVIDER_CORE_ARTIFACTS_INPUT_ORIGIN),undefined)
ifneq ($(filter-out help test-image/base/build,$(MAKECMDGOALS)),)
$(error Cannot use PROVIDER_CORE_ARTIFACTS: select test-image/base/build or help)
endif
endif
ifneq ($(PRODUCT_INPUT_ORIGIN),undefined)
ifneq ($(filter-out help,$(MAKECMDGOALS)),)
$(error Cannot use PRODUCT: named deployments select their checked-in product_id; omit PRODUCT)
endif
endif
override DEPLOYMENT_INPUT := $(value DEPLOYMENT)
override IMPLEMENTATION_INPUT := $(value IMPLEMENTATION)
override RUNNER_INPUT_ORIGIN := $(origin RUNNER)
override TARGET_INPUT_ORIGIN := $(origin TARGET)
override NETWORK_INTERFACE_INPUT := $(value NETWORK_INTERFACE)
override NETWORK_INTERFACE_INPUT_ORIGIN := $(origin NETWORK_INTERFACE)
ifneq ($(NETWORK_INTERFACE_INPUT_ORIGIN),undefined)
ifneq ($(filter-out help packages/wheelhouse,$(MAKECMDGOALS)),)
$(error Cannot use NETWORK_INTERFACE: select packages/wheelhouse or help; image builds consume WHEELHOUSE offline)
endif
endif
override DEPLOYMENT_INPUT_ORIGIN := $(origin DEPLOYMENT)
override IMPLEMENTATION_INPUT_ORIGIN := $(origin IMPLEMENTATION)
override GPU_DEVICE_INPUT := $(value GPU_DEVICE)
override GPU_DEVICE_INPUT_ORIGIN := $(origin GPU_DEVICE)
override NMR_API_V1_DIR_INPUT := $(value NMR_API_V1_DIR)
override NMR_API_V1_DIR_INPUT_ORIGIN := $(origin NMR_API_V1_DIR)
override NMR_API_V1_CANDIDATE_REVISION_INPUT := $(value NMR_API_V1_CANDIDATE_REVISION)
override NMR_API_V1_CANDIDATE_REVISION_INPUT_ORIGIN := $(origin NMR_API_V1_CANDIDATE_REVISION)
override MAGNET_DIR_INPUT := $(value MAGNET_DIR)
override E01_CHECKPOINT_INPUT := $(value E01_CHECKPOINT)
override E01_CHECKPOINT_INPUT_ORIGIN := $(origin E01_CHECKPOINT)
override E01_CONFIG_INPUT := $(value E01_CONFIG)
override E01_CONFIG_INPUT_ORIGIN := $(origin E01_CONFIG)
override E02_CHECKPOINT_INPUT := $(value E02_CHECKPOINT)
override E02_CHECKPOINT_INPUT_ORIGIN := $(origin E02_CHECKPOINT)
override E02_CONFIG_INPUT := $(value E02_CONFIG)
override E02_CONFIG_INPUT_ORIGIN := $(origin E02_CONFIG)
override G01_CHECKPOINT_INPUT := $(value G01_CHECKPOINT)
override G01_CHECKPOINT_INPUT_ORIGIN := $(origin G01_CHECKPOINT)
override G01_CONFIG_INPUT := $(value G01_CONFIG)
override G01_CONFIG_INPUT_ORIGIN := $(origin G01_CONFIG)
override API_ORIGIN_INPUT := $(value API_ORIGIN)
override API_ORIGIN_INPUT_ORIGIN := $(origin API_ORIGIN)
override PROJECT_REF_INPUT := $(value PROJECT_REF)
override PROJECT_REF_INPUT_ORIGIN := $(origin PROJECT_REF)
override PROVIDER_REF_INPUT := $(value PROVIDER_REF)
override PROVIDER_REF_INPUT_ORIGIN := $(origin PROVIDER_REF)
override CLIENT_CREDENTIAL_INPUT := $(value CLIENT_CREDENTIAL)
override CLIENT_CREDENTIAL_INPUT_ORIGIN := $(origin CLIENT_CREDENTIAL)
override OUTPUT_INPUT := $(value OUTPUT)
override OUTPUT_INPUT_ORIGIN := $(origin OUTPUT)
override API_CLIENT_IMAGE_INPUT := $(value API_CLIENT_IMAGE)
override API_CLIENT_IMAGE_INPUT_ORIGIN := $(origin API_CLIENT_IMAGE)
override G01_RUNNER_IMAGE_INPUT := $(value G01_RUNNER_IMAGE)
override G01_RUNNER_IMAGE_INPUT_ORIGIN := $(origin G01_RUNNER_IMAGE)
unexport API_ORIGIN PROJECT_REF CLIENT_CREDENTIAL OUTPUT API_CLIENT_IMAGE G01_RUNNER_IMAGE
export API_ORIGIN_INPUT API_ORIGIN_INPUT_ORIGIN PROJECT_REF_INPUT PROJECT_REF_INPUT_ORIGIN
export PROVIDER_REF_INPUT PROVIDER_REF_INPUT_ORIGIN
export CLIENT_CREDENTIAL_INPUT CLIENT_CREDENTIAL_INPUT_ORIGIN OUTPUT_INPUT OUTPUT_INPUT_ORIGIN
export API_CLIENT_IMAGE_INPUT API_CLIENT_IMAGE_INPUT_ORIGIN G01_RUNNER_IMAGE_INPUT G01_RUNNER_IMAGE_INPUT_ORIGIN

# Docker-backed operations require an explicit local context or an interactive
# choice. Resolve its Unix socket once, then pass that endpoint to every Docker
# client and recursive Make in this operation. Recursive Make receives an
# explicit internal command-line handoff; MAKELEVEL alone is not proof that an
# inherited endpoint was selected by this operation.
override DOCKER_CONTEXT_INPUT := $(value DOCKER_CONTEXT)
override DOCKER_CONTEXT_INPUT_ORIGIN := $(origin DOCKER_CONTEXT)
unexport DOCKER_CONTEXT MAGNET_DOCKER_ENDPOINT DOCKER_HOST DOCKER_TLS_VERIFY DOCKER_CERT_PATH
export DOCKER_CONTEXT_INPUT DOCKER_CONTEXT_INPUT_ORIGIN
# `$(shell ...)` does not inherit Make's exported variables. Pass these values
# as shell-quoted arguments so the selector sees literal Make inputs safely.
shell_quote = '$(subst ','"'"',$(1))'
override DOCKER_MAKE_GOALS := packages/wheelhouse test-image/base/build check/test-image \
	provider/lock/write provider/lock/check runner/lock/write runner/lock/check runner/lock/upgrade runner/lock/candidate \
	provider/test/g01/api \
	packages/images/retire upstream-contracts/check upstream-contracts/write upstream-contracts/diff \
	provider-contract-migration/accept check/container-posture check/wheelhouse check/runner-lock check/provider-lock check/g01-provider-peer \
	test/unit test/contract test/integration test/generation-oom test
ifneq ($(filter $(DOCKER_MAKE_GOALS),$(MAKECMDGOALS)),)
override DOCKER_ENDPOINT_OVERRIDES := $(foreach variable,DOCKER_HOST DOCKER_TLS_VERIFY DOCKER_CERT_PATH,$(if $(filter command line,$(origin $(variable))),$(variable)))
ifneq ($(strip $(DOCKER_ENDPOINT_OVERRIDES)),)
$(error Docker endpoint override $(DOCKER_ENDPOINT_OVERRIDES) is not a Make input; select DOCKER_CONTEXT=<local-context-name>)
endif
override MAGNET_DOCKER_ENDPOINT := $(shell python3 -B -P scripts/select-docker-endpoint.py \
	$(call shell_quote,$(value DOCKER_CONTEXT_INPUT_ORIGIN)) \
	$(call shell_quote,$(value DOCKER_CONTEXT_INPUT)) \
	$(call shell_quote,$(value MAGNET_DOCKER_ENDPOINT)) \
	$(call shell_quote,$(origin MAGNET_DOCKER_ENDPOINT)) \
	$(call shell_quote,$(MAKELEVEL)) \
	$(call shell_quote,$(value PATH)))
ifeq ($(strip $(MAGNET_DOCKER_ENDPOINT)),)
$(error Cannot select a Docker endpoint for this operation; see the context-selection diagnostic above)
endif
override DOCKER_HOST := $(MAGNET_DOCKER_ENDPOINT)
export MAGNET_DOCKER_ENDPOINT DOCKER_HOST
endif
override DOCKER_COMMAND = docker --host "$${MAGNET_DOCKER_ENDPOINT:?Make did not select a Docker context for this goal}"
override DOCKER_CONTEXT_FORWARD = MAGNET_DOCKER_ENDPOINT=$(call shell_quote,$(MAGNET_DOCKER_ENDPOINT))
override DOCKER_COMPOSE = $(DOCKER_COMMAND) compose
override TEST_COMPOSE_CMD = $(DOCKER_COMPOSE) -p $(TEST_COMPOSE_PROJECT) -f $(TEST_COMPOSE_FILE)
override TEST_COMPOSE_RUN_CMD = $(TEST_COMPOSE_CMD) run --pull never --rm --no-deps --no-TTY
# GNU Make auto-exports command-line variables and expands recursive values in
# the process. Never let raw operator inputs cross into a recipe environment.
unexport DEPLOYMENT IMPLEMENTATION PROVIDER_REF RUNNER TARGET PRODUCT NETWORK_INTERFACE GPU_DEVICE NMR_API_V1_DIR NMR_API_V1_CANDIDATE_REVISION MAGNET_DIR E01_CHECKPOINT E01_CONFIG E02_CHECKPOINT E02_CONFIG G01_CHECKPOINT G01_CONFIG
export DEPLOYMENT_INPUT DEPLOYMENT_INPUT_ORIGIN
override export REPRO_EXPLICIT_INPUTS := $(foreach name,DOCKER_CONTEXT DEPLOYMENT PROFILE WHEELHOUSE,$(if $(filter command line,$(origin $(name))),$(name)))
override export REPRO_DOCKER_CONTEXT := $(value DOCKER_CONTEXT)
override export REPRO_DEPLOYMENT := $(value DEPLOYMENT)
override export REPRO_PROFILE := $(value PROFILE)
override export REPRO_WHEELHOUSE := $(value WHEELHOUSE)
unexport PROFILE
export IMPLEMENTATION_INPUT IMPLEMENTATION_INPUT_ORIGIN
export RUNNER_INPUT TARGET_INPUT RUNNER_INPUT_ORIGIN TARGET_INPUT_ORIGIN
export PRODUCT_INPUT PRODUCT_INPUT_ORIGIN
export NETWORK_INTERFACE_INPUT NETWORK_INTERFACE_INPUT_ORIGIN
export GPU_DEVICE_INPUT GPU_DEVICE_INPUT_ORIGIN
export NMR_API_V1_DIR_INPUT NMR_API_V1_DIR_INPUT_ORIGIN
export NMR_API_V1_CANDIDATE_REVISION_INPUT NMR_API_V1_CANDIDATE_REVISION_INPUT_ORIGIN
export MAGNET_DIR_INPUT
export E01_CHECKPOINT_INPUT E01_CHECKPOINT_INPUT_ORIGIN
export E01_CONFIG_INPUT E01_CONFIG_INPUT_ORIGIN
export E02_CHECKPOINT_INPUT E02_CHECKPOINT_INPUT_ORIGIN
export E02_CONFIG_INPUT E02_CONFIG_INPUT_ORIGIN
export G01_CHECKPOINT_INPUT G01_CHECKPOINT_INPUT_ORIGIN
export G01_CONFIG_INPUT G01_CONFIG_INPUT_ORIGIN

# Docker access as root would hide ownership mistakes that the reviewed lane is
# meant to expose. Keep the host/container privilege boundary explicit.
override NON_ROOT_GUARD = if [[ ! "$$(id -u)" =~ ^[1-9][0-9]*$$ || ! "$$(id -g)" =~ ^[1-9][0-9]*$$ ]]; then printf '%s\n' 'Cannot run the Docker-backed target $@ with user or primary group ID 0.' 'Run this target as a non-root user with a non-root primary group and access to the Docker daemon.' >&2; exit 2; fi

.PHONY: help test-image/base/build check/test-image provider/lock/write provider/lock/check runner/list runner/lock/write runner/lock/check runner/lock/upgrade upstream-contracts/write upstream-contracts/check upstream-contracts/diff provider-contract-migration/accept e01-closure/write e01-closure/check e01-release/write e01-release/check e02-closure/write e02-closure/check e02-release/write e02-release/check g01-closure/write g01-closure/check check/product-runner-inputs check/operator-git check/runner-selector $(INSTALLED_TEST_TARGETS) test
.PHONY: g01-release/write g01-release/check check/g01-release-inputs packages/images/retire

help:
	@printf '%s\n' \
		'Runtime: make config|up|down|status|logs DEPLOYMENT=<name> DOCKER_CONTEXT=<local-context>' \
		'  Choose deployments/localhost or deployments/nmr-dapp32-com. Up never builds or pulls.' \
		'  The selected image validates startup inputs before clean provider retirement.' \
		'  Validation evidence and outstanding qualification limits: notes/041_deferred_20261026.txt.' \
		'Acquisition: make packages/wheelhouse WHEELHOUSE=<directory> NETWORK_INTERFACE=system RUNNER=<runner|all> TARGET=<target|all>' \
		'Locks: make provider/lock/check or runner/lock/check RUNNER=<runner> TARGET=<target>' \
		'Image retirement: make packages/images/retire DOCKER_CONTEXT=<local-context>' \
		'Offline build: make build PROFILE=<provider-default|provider-proart|runner-e01-cpu|runner-e02-cpu|runner-g01-cpu> WHEELHOUSE=<pool> DOCKER_CONTEXT=<local-context>' \
		'Checks: make test/unit|test/contract|test/integration.' \
		'Old generation install/update and runner-proof controllers are retired; unsupported responsibilities are explicitly deferred.'

runner/list:
	@scripts/list-runner-targets.sh

.PHONY: packages/wheelhouse
packages/wheelhouse:
	@bash scripts/download-wheels.sh

.PHONY: provider-tools/verify-checked-in-source-hashes provider-tools/update-checked-in-source-from-pinned-release provider-tools/import-checked-in-source
provider-tools/verify-checked-in-source-hashes:
	@python3 -I -S -B make/bootstrap/acquisition/acquisition_tool/source_update.py verify --source-dir make/bootstrap/acquisition

provider-tools/update-checked-in-source-from-pinned-release:
	@bash make/bootstrap/acquisition/acquisition_tool/maintain_source.sh update --source-dir make/bootstrap/acquisition --pin-file make/bootstrap/release.json

provider-tools/import-checked-in-source: private export SOURCE_ARCHIVE_INPUT := $(if $(filter command line,$(origin INPUT_RELEASE_ARCHIVE)),$(value INPUT_RELEASE_ARCHIVE))
provider-tools/import-checked-in-source:
	@test -n "$${SOURCE_ARCHIVE_INPUT}" || { printf '%s\n' 'Set INPUT_RELEASE_ARCHIVE=<archive path> on the Make command line.' >&2; exit 2; }
	@python3 -I -S -B make/bootstrap/acquisition/acquisition_tool/source_update.py import --source-dir make/bootstrap/acquisition --pin-file make/bootstrap/release.json --archive "$${SOURCE_ARCHIVE_INPUT}"

# Prepare dependencies from the explicitly selected cache. The local tag is
# derived from the Dockerfile, both locks and the shared release pin.
test-image/base/build:
	@$(NON_ROOT_GUARD); bash scripts/test-base-build.sh; \
	source scripts/image-operation-lock.sh; retire_images_after_build "$(CURDIR)"

# One shared prerequisite rebuilds current checkout content exactly once per
# Make invocation. Focused targets remain safe alone; one aggregate no longer
# starts four repeated or parallel writes to the shared image tag. The local
# base guard prevents Compose from replacing preparation with a pull.
check/test-image:
	@$(NON_ROOT_GUARD); \
	( \
	source scripts/image-operation-lock.sh; hold_image_operation_lock "$(CURDIR)"; \
	inspection_status=0; \
	inspection="$$($(DOCKER_COMMAND) image inspect --format '{{.Id}}' "$(TEST_BASE_IMAGE)" 2>&1)" || inspection_status=$$?; \
	if (( inspection_status == 130 || inspection_status == 143 )); then exit "$$inspection_status"; fi; \
	if (( inspection_status != 0 )); then \
		inspection="$${inspection#$$'\n'}"; \
		[[ -n "$$inspection" ]] || inspection='Docker returned no diagnostic.'; \
		printf '%s\n' \
			'Cannot prepare the checkout test image: Docker could not inspect its exact local dependency base.' \
			"  required image: $(TEST_BASE_IMAGE)" \
			'  Docker diagnostic:' "$$inspection" \
			'If Docker is available and the image is absent, run: make test-image/base/build WHEELHOUSE=/absolute/wheelhouse' >&2; \
		exit 2; \
	fi; \
	$(TEST_COMPOSE_CMD) config --quiet; \
	$(TEST_COMPOSE_CMD) build python-unit-test-runner \
	); \
	source scripts/image-operation-lock.sh; retire_images_after_build "$(CURDIR)"

provider/lock/write provider/lock/check:
	@scripts/dependency-lock.sh "$(@F)"

# The script owns literal-selector validation and the no-partial-write boundary.
# Keeping it behind Make preserves one reviewed operator entrypoint.
.PHONY: runner/lock/candidate
runner/lock/write runner/lock/check runner/lock/upgrade runner/lock/candidate:
	@scripts/runner-lock.sh "$(@F)"

.PHONY: up down config status logs
.PHONY: tmp/clean tmp/timer/install
tmp/clean:
	@python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" clean

tmp/timer/install:
	@python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" timer-install

up down:
	@$(NON_ROOT_GUARD); source make/bootstrap/acquisition/tools/operator.sh "$(REPOSITORY_ROOT)"; \
	deployment=$$(choose DEPLOYMENT '$(notdir $(patsubst %/,%,$(wildcard deployments/*/)))'); \
	select_docker; exec bash "$(REPOSITORY_ROOT)/make/deploy.sh" "$@" "$$docker_host" "$$deployment"

config status logs:
	@$(NON_ROOT_GUARD); source make/bootstrap/acquisition/tools/operator.sh "$(REPOSITORY_ROOT)"; \
	deployment=$$(choose DEPLOYMENT '$(notdir $(patsubst %/,%,$(wildcard deployments/*/)))'); \
	select_docker; PYTHONPATH="$(REPOSITORY_ROOT)" python3 -B -m make.runtime "$@" --host "$$docker_host" --deployment "$$deployment"

.PHONY: build
build:
	@$(NON_ROOT_GUARD); source make/bootstrap/acquisition/tools/operator.sh "$(REPOSITORY_ROOT)"; \
	profile=$$(choose PROFILE 'provider-default provider-proart runner-e01-cpu runner-e02-cpu runner-g01-cpu'); \
	pool=$$(choose WHEELHOUSE); select_docker; \
	PYTHONPATH="$(REPOSITORY_ROOT)" python3 -B -m make.build --host "$$docker_host" --profile "$$profile" --pool "$$pool"

packages/images/retire:
	@python3 -B -P scripts/retire-images.py

# This is identity verification, not host-Python inference. Keeping it in the
# default lane makes a dirty copied source or artifact fail before Docker.
check/product-runner-inputs:
	@scripts/check-product-runner-inputs.sh

# Exporting one exact Git object makes sibling worktree state irrelevant. Python
# still runs only in the reviewed networkless container. Check and write also
# verify the pinned signature parser; candidate diff renders projection inputs
# only, so compatibility drift cannot hide the facts the operator needs to see.
upstream-contracts/check upstream-contracts/write upstream-contracts/diff:
	@$(NON_ROOT_GUARD); \
	action='$(@F)'; \
	. scripts/operator-input.sh; \
	. scripts/operator-git.sh; \
	NMR_API_V1_DIR=''; revision='$(NMR_API_V1_REVISION)'; \
	resolve_operator_input NMR_API_V1_DIR NMR_API_V1_DIR \
		"$${NMR_API_V1_DIR_INPUT_ORIGIN:-}" "$${NMR_API_V1_DIR_INPUT:-}"; \
	if [[ -z "$$NMR_API_V1_DIR" || "$$NMR_API_V1_DIR" != /* ]]; then printf '%s\n' 'Cannot project the NMR API contract: NMR_API_V1_DIR is not an absolute checkout path.' 'Pass NMR_API_V1_DIR=/absolute/path/to/nmr-api-v1 and retry.' >&2; exit 2; fi; \
	case "$$action" in \
	diff) \
		candidate_revision=''; \
		resolve_operator_input candidate_revision NMR_API_V1_CANDIDATE_REVISION \
			"$${NMR_API_V1_CANDIDATE_REVISION_INPUT_ORIGIN:-}" "$${NMR_API_V1_CANDIDATE_REVISION_INPUT:-}"; \
		revision="$$candidate_revision"; \
		require_selected_git_revision nmr-api-v1-candidate "$$NMR_API_V1_DIR" "$$revision"; \
		;; \
	check|write) \
		require_pinned_git_revision nmr-api-v1 "$$NMR_API_V1_DIR" "$$revision" origin main; \
		;; \
	esac; \
	$(MAKE) --no-print-directory $(DOCKER_CONTEXT_FORWARD) check/test-image; \
	repo_root=$$(pwd -P); identity=(); selected_engine_identity_map identity magnet-deploy/python-unit-test:local \
		'upstream projection' "$$(id -u)" "$$(id -g)" 0 0; \
	operation=prepare; [[ "$$action" != check ]] || operation=check; \
	checkout_revision=$$(git rev-parse HEAD); \
	run=$$(python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" begin --operation "$$operation" --profile "upstream-$$action" \
		--engine "$$MAGNET_DOCKER_ENDPOINT" --revision "$$checkout_revision" --output projection.json); \
	printf 'Upstream projection record: %s\n' "$$run" >&2; \
	tmp="$$run/inputs"; umask 077; \
	[[ $$(stat -c %d "$$tmp") == $$(stat -c %d contracts/upstream) ]]; \
	mkdir -m 0755 "$$tmp/source" "$$tmp/rendered"; \
	source_paths=(nmr_api/provider/schemas nmr_api/provider/openapi/openapi.v1.json); \
	if [[ "$$action" != diff ]]; then source_paths+=( \
		nmr_api/datetimes.py \
		nmr_api/request_ids.py \
		nmr_api/request_errors.py \
		nmr_api/problem_kinds.py \
		nmr_api/problem_vocabulary.py \
		nmr_api/security/_validation.py \
		nmr_api/security/credential_refs.py \
		nmr_api/security/principal_refs.py \
		nmr_api/security/authentication/_rfc9421_profile.py \
		nmr_api/security/authentication/_rfc9421_target.py \
		nmr_api/security/authentication/_rfc9421_types.py \
		nmr_api/security/authentication/errors.py \
	); fi; \
	GIT_NO_REPLACE_OBJECTS=1 git -C "$$NMR_API_V1_DIR" archive --format=tar --output="$$tmp/source.tar" \
		"$$revision" -- "$${source_paths[@]}"; \
	tar -xf "$$tmp/source.tar" -C "$$tmp/source"; chmod -R a+rX "$$tmp/source"; \
	if [[ "$$action" != diff ]]; then \
		$(TEST_COMPOSE_CMD) run --pull never --rm --no-deps --entrypoint python \
			--volume "$$tmp/source:/upstream:ro" \
			python-unit-test-runner -P /test-suites/repository/verify_upstream_http_signing.py \
			--source /upstream; \
	fi; \
	$(TEST_COMPOSE_CMD) run --pull never --rm --no-deps --user "$${identity[0]}:$${identity[1]}" --entrypoint python \
		--volume "$$tmp/source:/upstream:ro" --volume "$$tmp/rendered:/rendered" \
		python-unit-test-runner -P /test-suites/repository/render_upstream_projection.py \
		--source /upstream --output-parent /rendered --source-revision "$$revision"; \
	case "$$action" in \
	check) \
		diff -ru contracts/upstream/nmr_api_v1 "$$tmp/rendered/nmr_api_v1"; \
		;; \
	diff) \
		$(TEST_COMPOSE_CMD) run --pull never --rm --no-deps --entrypoint python \
			--volume "$$tmp/rendered:/rendered:ro" \
			python-unit-test-runner -P /test-suites/repository/report_upstream_projection_delta.py \
			--base /contracts/upstream/nmr_api_v1 --candidate /rendered/nmr_api_v1; \
		;; \
	write) \
		stage="$$tmp/projection-stage"; old="$$tmp/predecessor"; \
		trap 'if [[ -d "$$old" && ! -e contracts/upstream/nmr_api_v1 ]]; then mv "$$old" contracts/upstream/nmr_api_v1; fi' EXIT; \
		cp -a "$$tmp/rendered/nmr_api_v1" "$$stage"; \
		mv contracts/upstream/nmr_api_v1 "$$old"; mv "$$stage" contracts/upstream/nmr_api_v1; \
		if ! rm -rf "$$old"; then \
			printf '%s\n' \
				'The updated NMR API contract projection is installed, but its predecessor could not be removed.' \
				"Inspect any predecessor content remaining at: $$old" >&2; \
			exit 2; \
		fi; \
		;; \
	esac; \
	manifest_digest=$$(sha256sum "$$tmp/rendered/nmr_api_v1/manifest.json"); \
	printf '{"action":"%s","source_revision":"%s","manifest_sha256":"%s"}\n' \
		"$$action" "$$revision" "$${manifest_digest%% *}" > "$$run/projection.json"; \
	python3 -B make/bootstrap/acquisition/tools/work.py --root "$(REPOSITORY_ROOT)" complete "$$run"

provider-contract-migration/accept: upstream-contracts/check
	@$(MAKE) --no-print-directory $(DOCKER_CONTEXT_FORWARD) test

# This external-sibling projection is intentionally outside `make test`: a
# deploy checkout does not imply that the research checkout is present.
e01-closure/check e01-closure/write:
	@MAGNET_DIR="$${MAGNET_DIR_INPUT}" models/e_01_jvae_nmrexp/render_magnet_closure.sh "--$(@F)"

e01-release/check:
	@models/e_01_jvae_nmrexp/render_release.sh --check

e01-release/write:
	@models/e_01_jvae_nmrexp/render_release.sh --write

e02-closure/check e02-closure/write:
	@MAGNET_DIR="$${MAGNET_DIR_INPUT}" models/e_02_ch_nmrexp/render_magnet_closure.sh "--$(@F)"

e02-release/check:
	@models/e_02_ch_nmrexp/render_release.sh --check

e02-release/write:
	@models/e_02_ch_nmrexp/render_release.sh --write

g01-closure/check g01-closure/write:
	@MAGNET_DIR="$${MAGNET_DIR_INPUT}" models/g_01_nmr_forward/render_magnet_closure.sh "--$(@F)"

g01-release/check:
	@models/g_01_nmr_forward/render_release.sh --check

g01-release/write:
	@models/g_01_nmr_forward/render_release.sh --write

check/container-posture: override INSTALLED_TEST_DIRECTORY := repository
.PHONY: check/docker-context
check/docker-context:
	@python3 -B -P repository_checks/check_docker_context.py


.PHONY: check/wheelhouse
check/wheelhouse: check/test-image
	@$(TEST_COMPOSE_RUN_CMD) python-unit-test-runner /test-suites/repository --pattern test_wheel_download.py
	@$(TEST_COMPOSE_RUN_CMD) python-unit-test-runner /test-suites/repository --pattern test_wheelhouse_tool_asset.py
	@$(TEST_COMPOSE_RUN_CMD) python-unit-test-runner /test-suites/repository --pattern test_provider_wheel_report.py
.PHONY: check/runner-lock
check/runner-lock: check/test-image
	@$(TEST_COMPOSE_RUN_CMD) python-unit-test-runner /test-suites/repository --pattern test_runner_lock.py
.PHONY: check/provider-lock
check/provider-lock: check/test-image
	@$(TEST_COMPOSE_RUN_CMD) python-unit-test-runner /test-suites/repository --pattern test_dependency_lock.py

# A suite target determines the directory; TEST only narrows its test module.
# Do not use a recursive $(@F) for the directory: prerequisite recipes have
# their own automatic target name.
test/unit: override INSTALLED_TEST_DIRECTORY := unit
test/contract: override INSTALLED_TEST_DIRECTORY := contract
test/integration: override INSTALLED_TEST_DIRECTORY := integration

.PHONY: check/test-selection
check/test-selection:
	@if [[ '$(origin TEST_SUITE)' == 'command line' || '$(origin TEST_FILE)' == 'command line' ]]; then \
		printf '%s\n' 'Cannot select a test: TEST_SUITE and TEST_FILE were retired. Use an existing suite target and optional TEST=test_<module>.py.' >&2; \
		exit 2; \
	fi; \
	if [[ "$$SELECTED_TEST_ORIGIN" != undefined ]]; then \
		[[ "$$SELECTED_TEST_ORIGIN" == 'command line' ]] || { \
			printf '%s\n' 'Cannot select a test: TEST must be provided on the Make command line, not inherited from the environment.' >&2; exit 2; \
		}; \
		if [[ '$(words $(filter $(INSTALLED_TEST_TARGETS),$(MAKECMDGOALS)))' != 1 || \
		      -n '$(filter-out $(INSTALLED_TEST_TARGETS),$(MAKECMDGOALS))' ]]; then \
			printf '%s\n' 'Cannot select a test: use exactly one of $(INSTALLED_TEST_TARGETS). Aggregate make test always runs all suites.' >&2; exit 2; \
		fi; \
		[[ "$$SELECTED_TEST_INPUT" =~ ^test_[A-Za-z0-9_]+\.py$$ ]] || { \
			printf '%s\n' 'Cannot select a test: TEST must be exactly one test_<module>.py filename, without a path or glob.' >&2; exit 2; \
		}; \
		case '$(INSTALLED_TEST_DIRECTORY)' in \
			repository) directory=repository_checks ;; \
			unit|contract|integration) directory='tests/$(INSTALLED_TEST_DIRECTORY)' ;; \
			*) printf '%s\n' 'Cannot select a test: the requested suite has no installed test directory.' >&2; exit 2 ;; \
		esac; \
		[[ -f "$$directory/$$SELECTED_TEST_INPUT" ]] || { \
			printf '%s\n' "Cannot select a test: $$SELECTED_TEST_INPUT does not belong to $$directory." >&2; exit 2; \
		}; \
	fi

# Enforce the same validation-before-image ordering under parallel Make.
# Only top-level suite/aggregate goals need this edge; an inherited TEST
# must not invalidate recursive check/test-image operations.
ifneq ($(filter $(INSTALLED_TEST_TARGETS) test,$(MAKECMDGOALS)),)
check/test-image: check/test-selection
endif

# Validation runs before Docker-backed selection; the runner itself rejects
# empty discovery. Without TEST no pattern is sent, preserving full suites.
$(INSTALLED_TEST_TARGETS): check/test-selection check/test-image
	@pattern=(); \
	if [[ "$$SELECTED_TEST_ORIGIN" == 'command line' ]]; then \
		pattern=(--pattern "$$SELECTED_TEST_INPUT"); \
	fi; \
	$(TEST_COMPOSE_RUN_CMD) python-unit-test-runner \
		"/test-suites/$(INSTALLED_TEST_DIRECTORY)" "$${pattern[@]}"

.PHONY: test/generation-oom
test/generation-oom:
	@$(NON_ROOT_GUARD); \
	$(MAKE) --no-print-directory $(DOCKER_CONTEXT_FORWARD) check/test-image; \
	bash scripts/test-generation-oom.sh


check/operator-git:
	@repository_checks/check-operator-git.sh

# Exercise GNU Make itself: command-line variables are recursive Make syntax,
# so a shell-only selector test cannot prove that capture is non-evaluating.
check/runner-selector:
	@tmp="$$(mktemp -d)"; diagnostic="$$tmp/diagnostic"; trap 'rm -rf "$$tmp"' EXIT; \
	make_after_test_context_selection() { \
		$(MAKE) --no-print-directory MAGNET_DOCKER_ENDPOINT='unix:///tmp/magnet-selector-check.sock' "$$@"; \
	}; \
	if make_after_test_context_selection runner/lock/check \
		'RUNNER=$$(shell touch '"$$tmp"'/expanded)' TARGET=probe > /dev/null 2> "$$diagnostic"; then \
		printf '%s\n' 'malicious RUNNER unexpectedly passed validation' >&2; exit 2; \
	fi; \
	if [[ -e "$$tmp/expanded" ]]; then \
		printf '%s\n' 'GNU Make evaluated RUNNER before validation' >&2; exit 2; \
	fi; \
	if ! grep -Fq 'RUNNER must match ^[a-z0-9][a-z0-9_]*$$' "$$diagnostic"; then \
		printf '%s\n' 'malicious RUNNER did not reach selector validation' >&2; exit 2; \
	fi; \
	rm -f "$$tmp/expanded"; \
	$(MAKE) --no-print-directory help \
		'RUNNER=$$(shell touch '"$$tmp"'/expanded)' TARGET=probe \
		>/dev/null 2> "$$tmp/help.stderr"; \
	if [[ -e "$$tmp/expanded" ]]; then \
		printf '%s\n' 'GNU Make evaluated RUNNER while rendering help' >&2; exit 2; \
	fi; \
	if [[ -s "$$tmp/help.stderr" ]]; then \
		cat "$$tmp/help.stderr" >&2; \
		printf '%s\n' 'make help wrote unexpected stderr' >&2; exit 2; \
	fi; \
	rm -f "$$tmp/expanded"; \
	$(MAKE) --no-print-directory help \
		'IMPLEMENTATION=$$(shell touch '"$$tmp"'/expanded)' >/dev/null; \
	if [[ -e "$$tmp/expanded" ]]; then \
		printf '%s\n' 'GNU Make evaluated IMPLEMENTATION while rendering help' >&2; exit 2; \
	fi; \
	for input in WHEELHOUSE NETWORK_INTERFACE PRODUCT; do \
		literal="$$input="'$$'"(shell touch $$tmp/expanded)"; \
		expected="Cannot use $$input"; \
		goal=test-image/base/build; \
		if [[ "$$input" == WHEELHOUSE ]]; then goal=test-image/base/build; expected='Cannot build the test base'; fi; \
		if make_after_test_context_selection "$$goal" "$$literal" > /dev/null 2> "$$diagnostic"; then \
			printf '%s\n' 'An invalid operation input unexpectedly reached provider image preparation.' >&2; exit 2; \
		fi; \
		if [[ -e "$$tmp/expanded" ]] || ! grep -Fq "$$expected" "$$diagnostic"; then \
			printf '%s\n' 'A build input was evaluated or missed its owning validation.' >&2; exit 2; \
		fi; \
		if make_after_test_context_selection runner/lock/check RUNNER=not_a_runner TARGET=probe "$$literal" > /dev/null 2> "$$diagnostic"; then \
			printf '%s\n' 'A restricted operation input unexpectedly reached dependency resolution.' >&2; exit 2; \
		fi; \
		if [[ -e "$$tmp/expanded" ]] || ! grep -Fq "Cannot use $$input" "$$diagnostic"; then \
			printf '%s\n' 'A restricted operation input missed validation on an unrelated public goal.' >&2; exit 2; \
		fi; \
		$(MAKE) --no-print-directory help "$$literal" >/dev/null 2> "$$tmp/help.stderr"; \
		if [[ -e "$$tmp/expanded" || -s "$$tmp/help.stderr" ]]; then \
			printf '%s\n' 'An operation input changed help rendering or evaluated Make syntax.' >&2; exit 2; \
		fi; \
	done; \
	if make_after_test_context_selection packages/wheelhouse RUNNER=not_a_declared_runner > /dev/null 2> "$$diagnostic"; then \
		printf '%s\n' 'Wheelhouse population unexpectedly accepted an undeclared RUNNER.' >&2; exit 2; \
	fi; \
	grep -Fq 'Cannot select package runners' "$$diagnostic"; \
	if make_after_test_context_selection packages/wheelhouse \
		RUNNER=all 'TARGET=$$(shell touch '"$$tmp"'/expanded)' > /dev/null 2> "$$diagnostic"; then \
		printf '%s\n' 'Wheelhouse population unexpectedly accepted an undeclared TARGET.' >&2; exit 2; \
	fi; \
	if [[ -e "$$tmp/expanded" ]] || ! grep -Fq 'Cannot populate WHEELHOUSE' "$$diagnostic"; then \
		printf '%s\n' 'Wheelhouse TARGET was evaluated or missed inventory admission.' >&2; exit 2; \
	fi; \
	bash repository_checks/check-wheelhouse-selection.sh

.PHONY: check/script-execution
check/script-execution:
	@python3 -B -P repository_checks/check_script_execution.py
	@python3 -B -P repository_checks/test_script_execution.py

check/g01-release-inputs:
	@repository_checks/check-g01-release-inputs.sh

test: check/test-selection check/script-execution provider-tools/verify-checked-in-source-hashes check/product-runner-inputs check/operator-git check/runner-selector check/docker-context check/g01-release-inputs $(INSTALLED_TEST_TARGETS)

.PHONY: provider/test/g01/api
provider/test/g01/api:
	@$(NON_ROOT_GUARD); bash scripts/g01-public-api.sh
