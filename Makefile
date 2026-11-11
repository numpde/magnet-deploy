# Public operator and verification index. Deployment and runner operations
# delegate to repository-owned scripts; Make directly owns the explicit
# build/check recipes and captures command-line inputs without reinterpreting
# them.
SHELL := bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := help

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
override ACQUISITION_ARCHIVE_INPUT := $(value ACQUISITION_ARCHIVE)
override ACQUISITION_ARCHIVE_INPUT_ORIGIN := $(origin ACQUISITION_ARCHIVE)
unexport ACQUISITION_ARCHIVE
export ACQUISITION_ARCHIVE_INPUT ACQUISITION_ARCHIVE_INPUT_ORIGIN
override ACQUISITION_ISSUER_INPUT := $(value ACQUISITION_ISSUER)
override ACQUISITION_ISSUER_INPUT_ORIGIN := $(origin ACQUISITION_ISSUER)
unexport ACQUISITION_ISSUER
export ACQUISITION_ISSUER_INPUT ACQUISITION_ISSUER_INPUT_ORIGIN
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
ifneq ($(filter-out help packages/wheelhouse provider/image/build provider/deployment/update runner/image/build test-image/base/build,$(MAKECMDGOALS)),)
$(error Cannot use WHEELHOUSE: select packages/wheelhouse, provider/image/build, provider/deployment/update, runner/image/build, test-image/base/build or help)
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
ifneq ($(filter-out help provider/image/build provider/test/runtime provider/deployment/init,$(MAKECMDGOALS)),)
$(error Cannot use PRODUCT: select provider/image/build, provider/test/runtime, provider/deployment/init or help; existing deployments use their saved product_id)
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
override INTERPRETER_CONFIG_DIR_INPUT := $(value CONFIG_DIR)
override INTERPRETER_CONFIG_DIR_INPUT_ORIGIN := $(origin CONFIG_DIR)
override INTERPRETER_REPEATS_INPUT := $(value REPEATS)
override INTERPRETER_REPEATS_INPUT_ORIGIN := $(origin REPEATS)
override INTERPRETER_CASE_INPUT := $(value CASE)
override INTERPRETER_CASE_INPUT_ORIGIN := $(origin CASE)
override INTERPRETER_ENDPOINT_INPUT := $(value ENDPOINT)
override INTERPRETER_ENDPOINT_INPUT_ORIGIN := $(origin ENDPOINT)
override INTERPRETER_CONTINUE_INPUT := $(value CONTINUE_ON_TRANSPORT_FAILURE)
override INTERPRETER_CONTINUE_INPUT_ORIGIN := $(origin CONTINUE_ON_TRANSPORT_FAILURE)
override INTERPRETER_MODE_INPUT := $(value MODE)
override INTERPRETER_MODE_INPUT_ORIGIN := $(origin MODE)
override INTERPRETER_SHOW_MODEL_OUTPUT_INPUT := $(value SHOW_MODEL_OUTPUT)
override INTERPRETER_SHOW_MODEL_OUTPUT_INPUT_ORIGIN := $(origin SHOW_MODEL_OUTPUT)
override INTERPRETER_LIST_INPUT := $(value LIST)
override INTERPRETER_LIST_INPUT_ORIGIN := $(origin LIST)
override INTERPRETER_REQUEST_TIMEOUT_INPUT_ORIGIN := $(origin REQUEST_TIMEOUT_SECONDS)
override INTERPRETER_TOTAL_TIMEOUT_INPUT := $(value INTERPRETATION_TIMEOUT_SECONDS)
override INTERPRETER_TOTAL_TIMEOUT_INPUT_ORIGIN := $(origin INTERPRETATION_TIMEOUT_SECONDS)
unexport REQUEST_TIMEOUT_SECONDS INTERPRETATION_TIMEOUT_SECONDS
export INTERPRETER_REQUEST_TIMEOUT_INPUT_ORIGIN
export INTERPRETER_TOTAL_TIMEOUT_INPUT INTERPRETER_TOTAL_TIMEOUT_INPUT_ORIGIN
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
	provider/image/build runner/image/build provider/logs runner/logs \
	runner/test/runtime runner/test/memory provider/test/runtime provider/test/resilience \
	provider/test/g01-recovery provider/test/g01-start-replay provider/test/g01/api \
	provider/deployment/config provider/deployment/up provider/deployment/update provider/deployment/status provider/deployment/down \
	packages/images/retire upstream-contracts/check upstream-contracts/write upstream-contracts/diff \
	provider-contract-migration/accept check/container-posture check/wheelhouse check/runner-lock check/provider-lock check/g01-provider-peer \
	test/unit test/contract test/integration test/generation-oom interpreter/model-behavior test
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
unexport DEPLOYMENT IMPLEMENTATION PROVIDER_REF RUNNER TARGET PRODUCT NETWORK_INTERFACE GPU_DEVICE CONFIG_DIR REPEATS CASE ENDPOINT CONTINUE_ON_TRANSPORT_FAILURE MODE SHOW_MODEL_OUTPUT LIST NMR_API_V1_DIR NMR_API_V1_CANDIDATE_REVISION MAGNET_DIR E01_CHECKPOINT E01_CONFIG E02_CHECKPOINT E02_CONFIG G01_CHECKPOINT G01_CONFIG
export DEPLOYMENT_INPUT DEPLOYMENT_INPUT_ORIGIN
export IMPLEMENTATION_INPUT IMPLEMENTATION_INPUT_ORIGIN
export RUNNER_INPUT TARGET_INPUT RUNNER_INPUT_ORIGIN TARGET_INPUT_ORIGIN
export PRODUCT_INPUT PRODUCT_INPUT_ORIGIN
export NETWORK_INTERFACE_INPUT NETWORK_INTERFACE_INPUT_ORIGIN
export GPU_DEVICE_INPUT GPU_DEVICE_INPUT_ORIGIN
export INTERPRETER_CONFIG_DIR_INPUT INTERPRETER_CONFIG_DIR_INPUT_ORIGIN INTERPRETER_REPEATS_INPUT INTERPRETER_REPEATS_INPUT_ORIGIN
export INTERPRETER_CASE_INPUT INTERPRETER_CASE_INPUT_ORIGIN
export INTERPRETER_MODE_INPUT INTERPRETER_MODE_INPUT_ORIGIN INTERPRETER_SHOW_MODEL_OUTPUT_INPUT INTERPRETER_SHOW_MODEL_OUTPUT_INPUT_ORIGIN
export INTERPRETER_LIST_INPUT INTERPRETER_LIST_INPUT_ORIGIN
export INTERPRETER_ENDPOINT_INPUT INTERPRETER_ENDPOINT_INPUT_ORIGIN
export INTERPRETER_CONTINUE_INPUT INTERPRETER_CONTINUE_INPUT_ORIGIN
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

.PHONY: help test-image/base/build check/test-image provider/lock/write provider/lock/check provider/image/build provider/deployment/init provider/deployment/list provider/deployment/config provider/deployment/up provider/deployment/update provider/deployment/status provider/logs provider/test/runtime provider/test/resilience provider/deployment/down runner/list runner/lock/write runner/lock/check runner/lock/upgrade runner/image/build runner/logs runner/test/runtime runner/test/memory interpreter/model-behavior upstream-contracts/write upstream-contracts/check upstream-contracts/diff provider-contract-migration/accept e01-closure/write e01-closure/check e01-release/write e01-release/check e02-closure/write e02-closure/check e02-release/write e02-release/check g01-closure/write g01-closure/check check/product-runner-inputs check/image-build-inputs check/operator-git check/runner-selector check/interpreter-model-behavior $(INSTALLED_TEST_TARGETS) test
.PHONY: g01-release/write g01-release/check check/g01-release-inputs packages/images/retire

help:
	@printf '%s\n' \
		'Provider operations' \
		'' \
		'Verify this checkout:' \
		'  make test                     Run the complete default test and check lane.' \
		'                                Uses no network, credentials, OpenAI, GPU, sibling checkout, or lock resolution.' \
		'                                Test and check lanes do not write the checkout.' \
		'                                Production-image runtime proofs and external-service checks remain opt-in.' \
		'  make test-image/base/build WHEELHOUSE=/absolute/wheelhouse' \
		'    Optional PROVIDER_CORE_ARTIFACTS=/absolute/bundle selects a locally qualified SDK wheel; its captured pin and hash must match.' \
		'                                Prepare the exact offline dependency base after lock/base changes.' \
		'                                Dependencies install offline; prepare the base image and wheelhouse beforehand.' \
		'  make check/test-image         Rebuild the current checkout test/probe image from that prepared base.' \
		'                                Networkless; fails with the base-build command when its exact base is absent.' \
		'' \
		'Operating boundary:' \
		'  Proof lanes refuse root; production operations prefer one designated non-root account per Docker daemon.' \
		'  A root-operated server is supported only from an all-ancestor root-protected checkout.' \
		'  Deployable provider and runner builds capture a clean committed checkout; captured inputs define the artifact.' \
		'  Test-image preparation intentionally rebuilds current checkout bytes and is not deployment provenance.' \
		'  provider/deployment/up and both runtime proof lanes require a clean committed checkout throughout selection.' \
		'  Dependency resolution and image preparation may use the network; default checks do not.' \
		'  Selectors prompt on a terminal when safe; automation passes inputs explicitly.' \
		'  Pass DOCKER_CONTEXT=<name>; an interactive Docker command without it offers local Unix-socket contexts.' \
		'  Unattended Docker commands fail when context is omitted; the selected socket stays fixed through cleanup.' \
		'  Help and commands without Docker access do not ask for a context.' \
		'  Example: make provider/deployment/status DEPLOYMENT=<name> DOCKER_CONTEXT=<local-context-name>' \
		'' \
		'Runner dependency locks (networked):' \
		'  make runner/list              List current filesystem declarations; no Docker or network.' \
		'                                Choose one exact printed pair; there is no default or hardware detection.' \
		'  make runner/lock/check RUNNER=e_01_jvae_nmrexp TARGET=cpu-x86_64' \
		'                                Copy-pasteable CPU declaration example.' \
		'  make runner/lock/check RUNNER=e_01_jvae_nmrexp TARGET=cuda13-x86_64' \
		'                                Copy-pasteable CUDA declaration example.' \
		'  For unattended CUDA runner/provider proofs, pass GPU_DEVICE=GPU-<uuid>.' \
		'  Named deployments instead read each implementation gpu_device from deployment.toml.' \
		'  Lock artifact: models/<RUNNER>/runner/targets/<TARGET>/requirements.lock' \
		'  make runner/lock/check RUNNER=<runner> TARGET=<target>' \
		'                                Resolve with existing version preferences; byte-check without checkout writes.' \
		'  make runner/lock/write RUNNER=<runner> TARGET=<target>' \
		'                                Resolve with existing version preferences; atomically replace the target lock.' \
		'  make runner/lock/upgrade RUNNER=<runner> TARGET=<target>' \
		'                                Resolve without existing version preferences; atomically replace the target lock.' \
		'  make runner/lock/candidate RUNNER=<runner> TARGET=<target>' \
		'                                Print an unverified pylock candidate using current versions as constraints; no lock is published.' \
		'                                Resolution uses the network and may download artifacts already in the wheelhouse.' \
		'                                Compare artifact hashes and sources before adopting it.' \
		'' \
		'Provider deployment (offline provider builds; local runtime):' \
		'  A deployment name owns one config, credential set, Compose project, lock, and retained state.' \
		'  Images remain shared across deployments.' \
		'  make provider/deployment/init DEPLOYMENT=<name> [PRODUCT=<declared-product>]' \
		'                                Create one idempotent config/secret scaffold; does not install credentials.' \
		'                                PRODUCT selects new config/targets; omitted means default. Existing product mismatches are rejected.' \
		'                                Adds missing reviewed examples without replacement.' \
		'                                Rerunning may tighten modes throughout existing implementation private-input directories.' \
		'  make provider/deployment/list List initialized deployments.' \
		'  First deployment: initialize, select shared delivery, edit scientific policy and targets, build images, then run up.' \
		'  Select each implementation target in config/deployments/<name>/deployment.toml.' \
		'  make packages/wheelhouse WHEELHOUSE=<directory> NETWORK_INTERFACE=<interface> RUNNER=<runner|all> TARGET=<target|all>' \
		'                                Choose a runner or all, then a target or all; omitted choices prompt interactively.' \
		'                                Includes common provider/test dependencies and each selected declared pair independently.' \
		'                                The additive pool is shared across targets; relative paths use the current directory.' \
		'  make packages/acquisition-bootstrap/check' \
		'                                Verify the offline shared acquisition owner against its release record.' \
		'  make packages/acquisition-bootstrap/refresh ACQUISITION_ARCHIVE=<path> ACQUISITION_ISSUER=<record>' \
		'                                Refresh the owner from the pinned SDK release archive.' \
		'  make provider/image/build WHEELHOUSE=<directory>' \
		'                                Build the provider from its exact committed image inputs.' \
		'                                PRODUCT selects a declared product; omitted means default.' \
		'                                g01_local selects G01 forward prediction; API setup and deployment activation are separate.' \
		'                                proart combines E01/E02/G01 under one identity.' \
		'                                PRODUCT also selects provider/test/runtime and deployment/init.' \
		'                                Config, up, status and runner logs read saved product_id.' \
		'                                Its input ID permits reuse across unrelated commits; Git revision remains provenance.' \
		'  make runner/image/build RUNNER=<runner> TARGET=<target> WHEELHOUSE=<directory>' \
		'                                Build from that runner common manifest plus only the selected target lock.' \
		'                                Provider-only or other-target changes do not invalidate this runner image.' \
		'  Provider, test-base and native dependencies install offline from WHEELHOUSE; prepare base/frontend images separately.' \
		'  If NETWORK_INTERFACE is omitted for acquisition, choose system or a host interface interactively.' \
		'  Unattended acquisition requires NETWORK_INTERFACE=system or NETWORK_INTERFACE=<interface>.' \
		'  A named interface routes cooperative download HTTP/DNS through that device; it is not an egress firewall.' \
		'  make provider/deployment/config DEPLOYMENT=<name>' \
		'                                Read provider policy from config and API settings/credentials from private deployment files.' \
		'                                Render only; running services are unchanged.' \
		'  make provider/deployment/update DEPLOYMENT=<name> [WHEELHOUSE=<directory>] DOCKER_CONTEXT=<local-context>' \
		'                                Build the saved product from this host’s wheelhouse, then apply its validated plan.' \
		'                                Build and activation use the same selected local Docker context; no image ID copy is needed.' \
		'                                The existing up path drains and verifies the provider; plain up remains non-building.' \
		'  make provider/deployment/up DEPLOYMENT=<name>' \
		'                                Select input-matched local images, resolve them once to exact Docker image IDs,' \
		'                                and validate current startup inputs.' \
		'                                Then reconcile the selected runners, start the provider, and verify every running image ID.' \
		'                                This command never requests a forced provider exit. An unconfirmed stop blocks runner reconciliation.' \
		'                                Runner startup and provider readiness each have bounded waits.' \
		'                                Initial health requires a ready runner and one protocol-valid NMR API feed response.' \
		'                                Later feed failures withdraw health; interpreter reachability is checked only when used.' \
		'                                Both production containers use unless-stopped recovery for process, daemon, or host failure.' \
		'                                The shared outbox owns terminal publication after durable local acknowledgment.' \
		'                                After readiness, prunes superseded frozen inputs.' \
		'                                Retained runner volumes are not removed.' \
		'  make provider/deployment/status DEPLOYMENT=<name>' \
		'                                Show provider identity, each implementation runner, checkout, retained volumes, then lifecycle.' \
		'                                Read-only; an exited provider is reported as exited, not hidden by stale health.' \
		'  make provider/logs DEPLOYMENT=<name>' \
		'                                Show the last 200 provider-process log lines, then follow live output.' \
		'  make runner/logs DEPLOYMENT=<name> IMPLEMENTATION=<ref>' \
		'                                Show the last 200 model-runner log lines, then follow live output.' \
		'                                Each command follows only that container; press Ctrl-C to stop.' \
		'  make provider/test/runtime [PRODUCT=<declared-product>]' \
		'                                ProArt proves a complete hello and one Job through each loaded CPU runner.' \
		'                                default starts its reviewed lanes and completes one E01 Job in an isolated project.' \
		'                                Targets come from the selected products/<product>/deployment.toml.example.' \
		'                                Uses a private fake peer and fixture credentials; does not touch the live project.' \
		'                                g01_local checks provider HTTPS delivery of a CPU prediction and loaded-model rejection.' \
		'                                Private scripted interpreter, local-product image and CPU runner.' \
		'  make provider/test/g01-recovery' \
		'                                Prove checkpoint output failure, runner retirement (70 or owner-loss 72),' \
		'                                same-image container replacement, then a new Job prediction.' \
		'                                Private CPU proof; no PRODUCT input or live deployment.' \
		'  make provider/test/g01-start-replay' \
		'                                Commit a start but lose its receipt via 502; hold the sole exact replay,' \
		'                                verify no prediction before receipt, then complete both Jobs on one CPU boot.' \
		'                                Private proof; no process-loss or start-journal durability claim, no PRODUCT input.' \
		'  make provider/test/resilience' \
		'                                Hold the fake interpreter unavailable, observe unready:analysis, then prove recovery' \
		'                                and completion inside the same Attempt. Opt-in; excluded from make test.' \
		'  make provider/deployment/down DEPLOYMENT=<name>' \
		'                                Stop the provider, then remove every admitted project-owned container and its network.' \
		'                                An unconfirmed provider stop blocks removal; Docker may continue stopping it after this command times out.' \
		'                                Safe to repeat; preserves project volumes.' \
		'                                Also leaves images, configuration, credentials, and model artifacts.' \
		'  make packages/images/retire  Retire obsolete owned images; preserve selected and container-referenced images.' \
		'                                Also runs after successful deployment; cleanup failure leaves deployment success intact.' \
		'' \
		'Runner component proof (prebuilt image, networkless runtime):' \
		'  make runner/test/runtime RUNNER=<runner> TARGET=<target>' \
		'                                Exercise the selected runner and provider-side probe.' \
		'  make runner/test/memory RUNNER=<runner> TARGET=<target>' \
		'                                Run the proof and report whole-container cgroup peak memory.' \
		'                                Failed or uncertain proofs may retain resources; later runs do not remove them.' \
		'' \
		'Interpreter model behavior (opt-in, networked, credentialed):' \
		'  make provider/test/g01/api API_ORIGIN=<https-origin> PROJECT_REF=<project> PROVIDER_REF=<provider> CLIENT_CREDENTIAL=<file> OUTPUT=<fresh-dir> API_CLIENT_IMAGE=<sha256:id> G01_RUNNER_IMAGE=<sha256:id>' \
		'                                Creates six fresh G01-only API Jobs; verifies scientific results and meaningful public refusals.' \
		'                                Existing local API/signing and G01/RDKit images required; no pull, mutation retry or default-test inclusion.' \
		'  make interpreter/model-behavior CONFIG_DIR=/absolute/host/path [IMPLEMENTATION=e01|e02|g01] [REPEATS=1]' \
		'                                ENDPOINT=<configuration-id> tests only that endpoint; omitted tests all.' \
		'                                ENDPOINT selects the TOML filename stem, not the model name; LIST only inventories cases.' \
		'                                CONTINUE_ON_TRANSPORT_FAILURE=1 attempts every evaluation despite transport failures; default stops that endpoint.' \
		'       [CASE=<scenario-id>] [MODE=all|normal|forced_repair] [SHOW_MODEL_OUTPUT=0|1]' \
		'       [INTERPRETATION_TIMEOUT_SECONDS=240]' \
		'                                CONFIG_DIR is a host directory mounted read-only at /run/interpreter-config in the test container.' \
		'                                Model turns and endpoint diagnostics are shown by default; use SHOW_MODEL_OUTPUT=0 for quiet output.' \
		'                                Evaluate every configured model independently against the selected implementation variants.' \
		'                                This lane is potentially billable and is excluded from make test and CI.' \
		'  make interpreter/model-behavior IMPLEMENTATION=e01 LIST=1' \
		'                                List selected evaluations offline, without CONFIG_DIR or credentials.' \
		'  E01 example: CONFIG_DIR="$(CURDIR)/secrets/deployments/localhost/implementations/e01/openai-chat-completions.d" REPEATS=1' \
		'  E02 example: IMPLEMENTATION=e02 CONFIG_DIR="$(CURDIR)/secrets/deployments/localhost/implementations/e02/openai-chat-completions.d" REPEATS=1' \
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
		'  make provider-contract-migration/accept NMR_API_V1_DIR=/abs/path' \
		'                                Check the accepted projection, then run the complete local proof lane.' \
		'  make e01-closure/check MAGNET_DIR="$$HOME/repos/magnet"' \
		'                                Check copied E01 inference source and its committed source manifest.' \
		'  make e01-closure/write [MAGNET_DIR=/abs/path]' \
		'                                Replace copied E01 source and its source identity (default: ~/repos/magnet).' \
		'  make e01-release/check        Verify the committed E01 checkpoint, config, and inference resources.' \
		'  make e01-release/write E01_CHECKPOINT=/abs/checkpoint.pt E01_CONFIG=/abs/config.yaml' \
		'                                Replace the E01 release at stable runtime paths and regenerate its manifest.' \
		'  make e02-closure/check MAGNET_DIR="$$HOME/repos/magnet"' \
		'                                Check copied E02 inference source and its committed source manifest.' \
		'  make e02-closure/write [MAGNET_DIR=/abs/path]' \
		'                                Replace copied E02 inference source from its pinned Git revision.' \
		'  make e02-release/check        Verify the committed E02 checkpoint, config, and inference resources.' \
		'  make e02-release/write E02_CHECKPOINT=/abs/checkpoint.pt E02_CONFIG=/abs/config.yaml' \
		'                                Replace the E02 release at stable runtime paths and regenerate its manifest.' \
		'  make g01-closure/check [MAGNET_DIR=/abs/path]' \
		'                                Check copied G01 inference source and vocabularies against the pinned commit.' \
		'  make g01-closure/write [MAGNET_DIR=/abs/path]' \
		'                                Replace copied G01 source and its manifest; this does not start a runner.' \
		'  make g01-release/check        Check the G01 checkpoint, config, and resources against their release manifest.' \
		'  make g01-release/write G01_CHECKPOINT=/abs/checkpoint.pt G01_CONFIG=/abs/config.yaml' \
		'                                Copy the explicitly paired G01 artifacts and regenerate the release manifest.' \
		'' \
		'Focused checks (included by make test):' \
		'  make check/product-runner-inputs Verify copied runner source and artifact identities.' \
		'  make check/image-build-inputs Verify component IDs and exact Git-backed context capture.' \
		'  make check/script-execution  Check Git script modes, Make launchers and runner image entrypoints.' \
		'  make check/operator-git       Verify actionable networkless Git preflight diagnostics.' \
		'  make check/runner-selector    Verify literal command-line selector capture by GNU Make.' \
		'  make check/runner-lock        Check runner declarations and lock publication fixtures.' \
		'  make check/provider-lock      Check provider lock publication fixtures.' \
		'  make check/docker-context    Verify explicit local Docker endpoint selection and propagation.' \
		'  make check/provider-deployment-update Verify same-engine build and activation ordering.' \
		'  make check/g01-release-inputs Verify literal G01 artifact paths and no-write release checking.' \
		'  make check/interpreter-model-behavior' \
		'                                Verify E01/E02 live-lane selection without credentials, network, or billable calls.' \
		'  make check/container-posture  Run repository and container-posture checks.' \
		'  make check/g01-provider-peer  Check private G01 peer protocol/state assertions offline; no model execution.' \
		'  make test/unit                Run installed-package unit tests.' \
		'  make test/contract            Run installed-package contract tests.' \
		'  make test/integration         Run fake-backed lifecycle tests.' \
		'  Optionally add TEST=test_<module>.py to test/unit, test/contract,' \
		'    test/integration or check/container-posture to run exactly one module.' \
		'  Without TEST, each target runs its complete suite; make test always runs all suites.' \
		'  make test/generation-oom      Prove E01/E02 replay after a real 64 MiB container OOM (opt-in).'

runner/list:
	@scripts/list-runner-targets.sh

.PHONY: packages/wheelhouse
packages/wheelhouse:
	@bash scripts/download-wheels.sh

.PHONY: packages/acquisition-bootstrap/check packages/acquisition-bootstrap/refresh
packages/acquisition-bootstrap/check:
	@python3 -B scripts/acquisition-bootstrap.py

packages/acquisition-bootstrap/refresh:
	@[[ "$$ACQUISITION_ARCHIVE_INPUT_ORIGIN" == 'command line' && -n "$$ACQUISITION_ARCHIVE_INPUT" ]] || { printf '%s\n' 'Cannot refresh acquisition bootstrap: set ACQUISITION_ARCHIVE to the pinned archive on the make command line.' >&2; exit 2; }
	@[[ "$$ACQUISITION_ISSUER_INPUT_ORIGIN" == 'command line' && -n "$$ACQUISITION_ISSUER_INPUT" ]] || { printf '%s\n' 'Cannot refresh acquisition bootstrap: set ACQUISITION_ISSUER to the incoming release record on the make command line.' >&2; exit 2; }
	@python3 -B scripts/acquisition-bootstrap.py --archive "$$ACQUISITION_ARCHIVE_INPUT" --issuer "$$ACQUISITION_ISSUER_INPUT"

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

provider/image/build: override PROVIDER_DEPLOYMENT_ACTION := provider-build
runner/image/build: override PROVIDER_DEPLOYMENT_ACTION := runner-build
runner/test/runtime: override PROVIDER_DEPLOYMENT_ACTION := runner-check
runner/test/memory: override PROVIDER_DEPLOYMENT_ACTION := runner-memory-check
provider/logs: override PROVIDER_DEPLOYMENT_ACTION := provider-logs
runner/logs: override PROVIDER_DEPLOYMENT_ACTION := runner-logs
provider/test/runtime: override PROVIDER_DEPLOYMENT_ACTION := provider-check
provider/test/g01-recovery: override PROVIDER_DEPLOYMENT_ACTION := provider-g01-recovery-check
provider/test/g01-start-replay: override PROVIDER_DEPLOYMENT_ACTION := provider-g01-start-replay-check
provider/test/resilience: override PROVIDER_DEPLOYMENT_ACTION := provider-interpreter-outage-check
provider/deployment/init provider/deployment/list provider/deployment/config provider/deployment/up provider/deployment/status provider/deployment/down:
	@scripts/provider-deployment.sh "$(@F)"

provider/deployment/update:
	@scripts/provider-deployment-update.sh

packages/images/retire:
	@scripts/provider-deployment.sh image-retire

provider/image/build runner/image/build provider/logs runner/logs:
	@scripts/provider-deployment.sh "$(PROVIDER_DEPLOYMENT_ACTION)"

# Provider proofs share the reviewed probe image prerequisite and exercise
# HTTPS to a run-local peer and UDS to the product's selected runners.
.PHONY: provider/test/g01-recovery provider/test/g01-start-replay
runner/test/runtime runner/test/memory provider/test/runtime provider/test/resilience provider/test/g01-recovery provider/test/g01-start-replay: check/test-image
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
	tmp="$$(mktemp -d)"; trap 'rm -rf "$$tmp"' EXIT; \
	mkdir -p "$$tmp/source" "$$tmp/rendered"; \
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
		mv contracts/upstream/nmr_api_v1 "$$old"; mv "$$stage" contracts/upstream/nmr_api_v1; \
		if ! rm -rf "$$old"; then \
			printf '%s\n' \
				'The updated NMR API contract projection is installed, but its predecessor could not be removed.' \
				"Inspect any predecessor content remaining at: $$old" >&2; \
			exit 2; \
		fi; \
		;; \
	esac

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

.PHONY: check/provider-deployment-update
check/provider-deployment-update:
	@python3 -B -P repository_checks/check_provider_deployment_update.py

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
.PHONY: check/g01-provider-peer
check/g01-provider-peer: check/test-image
	@$(TEST_COMPOSE_RUN_CMD) python-unit-test-runner /test-suites/unit --pattern test_g01_provider_process_fixture.py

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

check/image-build-inputs:
	@repository_checks/check-image-build-inputs.sh
	@bash repository_checks/check-test-base-scratch.sh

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
		goal=provider/image/build; \
		if [[ "$$input" == WHEELHOUSE ]]; then goal=test-image/base/build; expected='Cannot build the test base'; fi; \
		if [[ "$$input" == PRODUCT ]]; then expected='Cannot select a provider product'; fi; \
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
	for proof in provider/test/g01-recovery provider/test/g01-start-replay; do \
		if $(MAKE) --no-print-directory "$$proof" PRODUCT=g01_local > /dev/null 2> "$$diagnostic"; then \
			printf '%s\n' 'A fixed G01 proof unexpectedly accepted PRODUCT.' >&2; exit 2; \
		fi; \
		if ! grep -Fq 'Cannot use PRODUCT' "$$diagnostic"; then \
			printf '%s\n' 'A fixed G01 proof missed product-input admission.' >&2; exit 2; \
		fi; \
	done; \
	bash repository_checks/check-wheelhouse-selection.sh

.PHONY: check/script-execution
check/script-execution:
	@python3 -B -P repository_checks/check_script_execution.py
	@python3 -B -P repository_checks/test_script_execution.py

check/interpreter-model-behavior: check/script-execution
	@bash repository_checks/check-interpreter-model-behavior.sh

check/g01-release-inputs:
	@repository_checks/check-g01-release-inputs.sh

interpreter/model-behavior:
	@$(NON_ROOT_GUARD); \
	. scripts/operator-input.sh; \
	implementation=e01; \
	total_timeout=240; \
	if [[ "$${INTERPRETER_REQUEST_TIMEOUT_INPUT_ORIGIN:-undefined}" != undefined ]]; then \
		printf '%s\n' 'REQUEST_TIMEOUT_SECONDS is no longer supported. Set INTERPRETATION_TIMEOUT_SECONDS for the shared interpretation deadline.' >&2; exit 2; \
	fi; \
	if [[ "$${INTERPRETER_TOTAL_TIMEOUT_INPUT_ORIGIN:-undefined}" == 'command line' ]]; then \
		total_timeout="$${INTERPRETER_TOTAL_TIMEOUT_INPUT:-}"; \
	elif [[ "$${INTERPRETER_TOTAL_TIMEOUT_INPUT_ORIGIN:-undefined}" != undefined ]]; then \
		printf '%s\n' 'INTERPRETATION_TIMEOUT_SECONDS must be set on the make command line.' >&2; exit 2; \
	fi; \
	if ! [[ "$$total_timeout" =~ ^[1-9][0-9]{0,3}$$ ]] || (( total_timeout > 3600 )); then \
		printf '%s\n' 'INTERPRETATION_TIMEOUT_SECONDS must be an integer from 1 through 3600.' >&2; exit 2; \
	fi; \
	if [[ "$${IMPLEMENTATION_INPUT_ORIGIN:-undefined}" == 'command line' ]]; then \
		implementation="$${IMPLEMENTATION_INPUT:-}"; \
	elif [[ "$${IMPLEMENTATION_INPUT_ORIGIN:-undefined}" != undefined ]]; then \
		printf '%s\n' 'IMPLEMENTATION must be set on the make command line.' >&2; exit 2; \
	fi; \
	repeats=1; \
	if [[ "$${INTERPRETER_REPEATS_INPUT_ORIGIN:-undefined}" == 'command line' ]]; then \
		repeats="$${INTERPRETER_REPEATS_INPUT:-}"; \
	elif [[ "$${INTERPRETER_REPEATS_INPUT_ORIGIN:-undefined}" != undefined ]]; then \
		printf '%s\n' 'REPEATS must be set on the make command line.' >&2; exit 2; \
	fi; \
	case_id=''; \
	if [[ "$${INTERPRETER_CASE_INPUT_ORIGIN:-undefined}" == 'command line' ]]; then \
		case_id="$${INTERPRETER_CASE_INPUT:-}"; \
	elif [[ "$${INTERPRETER_CASE_INPUT_ORIGIN:-undefined}" != undefined ]]; then \
		printf '%s\n' 'CASE must be set on the make command line.' >&2; exit 2; \
	fi; \
	endpoint=''; \
	if [[ "$${INTERPRETER_ENDPOINT_INPUT_ORIGIN:-undefined}" == 'command line' ]]; then \
		endpoint="$${INTERPRETER_ENDPOINT_INPUT:-}"; \
		if ! [[ "$$endpoint" =~ ^[a-z0-9][a-z0-9._-]{0,127}$$ ]]; then \
			printf '%s\n' 'Cannot select interpreter endpoint: ENDPOINT must be a 1..128-character configuration id using lowercase letters, digits, dots, underscores or hyphens, starting with a letter or digit.' >&2; exit 2; \
		fi; \
	elif [[ "$${INTERPRETER_ENDPOINT_INPUT_ORIGIN:-undefined}" != undefined ]]; then \
		printf '%s\n' 'ENDPOINT must be set on the make command line.' >&2; exit 2; \
	fi; \
	mode=all; \
	if [[ "$${INTERPRETER_MODE_INPUT_ORIGIN:-undefined}" == 'command line' ]]; then \
		mode="$${INTERPRETER_MODE_INPUT:-}"; \
	elif [[ "$${INTERPRETER_MODE_INPUT_ORIGIN:-undefined}" != undefined ]]; then \
		printf '%s\n' 'MODE must be set on the make command line.' >&2; exit 2; \
	fi; \
	show_model_output=1; \
	if [[ "$${INTERPRETER_SHOW_MODEL_OUTPUT_INPUT_ORIGIN:-undefined}" == 'command line' ]]; then \
		show_model_output="$${INTERPRETER_SHOW_MODEL_OUTPUT_INPUT:-}"; \
	elif [[ "$${INTERPRETER_SHOW_MODEL_OUTPUT_INPUT_ORIGIN:-undefined}" != undefined ]]; then \
		printf '%s\n' 'SHOW_MODEL_OUTPUT must be set on the make command line.' >&2; exit 2; \
	fi; \
	list=0; \
	if [[ "$${INTERPRETER_LIST_INPUT_ORIGIN:-undefined}" == 'command line' ]]; then \
		list="$${INTERPRETER_LIST_INPUT:-}"; \
	elif [[ "$${INTERPRETER_LIST_INPUT_ORIGIN:-undefined}" != undefined ]]; then \
		printf '%s\n' 'LIST must be set on the make command line.' >&2; exit 2; \
	fi; \
	continue_on_transport_failure=0; \
	if [[ "$${INTERPRETER_CONTINUE_INPUT_ORIGIN:-undefined}" == 'command line' ]]; then \
		continue_on_transport_failure="$${INTERPRETER_CONTINUE_INPUT:-}"; \
	elif [[ "$${INTERPRETER_CONTINUE_INPUT_ORIGIN:-undefined}" != undefined ]]; then \
		printf '%s\n' 'CONTINUE_ON_TRANSPORT_FAILURE must be set on the make command line.' >&2; exit 2; \
	fi; \
	if [[ "$$continue_on_transport_failure" != 0 && "$$continue_on_transport_failure" != 1 ]]; then \
		printf '%s\n' 'CONTINUE_ON_TRANSPORT_FAILURE must be 0 or 1. Set it to 1 to attempt every evaluation despite transport failures; failures still fail qualification.' >&2; exit 2; \
	fi; \
	if [[ "$$implementation" != e01 && "$$implementation" != e02 && "$$implementation" != g01 ]]; then \
		printf '%s\n' 'IMPLEMENTATION must be e01, e02 or g01.' >&2; exit 2; \
	fi; \
	if ! [[ "$$repeats" =~ ^[1-9][0-9]*$$ ]] || (( repeats > 10 )); then \
		printf '%s\n' 'REPEATS must be an integer from 1 through 10.' >&2; exit 2; \
	fi; \
	if [[ "$${INTERPRETER_CASE_INPUT_ORIGIN:-undefined}" == 'command line' && ! "$$case_id" =~ ^[a-z0-9][a-z0-9_-]*$$ ]]; then \
		printf '%s\n' 'CASE must be a scenario ID.' >&2; exit 2; \
	fi; \
	if [[ "$$mode" != all && "$$mode" != normal && "$$mode" != forced_repair ]]; then \
		printf '%s\n' 'MODE must be all, normal, or forced_repair.' >&2; exit 2; \
	fi; \
	if [[ "$$show_model_output" != 0 && "$$show_model_output" != 1 ]]; then \
		printf '%s\n' 'SHOW_MODEL_OUTPUT must be 0 or 1.' >&2; exit 2; \
	fi; \
	if [[ "$$list" != 0 && "$$list" != 1 ]]; then \
		printf '%s\n' 'LIST must be 0 or 1.' >&2; exit 2; \
	fi; \
	$(MAKE) --no-print-directory $(DOCKER_CONTEXT_FORWARD) check/test-image; \
	image="$$( $(TEST_COMPOSE_CMD) config --images )"; \
	if [[ -z "$$image" ]]; then printf '%s\n' 'Cannot run interpreter model behavior: Docker Compose did not identify the reviewed test image.' >&2; exit 2; fi; \
	model_behavior_args=(--implementation "$$implementation" --mode "$$mode" --repeats "$$repeats"); \
	model_behavior_args+=(--interpretation-timeout-seconds "$$total_timeout"); \
	if [[ -n "$$case_id" ]]; then model_behavior_args+=(--case "$$case_id"); fi; \
	if [[ -n "$$endpoint" ]]; then model_behavior_args+=(--endpoint "$$endpoint"); fi; \
	if [[ "$$continue_on_transport_failure" == 1 ]]; then model_behavior_args+=(--continue-on-transport-failure); fi; \
	if [[ "$$show_model_output" == 1 ]]; then \
		model_behavior_args+=(--show-model-output); \
	else \
		model_behavior_args+=(--hide-model-output); \
	fi; \
	if [[ "$$list" == 1 ]]; then \
		$(DOCKER_COMMAND) run --rm --init --network none --read-only \
			--user "$$(id -u):$$(id -g)" --cap-drop ALL \
			--security-opt no-new-privileges:true --pids-limit 64 \
			--cpus 1 --memory 256m --memory-swap 256m \
			--tmpfs /tmp:size=32m,mode=1777,noexec,nosuid,nodev \
			--entrypoint python "$$image" -P \
			/test-suites/model_behavior/run_interpreter.py \
			"$${model_behavior_args[@]}" --list; \
		exit; \
	fi; \
	config_dir=''; \
	resolve_operator_input config_dir CONFIG_DIR \
		"$${INTERPRETER_CONFIG_DIR_INPUT_ORIGIN:-}" "$${INTERPRETER_CONFIG_DIR_INPUT:-}"; \
	if [[ "$$config_dir" != /* || ! -d "$$config_dir" ]]; then \
		printf '%s\n' 'Cannot run interpreter model behavior: CONFIG_DIR is not an existing absolute directory.' 'Pass CONFIG_DIR=/absolute/path/to/interpreter-config and retry.' >&2; exit 2; \
	fi; \
	if [[ "$$config_dir" == *:* || "$$config_dir" == *,* || "$$config_dir" == *$$'\n'* ]]; then \
		printf '%s\n' "Cannot mount interpreter CONFIG_DIR: its path contains ':', ',' or a newline." 'Select an existing absolute directory without those characters and retry.' >&2; exit 2; \
	fi; \
	$(DOCKER_COMMAND) run --rm --init --network host --read-only \
		--user "$$(id -u):$$(id -g)" --cap-drop ALL \
		--security-opt no-new-privileges:true --pids-limit 64 \
		--cpus 1 --memory 256m --memory-swap 256m \
		--tmpfs /tmp:size=32m,mode=1777,noexec,nosuid,nodev \
		--mount "type=bind,src=$$config_dir,dst=/run/interpreter-config,readonly" \
		--entrypoint python "$$image" -P \
		/test-suites/model_behavior/run_interpreter.py \
		--config-dir /run/interpreter-config \
		"$${model_behavior_args[@]}"

test: check/test-selection check/script-execution packages/acquisition-bootstrap/check check/product-runner-inputs check/image-build-inputs check/operator-git check/runner-selector check/docker-context check/provider-deployment-update check/g01-release-inputs check/interpreter-model-behavior $(INSTALLED_TEST_TARGETS)

.PHONY: provider/test/g01/api
provider/test/g01/api:
	@$(NON_ROOT_GUARD); bash scripts/g01-public-api.sh
