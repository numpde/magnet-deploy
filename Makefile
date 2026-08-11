# Public operator and verification index. Deployment and runner operations
# delegate to repository-owned scripts; Make directly owns the explicit
# build/check recipes and captures command-line inputs without reinterpreting
# them.
SHELL := bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := help

override DOCKER_COMPOSE := docker compose
override TEST_COMPOSE_PROJECT := magnet-deploy-test
override TEST_COMPOSE_FILE := compose/test.yml
override TEST_COMPOSE_CMD := $(DOCKER_COMPOSE) -p $(TEST_COMPOSE_PROJECT) -f $(TEST_COMPOSE_FILE)
# Default checks are unattended even when Make itself has a controlling
# terminal; code under test must not turn fixture inputs into operator prompts.
override TEST_COMPOSE_RUN_CMD := $(TEST_COMPOSE_CMD) run --pull never --rm --no-deps --no-TTY
override IMAGE_PLATFORM := linux/amd64
override TEST_BASE_KEY := $(shell sha256sum containers/test/Dockerfile.base requirements.lock | sha256sum | awk '{print $$1}')
override TEST_BASE_IMAGE := magnet-deploy/python-test-base:$(TEST_BASE_KEY)
override NMR_API_V1_REVISION := c385071ab0958ce0ab2803424060e80f9b884658
export TEST_BASE_IMAGE IMAGE_PLATFORM

# Command-line inputs are untrusted Make syntax. Capture their literal values
# once; operation owners validate them before using them as paths or selectors.
override RUNNER_INPUT := $(value RUNNER)
override TARGET_INPUT := $(value TARGET)
override DEPLOYMENT_INPUT := $(value DEPLOYMENT)
override IMPLEMENTATION_INPUT := $(value IMPLEMENTATION)
override RUNNER_INPUT_ORIGIN := $(origin RUNNER)
override TARGET_INPUT_ORIGIN := $(origin TARGET)
override DEPLOYMENT_INPUT_ORIGIN := $(origin DEPLOYMENT)
override IMPLEMENTATION_INPUT_ORIGIN := $(origin IMPLEMENTATION)
override PROFILE_INPUT := $(value PROFILE)
override PROFILE_INPUT_ORIGIN := $(origin PROFILE)
override PROVIDER_REF_INPUT := $(value PROVIDER_REF)
override PROVIDER_REF_INPUT_ORIGIN := $(origin PROVIDER_REF)
override CREDENTIAL_REF_INPUT := $(value CREDENTIAL_REF)
override CREDENTIAL_REF_INPUT_ORIGIN := $(origin CREDENTIAL_REF)
override REPLACE_INPUT := $(value REPLACE)
override REPLACE_INPUT_ORIGIN := $(origin REPLACE)
override GPU_DEVICE_INPUT := $(value GPU_DEVICE)
override GPU_DEVICE_INPUT_ORIGIN := $(origin GPU_DEVICE)
override LOCALHOST_CA_CERTIFICATE_INPUT := $(value LOCALHOST_CA_CERTIFICATE)
override LOCALHOST_CA_CERTIFICATE_INPUT_ORIGIN := $(origin LOCALHOST_CA_CERTIFICATE)
override PROVIDER_LOCALHOST := 0
override INTERPRETER_CONFIG_DIR_INPUT := $(value CONFIG_DIR)
override INTERPRETER_CONFIG_DIR_INPUT_ORIGIN := $(origin CONFIG_DIR)
override INTERPRETER_REPEATS_INPUT := $(value REPEATS)
override NMR_API_V1_DIR_INPUT := $(value NMR_API_V1_DIR)
override NMR_API_V1_DIR_INPUT_ORIGIN := $(origin NMR_API_V1_DIR)
override NMR_API_V1_CANDIDATE_REVISION_INPUT := $(value NMR_API_V1_CANDIDATE_REVISION)
override NMR_API_V1_CANDIDATE_REVISION_INPUT_ORIGIN := $(origin NMR_API_V1_CANDIDATE_REVISION)
override MAGNET_DIR_INPUT := $(value MAGNET_DIR)
# GNU Make auto-exports command-line variables and expands recursive values in
# the process. Never let raw operator inputs cross into a recipe environment.
unexport DEPLOYMENT IMPLEMENTATION PROFILE PROVIDER_REF CREDENTIAL_REF REPLACE RUNNER TARGET GPU_DEVICE LOCALHOST_CA_CERTIFICATE CONFIG_DIR REPEATS NMR_API_V1_DIR NMR_API_V1_CANDIDATE_REVISION MAGNET_DIR
export DEPLOYMENT_INPUT DEPLOYMENT_INPUT_ORIGIN
export IMPLEMENTATION_INPUT IMPLEMENTATION_INPUT_ORIGIN
export PROFILE_INPUT PROFILE_INPUT_ORIGIN PROVIDER_REF_INPUT PROVIDER_REF_INPUT_ORIGIN
export CREDENTIAL_REF_INPUT CREDENTIAL_REF_INPUT_ORIGIN
export REPLACE_INPUT REPLACE_INPUT_ORIGIN
export RUNNER_INPUT TARGET_INPUT RUNNER_INPUT_ORIGIN TARGET_INPUT_ORIGIN
export GPU_DEVICE_INPUT GPU_DEVICE_INPUT_ORIGIN
export LOCALHOST_CA_CERTIFICATE_INPUT LOCALHOST_CA_CERTIFICATE_INPUT_ORIGIN PROVIDER_LOCALHOST
export INTERPRETER_CONFIG_DIR_INPUT INTERPRETER_CONFIG_DIR_INPUT_ORIGIN INTERPRETER_REPEATS_INPUT
export NMR_API_V1_DIR_INPUT NMR_API_V1_DIR_INPUT_ORIGIN
export NMR_API_V1_CANDIDATE_REVISION_INPUT NMR_API_V1_CANDIDATE_REVISION_INPUT_ORIGIN
export MAGNET_DIR_INPUT

# Docker access as root would hide ownership mistakes that the reviewed lane is
# meant to expose. Keep the host/container privilege boundary explicit.
override NON_ROOT_GUARD = if [[ ! "$$(id -u)" =~ ^[1-9][0-9]*$$ || ! "$$(id -g)" =~ ^[1-9][0-9]*$$ ]]; then printf '%s\n' 'Refusing Docker-backed checks as root.' >&2; exit 2; fi

.PHONY: help test-image/base/build check/test-image provider/lock/write provider/lock/check provider/credential/install provider/image/build provider/deployment/init provider/deployment/list provider/deployment/config provider/deployment/config/localhost provider/deployment/up provider/deployment/up/localhost provider/deployment/status provider/logs provider/test/runtime provider/test/resilience provider/deployment/down runner/list runner/lock/write runner/lock/check runner/lock/upgrade runner/image/build runner/logs runner/test/runtime interpreter/model-behavior upstream-contracts/write upstream-contracts/check upstream-contracts/diff provider-contract-migration/check e01-closure/write e01-closure/check check/product-runner-inputs check/image-build-inputs check/provider-credential-install check/operator-git check/runner-selector check/container-posture test/unit test/contract test/integration check test

help:
	@printf '%s\n' \
		'Magnet provider' \
		'' \
		'Verify this checkout:' \
		'  make check                    Rebuild current source and run all supported local checks.' \
		'                                Uses no network, credentials, OpenAI, GPU, sibling checkout, or lock resolution.' \
		'                                Check lanes do not write the checkout.' \
		'  make test                     Exact alias for make check.' \
		'  make test-image/base/build    Build the exact local test dependency base after checkout or lock/base changes.' \
		'                                This explicit preparation is networked; make check itself is not.' \
		'' \
		'Operating boundary:' \
		'  Proof lanes refuse root; production operations prefer one designated non-root account per Docker daemon.' \
		'  A root-operated server is supported only from an all-ancestor root-protected checkout.' \
		'  Image builds capture a clean committed checkout before work; their immutable captured inputs define the artifact.' \
		'  provider/deployment/up and both runtime proof lanes require a clean committed checkout throughout selection.' \
		'  Dependency resolution and image preparation may use the network; default checks do not.' \
		'  Public commands ask for missing required inputs on a terminal; automation passes them explicitly.' \
		'' \
		'Provider signing credentials (local host operation):' \
		'  make provider/credential/install DEPLOYMENT=<name>' \
		'                                Discover and validate API-issued starter credentials from ~/repos/nmr-api-v1.' \
		'                                Requires the current input-matched provider image; build it first.' \
		'                                Use PROFILE, PROVIDER_REF, and when needed CREDENTIAL_REF to select noninteractively.' \
		'                                Use NMR_API_V1_DIR=/absolute/checkout when the sibling is elsewhere.' \
		'                                A different installed credential requires confirmation or REPLACE=1.' \
		'                                Root is accepted only from a root-protected checkout and destination.' \
		'' \
		'Runner dependency locks (networked):' \
		'  make runner/list              List current filesystem declarations; no Docker or network.' \
		'                                Choose one exact printed pair; there is no default or hardware detection.' \
		'  make runner/lock/check RUNNER=e_01_jvae_nmrexp TARGET=cpu-x86_64' \
		'                                Copy-pasteable CPU declaration example.' \
		'  make runner/lock/check RUNNER=e_01_jvae_nmrexp TARGET=cuda13-x86_64' \
		'                                Copy-pasteable CUDA declaration example.' \
		'  Runtime CUDA selection additionally requires GPU_DEVICE=GPU-<uuid>.' \
		'  Lock artifact: models/<RUNNER>/runner/targets/<TARGET>/requirements.lock' \
		'  make runner/lock/check RUNNER=<runner> TARGET=<target>' \
		'                                Resolve with existing version preferences; byte-check without checkout writes.' \
		'  make runner/lock/write RUNNER=<runner> TARGET=<target>' \
		'                                Resolve with existing version preferences; atomically replace the target lock.' \
		'  make runner/lock/upgrade RUNNER=<runner> TARGET=<target>' \
		'                                Resolve without existing version preferences; atomically replace the target lock.' \
		'' \
		'Provider deployment (networked image builds; local runtime):' \
		'  A deployment name owns one config, credential set, Compose project, lock, and retained state.' \
		'  Images remain shared across deployments.' \
		'  make provider/deployment/init DEPLOYMENT=<name>' \
		'                                Create one idempotent config/secret scaffold; does not install credentials.' \
		'  make provider/deployment/list List initialized deployments.' \
		'  First deployment: initialize, build provider, install credentials, edit config/endpoints and target map, build runners, then run up.' \
		'  Select each implementation target in config/deployments/<name>/deployment.toml.' \
		'  make provider/image/build' \
		'                                Build the provider from its exact committed image inputs.' \
		'                                Its input ID permits reuse across unrelated commits; Git revision remains provenance.' \
		'  make runner/image/build RUNNER=<runner> TARGET=<target>' \
		'                                Build from that runner common manifest plus only the selected target lock.' \
		'                                Provider-only or other-target changes do not invalidate this runner image.' \
		'  make provider/deployment/config DEPLOYMENT=<name>' \
		'                                Require local config and secret paths; render the Compose configuration.' \
		'                                This preview does not select exact image IDs, parse documents, or change runtime state.' \
		'  make provider/deployment/up DEPLOYMENT=<name>' \
		'                                Select input-matched local images, resolve them once to exact Docker image IDs,' \
		'                                and validate current startup inputs.' \
		'                                Then reconcile the selected runners, start the provider, and verify every running image ID.' \
		'                                Runner startup and provider readiness each have bounded waits.' \
		'                                Initial health requires a ready runner and one protocol-valid NMR API feed response.' \
		'                                Later feed failures withdraw health; interpreter reachability is checked only when used.' \
		'                                Both production containers use unless-stopped recovery for process, daemon, or host failure.' \
		'                                Restart recovers retained terminal delivery, then fails API-indexed orphaned Attempts before new work.' \
		'  make provider/deployment/config/localhost DEPLOYMENT=<name> LOCALHOST_CA_CERTIFICATE=/absolute/ca.crt' \
		'                                Render the same deployment with the nmr.localhost host-gateway mapping and CA mount.' \
		'                                Requires the edge to publish HTTPS on Docker host-gateway; it never joins the edge network.' \
		'  make provider/deployment/up/localhost DEPLOYMENT=<name> LOCALHOST_CA_CERTIFICATE=/absolute/ca.crt' \
		'                                Replace the deployment with that same-host mapping and CA mount.' \
		'                                Set [server_a].origin in config/deployments/<name>/provider.toml to the intended URL.' \
		'                                This modifier neither rewrites nor probes that endpoint.' \
		'  make provider/deployment/status DEPLOYMENT=<name>' \
		'                                Show provider identity, each implementation runner, checkout, retained volumes, then lifecycle.' \
		'                                Read-only; an exited provider is reported as exited, not hidden by stale health.' \
		'  make provider/logs DEPLOYMENT=<name>' \
		'                                Show the last 200 provider-process log lines, then follow live output.' \
		'  make runner/logs DEPLOYMENT=<name> IMPLEMENTATION=<ref>' \
		'                                Show the last 200 model-runner log lines, then follow live output.' \
		'                                Each command follows only that container; press Ctrl-C to stop.' \
		'  make provider/test/runtime TARGET=<target>' \
		'                                Complete one Job through the production images in an isolated temporary project.' \
		'                                Uses a private fake peer and fixture credentials; does not touch the live project.' \
		'  make provider/test/resilience TARGET=<target>' \
		'                                Hold the fake interpreter unavailable, observe unready:analysis, then prove recovery' \
		'                                and completion inside the same Attempt. Opt-in; excluded from make check.' \
		'  make provider/deployment/down DEPLOYMENT=<name>' \
		'                                Stop and remove the provider and all selected runner containers.' \
		'                                Safe to repeat; preserves project volumes and the private terminal-delivery record.' \
		'                                Also leaves images, configuration, credentials, and model artifacts.' \
		'' \
		'Runner component proof (prebuilt image, networkless runtime):' \
		'  make runner/test/runtime RUNNER=<runner> TARGET=<target>' \
		'                                Exercise the prebuilt image through its production process boundary.' \
		'                                Report provider attach-to-ready time; Docker startup is excluded.' \
		'' \
		'E01 checkpoint-backed serving compatibility (prebuilt image, networkless runtime):' \
		'  make runner/test/runtime RUNNER=e_01_jvae_nmrexp TARGET=cpu-x86_64' \
		'                                Run the narrow composition probe and runner as separate containers.' \
		'  make runner/test/runtime RUNNER=e_01_jvae_nmrexp TARGET=cuda13-x86_64 GPU_DEVICE=GPU-<uuid>' \
		'                                Run the same proof on one explicitly selected NVIDIA GPU.' \
		'                                Proves readiness, processor success, rejection/reuse, and owner-close shutdown.' \
		'                                Both lanes prove mechanical compatibility, not release or scientific approval.' \
		'' \
		'Interpreter model behavior (opt-in, networked, credentialed):' \
		'  make interpreter/model-behavior CONFIG_DIR=/absolute/host/path [REPEATS=1]' \
		'                                CONFIG_DIR is a host directory mounted read-only at /run/interpreter-config in the test container.' \
		'                                Evaluate every configured model independently against the measured 1H fixture.' \
		'                                This lane is potentially billable and is excluded from make check and CI.' \
		'  Example: CONFIG_DIR="$(CURDIR)/secrets/deployments/localhost/implementations/e01/openai-chat-completions.d" REPEATS=1' \
		'' \
		'Provider dependency lock (networked; also reused by the test image):' \
		'  make provider/lock/check      Resolve and byte-check requirements.lock without checkout writes.' \
		'  make provider/lock/write      Resolve and replace requirements.lock.' \
		'' \
		'Pinned sibling projections:' \
		'  make upstream-contracts/check NMR_API_V1_DIR="$$HOME/repos/nmr-api-v1"' \
		'                                Check projection and signature-parser compatibility at the pinned commit.' \
		'                                Missing pins print a copy-pasteable fetch command; checks never fetch automatically.' \
		'  make upstream-contracts/write NMR_API_V1_DIR=/abs/path' \
		'                                Replace contracts/upstream/nmr_api_v1 from the pinned Git commit.' \
		'  make upstream-contracts/diff NMR_API_V1_DIR=/abs/path NMR_API_V1_CANDIDATE_REVISION=<full-sha>' \
		'                                Explain projected candidate changes without writing or deciding compatibility.' \
		'  make provider-contract-migration/check NMR_API_V1_DIR=/abs/path' \
		'                                Check the accepted projection, then run the complete local proof lane.' \
		'  make e01-closure/check MAGNET_DIR="$$HOME/repos/magnet"' \
		'                                Check copied E01 source and its source/artifact identities (default: ~/repos/magnet).' \
		'  make e01-closure/write [MAGNET_DIR=/abs/path]' \
		'                                Replace copied E01 source and its source identity (default: ~/repos/magnet).' \
		'' \
		'Focused checks (included by make check):' \
		'  make check/image-build-inputs Verify component IDs and exact Git-backed context capture.' \
		'  make check/provider-credential-install Verify host credential installation semantics.' \
		'  make check/operator-git       Verify actionable networkless Git preflight diagnostics.' \
		'  make check/container-posture  Run repository and container-posture checks.' \
		'  make test/unit                Run installed-package unit tests.' \
		'  make test/contract            Run installed-package contract tests.' \
		'  make test/integration         Run fake-backed lifecycle tests.'

runner/list:
	@scripts/list-runner-targets.sh

provider/credential/install:
	@scripts/provider-credential-install.sh

# Remote test dependencies are acquired only through this explicit operation;
# its local tag is derived from precisely the Dockerfile and lock inputs.
test-image/base/build:
	@$(NON_ROOT_GUARD); \
	docker build --pull \
		--file containers/test/Dockerfile.base \
		--tag "$(TEST_BASE_IMAGE)" .

# One shared prerequisite rebuilds current checkout content exactly once per
# Make invocation. Focused targets remain safe alone; one aggregate no longer
# starts four repeated or parallel writes to the shared image tag. The local
# base guard prevents Compose from replacing preparation with a pull.
check/test-image:
	@$(NON_ROOT_GUARD); \
	if ! docker image inspect "$(TEST_BASE_IMAGE)" >/dev/null; then \
		printf '%s\n' 'Missing the exact local test dependency base.' 'Run: make test-image/base/build' >&2; \
		exit 2; \
	fi; \
	$(TEST_COMPOSE_CMD) config --quiet; \
	$(TEST_COMPOSE_CMD) build python-unit-test-runner

provider/lock/write:
	@scripts/dependency-lock.sh write

provider/lock/check:
	@scripts/dependency-lock.sh check

# The script owns literal-selector validation and the no-partial-write boundary.
# Keeping it behind Make preserves one reviewed operator entrypoint.
runner/lock/write: override RUNNER_LOCK_ACTION := write
runner/lock/check: override RUNNER_LOCK_ACTION := check
runner/lock/upgrade: override RUNNER_LOCK_ACTION := upgrade
runner/lock/write runner/lock/check runner/lock/upgrade:
	@scripts/runner-lock.sh "$(RUNNER_LOCK_ACTION)"

provider/image/build: override PROVIDER_DEPLOYMENT_ACTION := provider-build
runner/image/build: override PROVIDER_DEPLOYMENT_ACTION := runner-build
runner/test/runtime: override PROVIDER_DEPLOYMENT_ACTION := runner-check
provider/deployment/init: override PROVIDER_DEPLOYMENT_ACTION := init
provider/deployment/list: override PROVIDER_DEPLOYMENT_ACTION := list
provider/deployment/config: override PROVIDER_DEPLOYMENT_ACTION := config
provider/deployment/up: override PROVIDER_DEPLOYMENT_ACTION := up
provider/deployment/config/localhost: override PROVIDER_DEPLOYMENT_ACTION := config
provider/deployment/up/localhost: override PROVIDER_DEPLOYMENT_ACTION := up
provider/deployment/config/localhost provider/deployment/up/localhost: override PROVIDER_LOCALHOST := 1
provider/deployment/status: override PROVIDER_DEPLOYMENT_ACTION := status
provider/logs: override PROVIDER_DEPLOYMENT_ACTION := provider-logs
runner/logs: override PROVIDER_DEPLOYMENT_ACTION := runner-logs
provider/test/runtime: override PROVIDER_DEPLOYMENT_ACTION := provider-check
provider/test/resilience: override PROVIDER_DEPLOYMENT_ACTION := provider-interpreter-outage-check
provider/deployment/down: override PROVIDER_DEPLOYMENT_ACTION := down
provider/image/build runner/image/build provider/deployment/init provider/deployment/list provider/deployment/config provider/deployment/up provider/deployment/config/localhost provider/deployment/up/localhost provider/deployment/status provider/logs provider/deployment/down runner/logs:
	@scripts/provider-deployment.sh "$(PROVIDER_DEPLOYMENT_ACTION)"

# The composition proof consumes the selected runner's own input check, the
# current reviewed probe image, and one exact prebuilt runner image. It neither
# rebuilds nor pulls either image; the operation freezes both local identities.
runner/test/runtime: check/test-image
	@scripts/provider-deployment.sh "$(PROVIDER_DEPLOYMENT_ACTION)"

# This is the aggregate boundary proof: the production provider process talks
# HTTPS to a run-local peer and UDS to the selected production runner image.
provider/test/runtime provider/test/resilience: check/test-image
	@scripts/provider-deployment.sh "$(PROVIDER_DEPLOYMENT_ACTION)"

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
	if [[ -z "$$NMR_API_V1_DIR" || "$$NMR_API_V1_DIR" != /* ]]; then printf '%s\n' 'NMR_API_V1_DIR must be an absolute checkout path.' >&2; exit 2; fi; \
	case "$$action" in \
	diff) \
		candidate_revision=''; \
		resolve_operator_input candidate_revision NMR_API_V1_CANDIDATE_REVISION \
			"$${NMR_API_V1_CANDIDATE_REVISION_INPUT_ORIGIN:-}" "$${NMR_API_V1_CANDIDATE_REVISION_INPUT:-}"; \
		revision="$$candidate_revision"; \
		require_selected_git_revision nmr-api-v1-candidate "$$NMR_API_V1_DIR" "$$revision" || exit $$?; \
		;; \
	check|write) \
		require_pinned_git_revision nmr-api-v1 "$$NMR_API_V1_DIR" "$$revision" origin main || exit $$?; \
		;; \
	*) printf '%s\n' "Unknown upstream-contracts action: $$action" >&2; exit 2 ;; \
	esac; \
	$(MAKE) --no-print-directory check/test-image; \
	tmp="$$(mktemp -d)"; trap 'rm -rf "$$tmp"' EXIT; \
	mkdir -p "$$tmp/source" "$$tmp/rendered"; \
	source_paths=(nmr_api/provider/schemas nmr_api/provider/openapi/openapi.v1.json); \
	if [[ "$$action" != diff ]]; then source_paths+=( \
		nmr_api/datetimes.py \
		nmr_api/request_ids.py \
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
	tar -xf "$$tmp/source.tar" -C "$$tmp/source"; \
	if [[ "$$action" != diff ]]; then \
		$(TEST_COMPOSE_CMD) run --pull never --rm --no-deps --entrypoint python \
			--volume "$$tmp/source:/upstream:ro" \
			python-unit-test-runner -P /test-suites/repository/verify_upstream_http_signing.py \
			--source /upstream; \
	fi; \
	$(TEST_COMPOSE_CMD) run --pull never --rm --no-deps --user "$$(id -u):$$(id -g)" --entrypoint python \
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
		stage="contracts/upstream/.nmr_api_v1.tmp.$$$$"; old="contracts/upstream/.nmr_api_v1.old.$$$$"; \
		trap 'rm -rf "$$tmp" "$$stage"; if [[ -d "$$old" && ! -e contracts/upstream/nmr_api_v1 ]]; then mv "$$old" contracts/upstream/nmr_api_v1; fi' EXIT; \
		cp -a "$$tmp/rendered/nmr_api_v1" "$$stage"; \
		mv contracts/upstream/nmr_api_v1 "$$old"; mv "$$stage" contracts/upstream/nmr_api_v1; rm -rf "$$old"; \
		;; \
	esac

provider-contract-migration/check: upstream-contracts/check
	@$(MAKE) --no-print-directory check

# This external-sibling projection is intentionally outside `make check`: a
# deploy checkout does not imply that the research checkout is present.
e01-closure/check e01-closure/write:
	@MAGNET_DIR="$${MAGNET_DIR_INPUT}" models/e_01_jvae_nmrexp/render_magnet_closure.sh "--$(@F)"

check/container-posture test/unit test/contract test/integration: check/test-image

check/image-build-inputs:
	@repository_checks/check-image-build-inputs.sh

check/provider-credential-install:
	@repository_checks/check-provider-credential-install.sh

check/operator-git:
	@repository_checks/check-operator-git.sh

check/container-posture:
	@$(NON_ROOT_GUARD); \
	$(TEST_COMPOSE_RUN_CMD) \
		python-unit-test-runner /test-suites/repository

# Exercise GNU Make itself: command-line variables are recursive Make syntax,
# so a shell-only selector test cannot prove that capture is non-evaluating.
check/runner-selector:
	@tmp="$$(mktemp -d)"; diagnostic="$$tmp/diagnostic"; trap 'rm -rf "$$tmp"' EXIT; \
	$(MAKE) --no-print-directory help > "$$tmp/help" 2> "$$tmp/help.stderr"; \
	$(MAKE) --no-print-directory > "$$tmp/default" 2> "$$tmp/default.stderr"; \
	cmp "$$tmp/help" "$$tmp/default"; \
	if [[ -s "$$tmp/help.stderr" || -s "$$tmp/default.stderr" ]]; then \
		printf '%s\n' 'make help or the default target wrote unexpected stderr' >&2; exit 2; \
	fi; \
	if $(MAKE) --no-print-directory runner/lock/check \
		'RUNNER=$$(shell touch '"$$tmp"'/expanded)' TARGET=probe > /dev/null 2> "$$diagnostic"; then \
		printf '%s\n' 'malicious RUNNER unexpectedly passed validation' >&2; exit 2; \
	fi; \
	if [[ -e "$$tmp/expanded" ]]; then \
		printf '%s\n' 'GNU Make evaluated RUNNER before validation' >&2; exit 2; \
	fi; \
	if ! grep -Fq 'RUNNER must match ^[a-z0-9][a-z0-9_]*$$' "$$diagnostic"; then \
		printf '%s\n' 'malicious RUNNER did not reach selector validation' >&2; exit 2; \
	fi; \
	for target in help runner/list; do \
		rm -f "$$tmp/expanded"; \
		$(MAKE) --no-print-directory "$$target" \
			'RUNNER=$$(shell touch '"$$tmp"'/expanded)' TARGET=probe >/dev/null; \
		if [[ -e "$$tmp/expanded" ]]; then \
			printf '%s\n' "GNU Make evaluated RUNNER while rendering $$target" >&2; exit 2; \
		fi; \
	done; \
	rm -f "$$tmp/expanded"; \
	$(MAKE) --no-print-directory help \
		'IMPLEMENTATION=$$(shell touch '"$$tmp"'/expanded)' >/dev/null; \
	if [[ -e "$$tmp/expanded" ]]; then \
		printf '%s\n' 'GNU Make evaluated IMPLEMENTATION while rendering help' >&2; exit 2; \
	fi

test/unit:
	@$(NON_ROOT_GUARD); \
	$(TEST_COMPOSE_RUN_CMD) \
		python-unit-test-runner /test-suites/unit

test/contract:
	@$(NON_ROOT_GUARD); \
	$(TEST_COMPOSE_RUN_CMD) \
		python-unit-test-runner /test-suites/contract

test/integration:
	@$(NON_ROOT_GUARD); \
	$(TEST_COMPOSE_RUN_CMD) \
		python-unit-test-runner /test-suites/integration

interpreter/model-behavior:
	@$(NON_ROOT_GUARD); \
	. scripts/operator-input.sh; \
	config_dir=''; \
	resolve_operator_input config_dir CONFIG_DIR \
		"$${INTERPRETER_CONFIG_DIR_INPUT_ORIGIN:-}" "$${INTERPRETER_CONFIG_DIR_INPUT:-}"; \
	repeats="$${INTERPRETER_REPEATS_INPUT:-1}"; \
	if [[ "$$config_dir" != /* || ! -d "$$config_dir" ]]; then \
		printf '%s\n' 'CONFIG_DIR must be an existing absolute directory.' >&2; exit 2; \
	fi; \
	if [[ "$$config_dir" == *:* || "$$config_dir" == *,* || "$$config_dir" == *$$'\n'* ]]; then \
		printf '%s\n' 'CONFIG_DIR contains unsupported path characters.' >&2; exit 2; \
	fi; \
	if ! [[ "$$repeats" =~ ^[1-9][0-9]*$$ ]] || (( repeats > 10 )); then \
		printf '%s\n' 'REPEATS must be an integer from 1 through 10.' >&2; exit 2; \
	fi; \
	$(MAKE) --no-print-directory check/test-image; \
	image="$$( $(TEST_COMPOSE_CMD) config --images )"; \
	if [[ -z "$$image" ]]; then printf '%s\n' 'Reviewed test image is unavailable.' >&2; exit 2; fi; \
	docker run --rm --init --network host --read-only \
		--user "$$(id -u):$$(id -g)" --cap-drop ALL \
		--security-opt no-new-privileges:true --pids-limit 64 \
		--cpus 1 --memory 256m --memory-swap 256m \
		--tmpfs /tmp:size=32m,mode=1777,noexec,nosuid,nodev \
		--mount "type=bind,src=$$config_dir,dst=/run/interpreter-config,readonly" \
		--entrypoint python "$$image" -P \
		/test-suites/model_behavior/run_e01_interpreter.py \
		--config-dir /run/interpreter-config --repeats "$$repeats"

check: check/product-runner-inputs check/image-build-inputs check/provider-credential-install check/operator-git check/runner-selector check/container-posture test/unit test/contract test/integration

test: check
