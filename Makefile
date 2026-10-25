# Public operator and verification index. Deployment and runner operations
# delegate to repository-owned scripts; Make directly owns the explicit
# build/check recipes and captures command-line inputs without reinterpreting
# them.
SHELL := bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := help

ifneq ($(origin RUNNER_WHEELHOUSE),undefined)
$(error Cannot use RUNNER_WHEELHOUSE: the G01-only wheel input was removed; image builds use locked dependencies and the shared download cache)
endif
ifneq ($(origin RUNNER_BUILD_NETWORK),undefined)
$(error Cannot use RUNNER_BUILD_NETWORK: the G01-only offline build mode was removed; use IMAGE_BUILD_INTERFACE to choose build routing)
endif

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
override NMR_API_V1_REVISION := 27c8b94075961ffb057f1ad28e5d52e9f991acd6
override INSTALLED_TEST_TARGETS := check/container-posture test/unit test/contract test/integration
export TEST_BASE_IMAGE IMAGE_PLATFORM

# Command-line inputs are untrusted Make syntax. Capture their literal values
# once; operation owners validate them before using them as paths or selectors.
override RUNNER_INPUT := $(value RUNNER)
override TARGET_INPUT := $(value TARGET)
override PRODUCT_INPUT := $(value PRODUCT)
override PRODUCT_INPUT_ORIGIN := $(origin PRODUCT)
override READER_PRODUCT_INPUT := $(value READER_PRODUCT)
override READER_PRODUCT_INPUT_ORIGIN := $(origin READER_PRODUCT)
ifneq ($(READER_PRODUCT_INPUT_ORIGIN),undefined)
ifneq ($(filter-out help provider/deployment/journal/inspect,$(MAKECMDGOALS)),)
$(error Cannot use READER_PRODUCT: select provider/deployment/journal/inspect or help; it selects only an offline read-only reader image)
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
override IMAGE_BUILD_INTERFACE_INPUT := $(value IMAGE_BUILD_INTERFACE)
override IMAGE_BUILD_INTERFACE_INPUT_ORIGIN := $(origin IMAGE_BUILD_INTERFACE)
override IMAGE_BUILD_OPERATION_INPUT := $(value OPERATION)
override IMAGE_BUILD_OPERATION_INPUT_ORIGIN := $(origin OPERATION)
ifneq ($(IMAGE_BUILD_OPERATION_INPUT_ORIGIN),undefined)
ifneq ($(filter-out help image-build/reconcile,$(MAKECMDGOALS)),)
$(error Cannot use OPERATION: select image-build/reconcile or help)
endif
endif
ifneq ($(IMAGE_BUILD_INTERFACE_INPUT_ORIGIN),undefined)
ifneq ($(filter-out help provider/image/build runner/image/build,$(MAKECMDGOALS)),)
$(error Cannot use IMAGE_BUILD_INTERFACE: select provider/image/build, runner/image/build, or help)
endif
endif
override DEPLOYMENT_INPUT_ORIGIN := $(origin DEPLOYMENT)
override IMPLEMENTATION_INPUT_ORIGIN := $(origin IMPLEMENTATION)
override REPLACE_INPUT := $(value REPLACE)
override REPLACE_INPUT_ORIGIN := $(origin REPLACE)
override GPU_DEVICE_INPUT := $(value GPU_DEVICE)
override GPU_DEVICE_INPUT_ORIGIN := $(origin GPU_DEVICE)
override LOCALHOST_CA_CERTIFICATE_INPUT := $(value LOCALHOST_CA_CERTIFICATE)
override LOCALHOST_CA_CERTIFICATE_INPUT_ORIGIN := $(origin LOCALHOST_CA_CERTIFICATE)
override ARCHIVE_KEY_INPUT := $(value PROVIDER_ATTEMPT_KEY)
override ARCHIVE_ATTEMPT_INPUT := $(value EXECUTION_ATTEMPT_REF)
override ARCHIVE_DIGEST_INPUT := $(value RECORD_DIGEST)
override ARCHIVE_REASON_INPUT := $(value REASON)
unexport PROVIDER_ATTEMPT_KEY EXECUTION_ATTEMPT_REF RECORD_DIGEST REASON
export ARCHIVE_KEY_INPUT ARCHIVE_ATTEMPT_INPUT ARCHIVE_DIGEST_INPUT ARCHIVE_REASON_INPUT
override PROVIDER_LOCALHOST := 0
override INTERPRETER_CONFIG_DIR_INPUT := $(value CONFIG_DIR)
override INTERPRETER_CONFIG_DIR_INPUT_ORIGIN := $(origin CONFIG_DIR)
override INTERPRETER_REPEATS_INPUT := $(value REPEATS)
override INTERPRETER_REPEATS_INPUT_ORIGIN := $(origin REPEATS)
override INTERPRETER_MOLECULE_INPUT := $(value MOLECULE)
override INTERPRETER_MOLECULE_INPUT_ORIGIN := $(origin MOLECULE)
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
override INTERPRETER_REQUEST_TIMEOUT_INPUT := $(value REQUEST_TIMEOUT_SECONDS)
override INTERPRETER_REQUEST_TIMEOUT_INPUT_ORIGIN := $(origin REQUEST_TIMEOUT_SECONDS)
override INTERPRETER_TOTAL_TIMEOUT_INPUT := $(value INTERPRETATION_TIMEOUT_SECONDS)
override INTERPRETER_TOTAL_TIMEOUT_INPUT_ORIGIN := $(origin INTERPRETATION_TIMEOUT_SECONDS)
unexport REQUEST_TIMEOUT_SECONDS INTERPRETATION_TIMEOUT_SECONDS
export INTERPRETER_REQUEST_TIMEOUT_INPUT INTERPRETER_REQUEST_TIMEOUT_INPUT_ORIGIN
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
# GNU Make auto-exports command-line variables and expands recursive values in
# the process. Never let raw operator inputs cross into a recipe environment.
unexport DEPLOYMENT IMPLEMENTATION PROFILE PROVIDER_REF CREDENTIAL_REF REPLACE RUNNER TARGET PRODUCT READER_PRODUCT RUNNER_WHEELHOUSE RUNNER_BUILD_NETWORK IMAGE_BUILD_INTERFACE OPERATION GPU_DEVICE LOCALHOST_CA_CERTIFICATE CONFIG_DIR REPEATS MOLECULE CASE ENDPOINT CONTINUE_ON_TRANSPORT_FAILURE MODE SHOW_MODEL_OUTPUT LIST NMR_API_V1_DIR NMR_API_V1_CANDIDATE_REVISION MAGNET_DIR E01_CHECKPOINT E01_CONFIG E02_CHECKPOINT E02_CONFIG G01_CHECKPOINT G01_CONFIG
export DEPLOYMENT_INPUT DEPLOYMENT_INPUT_ORIGIN
export IMPLEMENTATION_INPUT IMPLEMENTATION_INPUT_ORIGIN
export REPLACE_INPUT REPLACE_INPUT_ORIGIN
export RUNNER_INPUT TARGET_INPUT RUNNER_INPUT_ORIGIN TARGET_INPUT_ORIGIN
export PRODUCT_INPUT PRODUCT_INPUT_ORIGIN
export READER_PRODUCT_INPUT READER_PRODUCT_INPUT_ORIGIN
export IMAGE_BUILD_INTERFACE_INPUT IMAGE_BUILD_INTERFACE_INPUT_ORIGIN
export IMAGE_BUILD_OPERATION_INPUT IMAGE_BUILD_OPERATION_INPUT_ORIGIN
export GPU_DEVICE_INPUT GPU_DEVICE_INPUT_ORIGIN
export LOCALHOST_CA_CERTIFICATE_INPUT LOCALHOST_CA_CERTIFICATE_INPUT_ORIGIN PROVIDER_LOCALHOST
export INTERPRETER_CONFIG_DIR_INPUT INTERPRETER_CONFIG_DIR_INPUT_ORIGIN INTERPRETER_REPEATS_INPUT INTERPRETER_REPEATS_INPUT_ORIGIN
export INTERPRETER_MOLECULE_INPUT INTERPRETER_MOLECULE_INPUT_ORIGIN INTERPRETER_CASE_INPUT INTERPRETER_CASE_INPUT_ORIGIN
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

.PHONY: provider/deployment/journal/archive-closed provider/deployment/journal/inspect help test-image/base/build check/test-image provider/lock/write provider/lock/check provider/credential/install provider/image/build provider/deployment/init provider/deployment/list provider/deployment/config provider/deployment/config/localhost provider/deployment/up provider/deployment/up/localhost provider/deployment/status provider/logs provider/test/runtime provider/test/resilience provider/deployment/down runner/list runner/lock/write runner/lock/check runner/lock/upgrade runner/image/build runner/logs runner/test/runtime interpreter/model-behavior upstream-contracts/write upstream-contracts/check upstream-contracts/diff provider-contract-migration/accept e01-closure/write e01-closure/check e01-release/write e01-release/check e02-closure/write e02-closure/check e02-release/write e02-release/check g01-closure/write g01-closure/check check/product-runner-inputs check/image-build-inputs check/provider-credential-install check/operator-git check/runner-selector check/interpreter-model-behavior $(INSTALLED_TEST_TARGETS) test
.PHONY: g01-release/write g01-release/check check/g01-release-inputs

help:
	@printf '%s\n' \
		'Magnet provider' \
		'' \
		'Verify this checkout:' \
		'  make test                     Run the complete default test and check lane.' \
		'                                Uses no network, credentials, OpenAI, GPU, sibling checkout, or lock resolution.' \
		'                                Test and check lanes do not write the checkout.' \
		'                                Production-image runtime proofs and external-service checks remain opt-in.' \
		'  make test-image/base/build    Build the exact local test dependency base after checkout or lock/base changes.' \
		'                                This explicit preparation is networked; make test itself is not.' \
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
		'  Selectors prompt on a terminal when safe; automation and localhost CA selection pass inputs explicitly.' \
		'' \
		'Provider signing credentials (local host operation):' \
		'  make provider/credential/install DEPLOYMENT=<name>' \
		'                                Discover and validate API-issued starter credentials from ~/repos/nmr-api-v1.' \
		'                                Requires the current input-matched provider image; build it first.' \
		'                                Reads the exact signing identity from the deployment provider.toml.' \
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
		'  For unattended CUDA runner/provider proofs, pass GPU_DEVICE=GPU-<uuid>.' \
		'  Named deployments instead read each implementation gpu_device from deployment.toml.' \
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
		'  make provider/deployment/init DEPLOYMENT=<name> [PRODUCT=default|g01_local|proart]' \
		'                                Create one idempotent config/secret scaffold; does not install credentials.' \
		'                                PRODUCT selects new config/targets; omitted means default. Existing product mismatches are rejected.' \
		'                                Adds missing reviewed examples without replacement.' \
		'                                Rerunning may tighten modes throughout existing implementation private-input directories.' \
		'  make provider/deployment/list List initialized deployments.' \
		'  First deployment: initialize, build provider, install credentials, edit config/endpoints and target map, build runners, then run up.' \
		'  Select each implementation target in config/deployments/<name>/deployment.toml.' \
		'  make provider/image/build' \
		'                                Build the provider from its exact committed image inputs.' \
		'                                PRODUCT=default (also used when omitted), g01_local or proart selects its package.' \
		'                                g01_local selects G01 forward prediction; API setup and deployment activation are separate.' \
		'                                proart combines E01/E02/G01 under one identity.' \
		'                                PRODUCT also selects provider/test/runtime and deployment/init.' \
		'                                Config, up, status, runner logs, credential install and journal archive read saved product_id.' \
		'                                Its input ID permits reuse across unrelated commits; Git revision remains provenance.' \
		'  make runner/image/build RUNNER=<runner> TARGET=<target>' \
		'                                Build from that runner common manifest plus only the selected target lock.' \
		'                                Provider-only or other-target changes do not invalidate this runner image.' \
		'  If IMAGE_BUILD_INTERFACE is omitted, either image build prompts once: choose system or a host interface.' \
		'  Unattended builds require IMAGE_BUILD_INTERFACE=system or IMAGE_BUILD_INTERFACE=<interface>.' \
		'  A named interface routes cooperative build HTTP/DNS through that device; it is not an egress firewall.' \
		'  Named-interface builds require private state/image-build.toml with schema_id="magnet.image-build.v1"' \
		'  and apparmor_profile naming an existing host-loaded AppArmor profile for rootless BuildKit.' \
		'  make image-build/reconcile OPERATION=/absolute/checkout/state/image-builds/operation.<nonce>' \
		'                                Retire a failed reservation after rechecking its exact existing unit and engine.' \
		'                                Retains capture/logs; does not rebuild or verify the failed image.' \
		'                                Refuses active, missing or foreign units and unresolved container journal states.' \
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
		'                                Continual reconciliation retires API-indexed orphaned Attempts without gating normal lane work.' \
		'                                After readiness, prunes superseded frozen inputs and any owned obsolete provider-state volume.' \
		'                                Retained runner volumes are not removed.' \
		'  make provider/deployment/config/localhost DEPLOYMENT=<name> LOCALHOST_CA_CERTIFICATE=/absolute/ca.crt' \
		'                                Render the same deployment with the nmr.localhost host-gateway mapping and CA mount.' \
		'                                Requires the edge to publish HTTPS on Docker host-gateway; it never joins the edge network.' \
		'  make provider/deployment/up/localhost DEPLOYMENT=<name> LOCALHOST_CA_CERTIFICATE=/absolute/ca.crt' \
		'                                Replace the deployment with that same-host mapping and CA mount.' \
		'                                Set [server_a].origin in config/deployments/<name>/provider.toml to the intended URL.' \
		'                                This modifier neither rewrites nor probes that endpoint.' \
		'  make provider/deployment/journal/inspect DEPLOYMENT=<name>' \
		'                                Use a current provider image selected by deployment.toml; inspect the stopped deployment offline and read-only.' \
		'                                READER_PRODUCT=<product> explicitly selects a reader package, including when targets are damaged.' \
		'                                It does not change deployment identity or authorize archival; no default-image fallback.' \
		'  make provider/deployment/journal/archive-closed DEPLOYMENT=<name> PROVIDER_ATTEMPT_KEY=<key> EXECUTION_ATTEMPT_REF=<ref> RECORD_DIGEST=<digest> REASON=<reason>' \
		'  make provider/deployment/status DEPLOYMENT=<name>' \
		'                                Show provider identity, each implementation runner, checkout, retained volumes, then lifecycle.' \
		'                                Read-only; an exited provider is reported as exited, not hidden by stale health.' \
		'  make provider/logs DEPLOYMENT=<name>' \
		'                                Show the last 200 provider-process log lines, then follow live output.' \
		'  make runner/logs DEPLOYMENT=<name> IMPLEMENTATION=<ref>' \
		'                                Show the last 200 model-runner log lines, then follow live output.' \
		'                                Each command follows only that container; press Ctrl-C to stop.' \
		'  make provider/test/runtime [PRODUCT=default|g01_local|proart]' \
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
		'  make provider/test/g01-terminal-replay' \
		'                                Lose a completion receipt via 502, inspect retained bytes, replace the provider,' \
		'                                then prove exact signed replay, persisted receipts and the next Job without recomputation.' \
		'                                Private CPU process-loss proof; no PRODUCT input or live deployment.' \
		'  make provider/test/g01-start-replay' \
		'                                Commit a start but lose its receipt via 502; hold the sole exact replay,' \
		'                                verify no prediction before receipt, then complete both Jobs on one CPU boot.' \
		'                                Private proof; no process-loss or start-journal durability claim, no PRODUCT input.' \
		'  make provider/test/resilience' \
		'                                Hold the fake interpreter unavailable, observe unready:analysis, then prove recovery' \
		'                                and completion inside the same Attempt. Opt-in; excluded from make test.' \
		'  make provider/deployment/down DEPLOYMENT=<name>' \
		'                                Stop the provider, then remove every admitted project-owned container and its network.' \
		'                                Safe to repeat; preserves project volumes.' \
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
		'  make provider/test/g01/api API_ORIGIN=<https-origin> PROJECT_REF=<project> PROVIDER_REF=<provider> CLIENT_CREDENTIAL=<file> OUTPUT=<fresh-dir> API_CLIENT_IMAGE=<sha256:id> G01_RUNNER_IMAGE=<sha256:id>' \
		'                                Creates six fresh G01-only API Jobs; verifies scientific results and meaningful public refusals.' \
		'                                Existing local API/signing and G01/RDKit images required; no pull, mutation retry or default-test inclusion.' \
		'  make interpreter/model-behavior CONFIG_DIR=/absolute/host/path [IMPLEMENTATION=e01|e02|g01] [REPEATS=1]' \
		'                                ENDPOINT=<configuration-id> tests only that endpoint; omitted tests all.' \
		'                                ENDPOINT selects the TOML id, not the model name; LIST only inventories cases.' \
		'                                CONTINUE_ON_TRANSPORT_FAILURE=1 attempts every evaluation despite transport failures; default stops that endpoint.' \
		'       [CASE=<scenario-id>] [MODE=all|normal|forced_repair] [SHOW_MODEL_OUTPUT=0|1]' \
		'       [REQUEST_TIMEOUT_SECONDS=25] [INTERPRETATION_TIMEOUT_SECONDS=240]' \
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
		'  make check/provider-credential-install Verify host credential installation semantics.' \
		'  make check/operator-git       Verify actionable networkless Git preflight diagnostics.' \
		'  make check/runner-selector    Verify literal command-line selector capture by GNU Make.' \
		'  make check/g01-release-inputs Verify literal G01 artifact paths and no-write release checking.' \
		'  make check/interpreter-model-behavior' \
		'                                Verify E01/E02 live-lane selection without credentials, network, or billable calls.' \
		'  make check/container-posture  Run repository and container-posture checks.' \
		'  make check/g01-provider-peer  Check private G01 peer protocol/state assertions offline; no model execution.' \
		'  make test/unit                Run installed-package unit tests.' \
		'  make test/contract            Run installed-package contract tests.' \
		'  make test/integration         Run fake-backed lifecycle tests.' \
		'  make test/generation-oom      Prove E01/E02 replay after a real 64 MiB container OOM (opt-in).'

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
	inspection_status=0; \
	inspection="$$(docker image inspect --format '{{.Id}}' "$(TEST_BASE_IMAGE)" 2>&1)" || inspection_status=$$?; \
	if (( inspection_status == 130 || inspection_status == 143 )); then exit "$$inspection_status"; fi; \
	if (( inspection_status != 0 )); then \
		inspection="$${inspection#$$'\n'}"; \
		[[ -n "$$inspection" ]] || inspection='Docker returned no diagnostic.'; \
		printf '%s\n' \
			'Cannot prepare the checkout test image: Docker could not inspect its exact local dependency base.' \
			"  required image: $(TEST_BASE_IMAGE)" \
			'  Docker diagnostic:' "$$inspection" \
			'If Docker is available and the image is absent, run: make test-image/base/build' >&2; \
		exit 2; \
	fi; \
	$(TEST_COMPOSE_CMD) config --quiet; \
	$(TEST_COMPOSE_CMD) build python-unit-test-runner

provider/lock/write provider/lock/check:
	@scripts/dependency-lock.sh "$(@F)"

# The script owns literal-selector validation and the no-partial-write boundary.
# Keeping it behind Make preserves one reviewed operator entrypoint.
runner/lock/write runner/lock/check runner/lock/upgrade:
	@scripts/runner-lock.sh "$(@F)"

provider/image/build: override PROVIDER_DEPLOYMENT_ACTION := provider-build
runner/image/build: override PROVIDER_DEPLOYMENT_ACTION := runner-build
.PHONY: image-build/reconcile
image-build/reconcile:
	@[[ "$${IMAGE_BUILD_OPERATION_INPUT_ORIGIN:-}" == 'command line' && -n "$${IMAGE_BUILD_OPERATION_INPUT:-}" ]] || { \
		printf '%s\n' 'Cannot reconcile an image-build reservation: set OPERATION to its absolute directory on the make command line.' >&2; exit 2; \
	}; \
	python3 -I -B scripts/selected-image-build.py reconcile "$${IMAGE_BUILD_OPERATION_INPUT}"
runner/test/runtime: override PROVIDER_DEPLOYMENT_ACTION := runner-check
provider/deployment/config/localhost: override PROVIDER_DEPLOYMENT_ACTION := config
provider/deployment/up/localhost: override PROVIDER_DEPLOYMENT_ACTION := up
provider/deployment/config/localhost provider/deployment/up/localhost: override PROVIDER_LOCALHOST := 1
provider/logs: override PROVIDER_DEPLOYMENT_ACTION := provider-logs
runner/logs: override PROVIDER_DEPLOYMENT_ACTION := runner-logs
provider/test/runtime: override PROVIDER_DEPLOYMENT_ACTION := provider-check
provider/test/g01-recovery: override PROVIDER_DEPLOYMENT_ACTION := provider-g01-recovery-check
provider/test/g01-terminal-replay: override PROVIDER_DEPLOYMENT_ACTION := provider-g01-terminal-replay-check
provider/test/g01-start-replay: override PROVIDER_DEPLOYMENT_ACTION := provider-g01-start-replay-check
provider/test/resilience: override PROVIDER_DEPLOYMENT_ACTION := provider-interpreter-outage-check
provider/deployment/journal/archive-closed:
	@scripts/provider-deployment.sh journal-archive-closed

provider/deployment/journal/inspect:
	@scripts/provider-deployment.sh journal-inspect

provider/deployment/init provider/deployment/list provider/deployment/config provider/deployment/up provider/deployment/status provider/deployment/down:
	@scripts/provider-deployment.sh "$(@F)"

provider/image/build runner/image/build provider/deployment/config/localhost provider/deployment/up/localhost provider/logs runner/logs:
	@scripts/provider-deployment.sh "$(PROVIDER_DEPLOYMENT_ACTION)"

# Runtime proofs share the reviewed probe image prerequisite, then each action
# selects its campaign. The runner proof freezes one prebuilt runner identity;
# provider proofs exercise HTTPS to a run-local peer and UDS to every runner
# selected by that product's reviewed deployment targets.
.PHONY: provider/test/g01-recovery provider/test/g01-terminal-replay provider/test/g01-start-replay
runner/test/runtime provider/test/runtime provider/test/resilience provider/test/g01-recovery provider/test/g01-terminal-replay provider/test/g01-start-replay: check/test-image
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
	$(MAKE) --no-print-directory check/test-image; \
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
	@$(MAKE) --no-print-directory test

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

check/container-posture: override TEST_SUITE := repository
.PHONY: check/g01-provider-peer
check/g01-provider-peer: check/test-image
	@$(TEST_COMPOSE_RUN_CMD) python-unit-test-runner /test-suites/unit --pattern test_g01_provider_process_fixture.py

test/unit test/contract test/integration: override TEST_SUITE = $(@F)
$(INSTALLED_TEST_TARGETS): check/test-image
	@$(TEST_COMPOSE_RUN_CMD) \
		python-unit-test-runner "/test-suites/$(TEST_SUITE)"

.PHONY: test/generation-oom
test/generation-oom:
	@$(NON_ROOT_GUARD); \
	unset DOCKER_HOST DOCKER_TLS_VERIFY DOCKER_CERT_PATH; \
	export DOCKER_CONTEXT=default; \
	$(MAKE) --no-print-directory check/test-image; \
	bash scripts/test-generation-oom.sh

check/image-build-inputs:
	@repository_checks/check-image-build-inputs.sh

check/provider-credential-install:
	@repository_checks/check-provider-credential-install.sh

check/operator-git:
	@repository_checks/check-operator-git.sh

# Exercise GNU Make itself: command-line variables are recursive Make syntax,
# so a shell-only selector test cannot prove that capture is non-evaluating.
check/runner-selector:
	@tmp="$$(mktemp -d)"; diagnostic="$$tmp/diagnostic"; trap 'rm -rf "$$tmp"' EXIT; \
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
	rm -f "$$tmp/expanded"; \
	$(MAKE) --no-print-directory help \
		'RUNNER=$$(shell touch '"$$tmp"'/expanded)' TARGET=probe \
		>/dev/null 2> "$$tmp/help.stderr"; \
	if [[ -e "$$tmp/expanded" ]]; then \
		printf '%s\n' 'GNU Make evaluated RUNNER while rendering help' >&2; exit 2; \
	fi; \
	if [[ -s "$$tmp/help.stderr" ]]; then \
		printf '%s\n' 'make help wrote unexpected stderr' >&2; exit 2; \
	fi; \
	rm -f "$$tmp/expanded"; \
	$(MAKE) --no-print-directory help \
		'IMPLEMENTATION=$$(shell touch '"$$tmp"'/expanded)' >/dev/null; \
	if [[ -e "$$tmp/expanded" ]]; then \
		printf '%s\n' 'GNU Make evaluated IMPLEMENTATION while rendering help' >&2; exit 2; \
	fi; \
	for input in RUNNER_WHEELHOUSE RUNNER_BUILD_NETWORK IMAGE_BUILD_INTERFACE OPERATION PRODUCT READER_PRODUCT; do \
		literal="$$input="'$$'"(shell touch $$tmp/expanded)"; \
		expected="Cannot use $$input"; \
		if [[ "$$input" == IMAGE_BUILD_INTERFACE ]]; then expected='Cannot begin the image build'; fi; \
		if [[ "$$input" == PRODUCT ]]; then expected='Cannot select a provider product'; fi; \
		if $(MAKE) --no-print-directory provider/image/build "$$literal" > /dev/null 2> "$$diagnostic"; then \
			printf '%s\n' 'An invalid operation input unexpectedly reached provider image preparation.' >&2; exit 2; \
		fi; \
		if [[ -e "$$tmp/expanded" ]] || ! grep -Fq "$$expected" "$$diagnostic"; then \
			printf '%s\n' 'A build input was evaluated or missed its owning validation.' >&2; exit 2; \
		fi; \
		if $(MAKE) --no-print-directory runner/lock/check RUNNER=not_a_runner TARGET=probe "$$literal" > /dev/null 2> "$$diagnostic"; then \
			printf '%s\n' 'A restricted operation input unexpectedly reached dependency resolution.' >&2; exit 2; \
		fi; \
		if [[ -e "$$tmp/expanded" ]] || ! grep -Fq "Cannot use $$input" "$$diagnostic"; then \
			printf '%s\n' 'A restricted operation input missed validation on an unrelated public goal.' >&2; exit 2; \
		fi; \
		if [[ "$$input" == RUNNER_WHEELHOUSE || "$$input" == RUNNER_BUILD_NETWORK ]]; then \
			for retired_goal in help runner/image/build; do \
				if $(MAKE) --no-print-directory "$$retired_goal" "$$literal" >/dev/null 2> "$$diagnostic"; then \
					printf '%s\n' 'A retired build input was silently accepted.' >&2; exit 2; \
				fi; \
				if [[ -e "$$tmp/expanded" ]] || ! grep -Fq "Cannot use $$input" "$$diagnostic"; then \
					printf '%s\n' 'A retired build input was evaluated or missed early rejection.' >&2; exit 2; \
				fi; \
				if env "$$input=" $(MAKE) --no-print-directory "$$retired_goal" >/dev/null 2> "$$diagnostic"; then \
					printf '%s\n' 'An empty retired ambient build input was silently accepted.' >&2; exit 2; \
				fi; \
				grep -Fq "Cannot use $$input" "$$diagnostic"; \
			done; \
			continue; \
		fi; \
		$(MAKE) --no-print-directory help "$$literal" >/dev/null 2> "$$tmp/help.stderr"; \
		if [[ -e "$$tmp/expanded" || -s "$$tmp/help.stderr" ]]; then \
			printf '%s\n' 'An operation input changed help rendering or evaluated Make syntax.' >&2; exit 2; \
		fi; \
		if [[ "$$input" == READER_PRODUCT ]]; then \
			mkdir -m 0700 "$$tmp/runtime"; \
			if XDG_RUNTIME_DIR="$$tmp/runtime" $(MAKE) --no-print-directory provider/deployment/journal/inspect DEPLOYMENT=selector-probe "$$literal" >/dev/null 2> "$$diagnostic"; then \
				printf '%s\n' 'An invalid reader product unexpectedly reached journal inspection.' >&2; exit 2; \
			fi; \
			if [[ -e "$$tmp/expanded" ]] || ! grep -Fq 'Cannot select a provider product' "$$diagnostic"; then \
				printf '%s\n' 'Journal inspection evaluated Make syntax or missed reader-product admission.' >&2; exit 2; \
			fi; \
		fi; \
		if [[ "$$input" == OPERATION ]]; then \
			if $(MAKE) --no-print-directory image-build/reconcile "$$literal" >/dev/null 2> "$$diagnostic"; then \
				printf '%s\n' 'An invalid operation path unexpectedly reconciled a build.' >&2; exit 2; \
			fi; \
			if [[ -e "$$tmp/expanded" ]] || ! grep -Fq 'Cannot complete the selected image-build operation' "$$diagnostic"; then \
				printf '%s\n' 'Reconciliation evaluated Make syntax or missed operation-path admission.' >&2; exit 2; \
			fi; \
		fi; \
	done; \
	for proof in provider/test/g01-recovery provider/test/g01-terminal-replay provider/test/g01-start-replay; do \
		if $(MAKE) --no-print-directory "$$proof" PRODUCT=g01_local > /dev/null 2> "$$diagnostic"; then \
			printf '%s\n' 'A fixed G01 proof unexpectedly accepted PRODUCT.' >&2; exit 2; \
		fi; \
		if ! grep -Fq 'Cannot use PRODUCT' "$$diagnostic"; then \
			printf '%s\n' 'A fixed G01 proof missed product-input admission.' >&2; exit 2; \
		fi; \
	done

check/interpreter-model-behavior:
	@repository_checks/check-interpreter-model-behavior.sh

check/g01-release-inputs:
	@repository_checks/check-g01-release-inputs.sh

interpreter/model-behavior:
	@$(NON_ROOT_GUARD); \
	. scripts/operator-input.sh; \
	implementation=e01; \
	request_timeout=25; total_timeout=240; \
	if [[ "$${INTERPRETER_REQUEST_TIMEOUT_INPUT_ORIGIN:-undefined}" == 'command line' ]]; then \
		request_timeout="$${INTERPRETER_REQUEST_TIMEOUT_INPUT:-}"; \
	elif [[ "$${INTERPRETER_REQUEST_TIMEOUT_INPUT_ORIGIN:-undefined}" != undefined ]]; then \
		printf '%s\n' 'REQUEST_TIMEOUT_SECONDS must be set on the make command line.' >&2; exit 2; \
	fi; \
	if [[ "$${INTERPRETER_TOTAL_TIMEOUT_INPUT_ORIGIN:-undefined}" == 'command line' ]]; then \
		total_timeout="$${INTERPRETER_TOTAL_TIMEOUT_INPUT:-}"; \
	elif [[ "$${INTERPRETER_TOTAL_TIMEOUT_INPUT_ORIGIN:-undefined}" != undefined ]]; then \
		printf '%s\n' 'INTERPRETATION_TIMEOUT_SECONDS must be set on the make command line.' >&2; exit 2; \
	fi; \
	if ! [[ "$$request_timeout" =~ ^[1-9][0-9]{0,2}$$ ]] || (( request_timeout > 300 )); then \
		printf '%s\n' 'REQUEST_TIMEOUT_SECONDS must be an integer from 1 through 300.' >&2; exit 2; \
	fi; \
	if ! [[ "$$total_timeout" =~ ^[1-9][0-9]{0,3}$$ ]] || (( total_timeout > 3600 || total_timeout < 2 * request_timeout + 10 )); then \
		printf '%s\n' 'INTERPRETATION_TIMEOUT_SECONDS must be 1..3600 and cover two requests plus 10 seconds.' >&2; exit 2; \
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
	if [[ "$${INTERPRETER_MOLECULE_INPUT_ORIGIN:-undefined}" != undefined ]]; then \
		printf '%s\n' 'MOLECULE has been retired; select an E01 scenario with CASE=<molecule>__<case>.' >&2; exit 2; \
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
	$(MAKE) --no-print-directory check/test-image; \
	image="$$( $(TEST_COMPOSE_CMD) config --images )"; \
	if [[ -z "$$image" ]]; then printf '%s\n' 'Cannot run interpreter model behavior: Docker Compose did not identify the reviewed test image.' >&2; exit 2; fi; \
	model_behavior_args=(--implementation "$$implementation" --mode "$$mode" --repeats "$$repeats"); \
	model_behavior_args+=(--request-timeout-seconds "$$request_timeout" --interpretation-timeout-seconds "$$total_timeout"); \
	if [[ -n "$$case_id" ]]; then model_behavior_args+=(--case "$$case_id"); fi; \
	if [[ -n "$$endpoint" ]]; then model_behavior_args+=(--endpoint "$$endpoint"); fi; \
	if [[ "$$continue_on_transport_failure" == 1 ]]; then model_behavior_args+=(--continue-on-transport-failure); fi; \
	if [[ "$$show_model_output" == 1 ]]; then \
		model_behavior_args+=(--show-model-output); \
	else \
		model_behavior_args+=(--hide-model-output); \
	fi; \
	if [[ "$$list" == 1 ]]; then \
		docker run --rm --init --network none --read-only \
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
	docker run --rm --init --network host --read-only \
		--user "$$(id -u):$$(id -g)" --cap-drop ALL \
		--security-opt no-new-privileges:true --pids-limit 64 \
		--cpus 1 --memory 256m --memory-swap 256m \
		--tmpfs /tmp:size=32m,mode=1777,noexec,nosuid,nodev \
		--mount "type=bind,src=$$config_dir,dst=/run/interpreter-config,readonly" \
		--entrypoint python "$$image" -P \
		/test-suites/model_behavior/run_interpreter.py \
		--config-dir /run/interpreter-config \
		"$${model_behavior_args[@]}"

test: check/product-runner-inputs check/image-build-inputs check/provider-credential-install check/operator-git check/runner-selector check/g01-release-inputs check/interpreter-model-behavior $(INSTALLED_TEST_TARGETS)

.PHONY: provider/test/g01/api
provider/test/g01/api:
	@$(NON_ROOT_GUARD); bash scripts/g01-public-api.sh

# The shared client records current API and interpreter revisions separately
# from the historical upstream-contract projection.
.PHONY: provider-client/check provider-client/write
provider-client/check provider-client/write:
	@test "$$NMR_API_V1_DIR_INPUT_ORIGIN" = command\ line || { echo 'NMR_API_V1_DIR must be set on the make command line' >&2; exit 2; }
	@PYTHONDONTWRITEBYTECODE=1 python3 "$$NMR_API_V1_DIR_INPUT/clients/provider_python/project.py" "$(@F)" \
		--api-repository "$$NMR_API_V1_DIR_INPUT" \
		--package "$(CURDIR)/magnet_provider" \
		--manifest "$(CURDIR)/contracts/upstream/provider_client.json"
