#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

# Exercise the Git-backed authority as an operator would. The reviewed Python
# image intentionally has no Git; a fake there would merely restate this code.

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

readonly source_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
bash "$source_root/repository_checks/check-runner-proof-cleanup.sh"
work=$(mktemp -d)
cleanup_work() {
    if [[ -d "$work/fake-docker-state" ]]; then
        while IFS= read -r fake_pid; do
            [[ "$fake_pid" =~ ^[1-9][0-9]*$ ]] || continue
            kill "$fake_pid" 2>/dev/null || true
        done < <(find "$work/fake-docker-state" -name pid -type f -exec cat {} \;)
    fi
    chmod -R u+w "$work" 2>/dev/null || true
    rm -rf "$work"
}
trap cleanup_work EXIT
readonly fixture="$work/repo"
readonly git_template="$work/git-template"
readonly test_tools="$work/test-tools"
mkdir -p "$fixture/scripts" "$git_template" "$test_tools" "$work/fake-docker-state"
export FAKE_DOCKER_STATE_DIR="$work/fake-docker-state"
export FAKE_ACL_STATE="$work/fake-acl-state.json"
# This lane models host calls and Engine responses. Real ACL enforcement is
# exercised by host runtime proofs and deployment input staging.
for tool in setfacl getfacl; do
    cp -- "$source_root/repository_checks/fixtures/fake-acl.py" "$test_tools/$tool"
    chmod 0755 "$test_tools/$tool"
done
mkdir -m 0700 "$work/runtime"
export GIT_CONFIG_NOSYSTEM=1
export GIT_CONFIG_GLOBAL=/dev/null
export NETWORK_INTERFACE_INPUT_ORIGIN=undefined NETWORK_INTERFACE_INPUT=''
export PRODUCT_INPUT_ORIGIN=undefined PRODUCT_INPUT=''
for script in \
    image-build-inputs.sh \
    image-operation-lock.sh \
    stage-wheels.py \
    provider-wheel-report.py \
    runner-wheel-report.py \
    check-product-runner-inputs.sh \
    operator-input.sh \
    provider-deployment.sh \
    provider-product-admission.sh \
    container-identity-probe.sh \
    provider-implementation-manifest.py \
    provider-container-id-map.py \
    provider-secret-access.sh \
    local-image-reference.sh \
    resolve-image-identity.sh; do
    cp -- "$source_root/scripts/$script" "$fixture/scripts/$script"
    chmod 0755 "$fixture/scripts/$script"
done
cp -- "$source_root/scripts/toml-to-bash.py" \
    "$fixture/scripts/toml-to-bash.py"
cp -- "$source_root/repository_checks/fixtures/fake-docker.sh" \
    "$test_tools/docker"
chmod 0755 "$test_tools/docker"
cat > "$test_tools/python3" <<'PY'
#!/usr/bin/python3
import json
import os
import sys

arguments = sys.argv[1:]
helper_index = next((i for i, value in enumerate(arguments)
                     if value.endswith("/provider-container-id-map.py")), None)
if helper_index is not None:
    helper_arguments = arguments[helper_index + 1:]
    operation = helper_arguments[0] if helper_arguments else ""
    if operation == "require-initial-namespaces":
        status = int(os.environ.get("FAKE_INITIAL_NAMESPACE_STATUS", "0"))
        if status:
            print("Cannot verify the selected-engine map reader's host namespaces: test refusal.", file=sys.stderr)
        raise SystemExit(status)
    if operation == "process-start-time":
        print("12345")
        raise SystemExit(0)
    if operation == "require-process-retired":
        raise SystemExit(int(os.environ.get("FAKE_IDENTITY_RETIREMENT_STATUS", "0")))
    if len(helper_arguments) == 6 and operation.isdecimal():
        print(json.dumps({
            "operator_container_uid": 1000,
            "operator_container_gid": 1000,
            "provider_host_uid": 1000,
            "provider_host_gid": 1000,
        }))
        raise SystemExit(0)

os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
PY
chmod 0755 "$test_tools/python3"
printf '%s\n' \
    '#!/bin/sh' \
    'printf '\''%s'\'' "${FAKE_NVIDIA_SMI_OUTPUT:-}"' \
    'exit "${FAKE_NVIDIA_SMI_STATUS:-0}"' \
    > "$test_tools/nvidia-smi"
chmod 0755 "$test_tools/nvidia-smi"

write_fixture() {
    local path=$1 content=$2 parent=${1%/*}
    [[ "$parent" == "$path" ]] || mkdir -p -- "$fixture/$parent"
    printf '%s' "$content" > "$fixture/$path"
}

assert_file_equals() {
    [[ "$(<"$1")" == "$2" ]] || fail "$3"
}

assert_file_contains() {
    grep -Fq -- "$2" "$1" || fail "$3"
}

assert_file_excludes() {
    ! grep -Fq -- "$2" "$1" || fail "$3"
}

first_file_line() {
    grep -nF -m1 -- "$2" "$1" | cut -d: -f1
}

list_context_paths() {
    local context=$1 output=$2
    find "$context" -mindepth 1 ! -type d -printf '%P\n' | LC_ALL=C sort \
        > "$output"
}

assert_context_paths() {
    local context=$1 message=$2
    shift 2
    printf '%s\n' "$@" > "$work/expected-paths"
    list_context_paths "$context" "$work/actual-paths"
    diff -u "$work/expected-paths" "$work/actual-paths" || fail "$message"
}

write_fixture containers/provider/Dockerfile "FROM docker.io/library/python:fixture@sha256:$(printf 'a%.0s' {1..64})"$'\n'
# The up boundary invokes retirement only after releasing its image and
# deployment locks. The retirement algorithm has separate Engine-port tests.
write_fixture scripts/retire-images.py $'import fcntl, os, pathlib, sys\nroot=pathlib.Path(__file__).resolve().parent.parent\nfds=[]\npaths=[root]\nif not os.environ.get("FAKE_BUILD_RETIRE_LOG"):\n paths.extend((root/"secrets/deployments/test", pathlib.Path(os.environ["XDG_RUNTIME_DIR"])/"magnet-deploy-provider-test.lock"))\nfor path in paths:\n fd=os.open(path,os.O_RDONLY)\n fds.append(fd)\n fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)\nif os.environ.get("FAKE_BUILD_RETIRE_LOG"):\n pathlib.Path(os.environ["FAKE_BUILD_RETIRE_LOG"]).write_text("retired\\n")\nelse:\n with open(os.environ["FAKE_DOCKER_LOG"],"a") as log: log.write("image-retirement-after-up\\n")\nraise SystemExit(int(os.environ.get("FAKE_IMAGE_RETIRE_STATUS","0")))\n'
write_fixture containers/provider/image-inputs.txt \
    $'containers/provider/Dockerfile\nprovider-core-install.lock\nprovider-core-release.json\nprovider/\npyproject.toml\nrequirements.lock\nscripts/provider-wheel-report.py\nscripts/stage-wheels.py\nshared/protocol.py\nwheelhouse-tool-release.json\n'
write_fixture provider/process.py $'PROVIDER=1\n'

mkdir "$work/wheelhouse"
printf '%s\n' 'synthetic core wheel' > "$work/wheelhouse/provider_core-0.2.0-py3-none-any.whl"
write_fixture pyproject.toml $'[project]\nname="fixture-core"\ndependencies=["provider-core[api]==0.2.0"]\n'
core_digest="$(sha256sum < "$work/wheelhouse/provider_core-0.2.0-py3-none-any.whl")"
export FAKE_CORE_DIGEST=${core_digest%% *}
cat > "$work/wheelhouse/wheelhouse-tool-0.0.1.pyz" <<'PY'
import json, os, sys
if sys.argv[1] == 'report':
    print(json.dumps([{'directory': '.wheelhouse', 'filename': 'provider_core-0.2.0-py3-none-any.whl', 'sha256': os.environ['FAKE_CORE_DIGEST']}]))
elif sys.argv[1] == 'identity':
    print('0' * 64)
elif sys.argv[1] == 'stream':
    print('fixture streamed context')
    raise SystemExit(int(os.environ.get('FAKE_PROVIDER_STREAM_STATUS', '0')))
PY
tool_digest=$(sha256sum < "$work/wheelhouse/wheelhouse-tool-0.0.1.pyz")
write_fixture wheelhouse-tool-release.json "{\"version\":\"0.0.1\",\"sha256\":\"${tool_digest%% *}\"}"
write_fixture requirements.lock $'fixture-dependency==1.0 \\\n    --hash=sha256:'"${core_digest%% *}"$'\n'
write_fixture provider-core-install.lock $'provider-core==0.2.0 \\\n    --hash=sha256:'"${core_digest%% *}"$'\n'
write_fixture provider-core-native-install.lock $'provider-core==0.2.0 \\\n    --hash=sha256:'"${core_digest%% *}"$'\n'
lock_digest="$(sha256sum < "$fixture/provider-core-install.lock")"
native_lock_digest="$(sha256sum < "$fixture/provider-core-native-install.lock")"
write_fixture provider-core-release.json \
    "{\"version\":\"0.2.0\",\"wheel_sha256\":\"${core_digest%% *}\",\"install_lock_sha256\":\"${lock_digest%% *}\",\"native_install_lock_sha256\":\"${native_lock_digest%% *}\"}"
export WHEELHOUSE_INPUT_ORIGIN='command line' WHEELHOUSE_INPUT="$work/wheelhouse"

write_fixture products/default/provider/image-inputs.txt \
    $'products/default/provider/product.py\nproducts/default/provider/pyproject.toml\n'
write_fixture products/default/provider/product.py $'PRODUCT=1\n'
write_fixture products/default/provider/pyproject.toml $'[project]\nname="fixture-product"\n'
write_fixture models/test_runner/runner/Dockerfile.runner $'FROM docker.io/library/python:fixture@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n'
write_fixture models/test_runner/runner/check-inputs.sh \
    $'#!/usr/bin/env bash\nset -euo pipefail\nprintf \'%s\\n\' "$*" >> "${FAKE_RUNNER_CHECK_LOG:?}"\nif [[ -n ${FAKE_RUNNER_CHECK_MUTATE_PATH:-} ]]; then\n    printf \'\\n# runner-check drift\\n\' >> "$FAKE_RUNNER_CHECK_MUTATE_PATH"\nfi\nif [[ -n ${FAKE_RUNNER_CHECK_COMMIT_REPO:-} ]]; then\n    git -C "$FAKE_RUNNER_CHECK_COMMIT_REPO" commit --quiet --allow-empty -m \'concurrent clean revision\'\nfi\nexit "${FAKE_RUNNER_CHECK_STATUS:-0}"\n'
chmod 0755 "$fixture/models/test_runner/runner/check-inputs.sh"
write_fixture models/test_runner/runner/common.py $'COMMON=1\n'
write_fixture models/test_runner/runner/serve.compose.yml $'services:\n  runner: {}\n'
write_fixture models/test_runner/runner/serve-check.compose.yml \
    $'services:\n  provider-check: {}\n'
write_fixture models/test_runner/magnet_runner_contracts/runner_test_runner/identity.py \
    $'RUNNER_REF = "test_runner"\nRUNNER_CONTRACT_ID = "fixture.test-runner.v1"\nRUNNER_IMAGE_ENVIRONMENT = "E01_RUNNER_IMAGE_REF"\nRUNNER_GPU_DEVICE_ENVIRONMENT = "E01_GPU_DEVICE"\n'
write_fixture models/test_runner/runner/image-inputs.txt \
    $'models/test_runner/magnet_runner_contracts/runner_test_runner/identity.py\nmodels/test_runner/runner/Dockerfile.runner\nmodels/test_runner/runner/build-requirements.lock\nmodels/test_runner/runner/common.py\nprovider-core-native-install.lock\nprovider-core-release.json\nscripts/provider-wheel-report.py\nscripts/runner-wheel-report.py\nscripts/stage-wheels.py\nshared/protocol.py\nwheelhouse-tool-release.json\n'
write_fixture models/test_runner/runner/build-requirements.lock $'setuptools==78.1.0 \\\n    --hash=sha256:'"${core_digest%% *}"$'\n'
write_fixture models/test_runner/runner/targets/cpu/requirements.lock $'antlr4-python3-runtime==4.9.3 \\\n    --hash=sha256:'"${core_digest%% *}"$'\n'
write_fixture models/test_runner/runner/targets/cpu/serve.compose.yml \
    $'services:\n  runner: {}\n'
write_fixture models/test_runner/runner/targets/cuda/requirements.lock $'cuda==1 \\\n    --hash=sha256:'"${core_digest%% *}"$'\n'
write_fixture models/test_runner/runner/targets/cuda/serve.compose.yml \
    $'services:\n  runner: {}\n'
write_fixture models/other_runner/runner/Dockerfile.runner $'FROM scratch\n'
write_fixture models/other_runner/runner/check-inputs.sh $'#!/bin/sh\nexit 0\n'
chmod 0755 "$fixture/models/other_runner/runner/check-inputs.sh"
write_fixture models/other_runner/magnet_runner_contracts/runner_other_runner/identity.py \
    $'RUNNER_REF = "other_runner"\nRUNNER_CONTRACT_ID = "fixture.other-runner.v1"\nRUNNER_IMAGE_ENVIRONMENT = "OTHER_RUNNER_IMAGE_REF"\nRUNNER_GPU_DEVICE_ENVIRONMENT = "OTHER_GPU_DEVICE"\n'
write_fixture models/other_runner/runner/image-inputs.txt \
    $'models/other_runner/magnet_runner_contracts/runner_other_runner/identity.py\nmodels/other_runner/runner/Dockerfile.runner\nmodels/other_runner/runner/worker.py\n'
write_fixture models/other_runner/runner/worker.py $'WORKER=1\n'
write_fixture models/other_runner/runner/serve.compose.yml \
    $'services:\n  runner-other: {}\n'
write_fixture models/other_runner/runner/targets/edge/requirements.lock \
    $'edge==1\n'
write_fixture models/other_runner/runner/targets/edge/serve.compose.yml \
    $'services:\n  runner-other:\n    environment:\n      GPU: ${OTHER_GPU_DEVICE:?}\n'
write_fixture compose/provider.yml $'services:\n  provider: {}\n'
write_fixture compose/provider-deployment.yml $'services: {}\n'
mkdir -p "$fixture/products/default" \
    "$fixture/config/deployments/test" \
    "$fixture/models/e_01_jvae_nmrexp/provider" \
    "$fixture/models/test_runner/provider" \
    "$fixture/models/other/provider"
cp -a -- "$source_root/models/embedded_fixture" \
    "$fixture/models/embedded_fixture"
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/provider-deployment.toml" \
    "$fixture/products/default/provider-deployment.toml"
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/implementation-deployment.toml" \
    "$fixture/models/e_01_jvae_nmrexp/provider/deployment.toml"
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/implementation-deployment.toml" \
    "$fixture/models/test_runner/provider/deployment.toml"
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/implementation-deployment-other.toml" \
    "$fixture/models/other/provider/deployment.toml"
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets.toml" \
    "$fixture/config/deployments/test/deployment.toml"
write_fixture config/deployments/test/provider.toml $'config = 1\n'
write_fixture config/deployments/test/implementations/e01.toml $'e01 = 1\n'
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/binding-config-other.toml" \
    "$fixture/config/deployments/test/implementations/other.toml"
cp -- "$source_root/models/embedded_fixture/provider/embedded_fixture.toml.example" \
    "$fixture/config/deployments/test/implementations/embedded_fixture.toml"
write_fixture models/e_01_jvae_nmrexp/provider/provider.compose.yml \
    $'services:\n  provider: {}\n'
write_fixture models/e_01_jvae_nmrexp/provider/binding.py $'BINDING=1\n'
write_fixture models/e_01_jvae_nmrexp/provider/image-inputs.txt \
    $'models/e_01_jvae_nmrexp/provider/binding.py\nmodels/e_01_jvae_nmrexp/pyproject.toml\n'
write_fixture models/e_01_jvae_nmrexp/pyproject.toml \
    $'[project]\nname="fixture-binding"\n'
write_fixture models/other/provider/provider.compose.yml \
    $'services:\n  provider: {}\n'
write_fixture models/other/provider/binding.py $'OTHER_BINDING=1\n'
write_fixture models/other/provider/image-inputs.txt \
    $'models/other/provider/binding.py\nmodels/other/pyproject.toml\n'
write_fixture models/other/pyproject.toml $'[project]\nname="fixture-other"\n'
write_fixture secrets/deployments/test/implementations/e01/openai-chat-completions.d/.keep ''
write_fixture secrets/deployments/test/implementations/other/batch-credentials.d/.keep ''
mkdir -p \
    "$fixture/secrets/deployments/test/implementations/embedded_fixture"
write_fixture selected-ca.crt $'fixture CA\n'
write_fixture selected-credential.json $'{"fixture": true}\n'
write_fixture secrets/deployments/test/api.toml $'definition = "captured"\n'
export FAKE_DELIVERY_CREDENTIAL="$fixture/selected-credential.json" FAKE_DELIVERY_CA="$fixture/selected-ca.crt"
export FAKE_DELIVERY_DEFINITION="$fixture/secrets/deployments/test/api.toml"
chmod 0600 "$fixture/secrets/deployments/test/api.toml" "$fixture/config/deployments/test/provider.toml"

write_fixture shared/protocol.py $'PROTOCOL=1\n'
write_fixture unrelated.txt $'one\n'
write_fixture .gitignore 
git -C "$fixture" config user.name 'Image Input Check'
git -C "$fixture" config user.email 'image-input-check@example.invalid'
git -C "$fixture" config core.filemode true

commit_fixture() {
    git -C "$fixture" add --all
    git -C "$fixture" commit --quiet -m "$1"
    git -C "$fixture" rev-parse --verify HEAD
}

input_id() {
    local revision=$1 role=$2
    shift 2
    "$fixture/scripts/image-build-inputs.sh" id "$role" "$revision" \
        linux/amd64 "$@"
}

revision=$(commit_fixture initial)
provider_id=$(input_id "$revision" provider)
cpu_id=$(input_id "$revision" runner test_runner cpu)
cuda_id=$(input_id "$revision" runner test_runner cuda)
mkdir "$work/provider-initial"
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 "$work/provider-initial" >/dev/null
assert_context_paths "$work/provider-initial" \
    'provider context did not contain exactly its selected product closure' \
    containers/provider/Dockerfile \
    models/e_01_jvae_nmrexp/provider/binding.py \
    models/e_01_jvae_nmrexp/provider/deployment.toml \
    models/e_01_jvae_nmrexp/pyproject.toml \
    products/default/provider-deployment.toml \
    products/default/provider/product.py \
    products/default/provider/pyproject.toml \
    provider-core-install.lock \
    provider-core-release.json \
    provider/process.py \
    pyproject.toml \
    requirements.lock \
    scripts/provider-wheel-report.py \
    scripts/stage-wheels.py \
    shared/protocol.py \
    wheelhouse-tool-release.json
cp "$work/actual-paths" "$work/provider-singleton-paths"
mkdir "$work/provider-stream"
"$fixture/scripts/image-build-inputs.sh" materialize-stream provider "$revision" \
    linux/amd64 default "$work/provider-stream" "$work/provider-sources.json" >/dev/null
printf 'changed after Git capture\n' > "$work/provider-stream/provider/process.py"
python3 -I - "$work/provider-sources.json" "$work/provider-stream/provider/process.py" <<'PY'
import hashlib, json, pathlib, sys
entries = json.loads(pathlib.Path(sys.argv[1]).read_text())
entry = next(item for item in entries if item['destination'] == 'source/provider/process.py')
assert entry['sha256'] == hashlib.sha256(b'PROVIDER=1\n').hexdigest()
assert entry['sha256'] != hashlib.sha256(pathlib.Path(sys.argv[2]).read_bytes()).hexdigest()
assert entry['executable'] is False
PY

# The second real product must change only its selected closure, not the
# default identity. Capture actual lightweight G01 declarations/packages;
# inference and artifact canaries must remain outside the builder context.
mkdir -p "$fixture/products/g01_local" "$fixture/models/g_01_nmr_forward/provider" \
    "$fixture/models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward"
cp -a -- "$source_root/products/g01_local/." "$fixture/products/g01_local/"
cp -a -- "$source_root/models/g_01_nmr_forward/magnet_runner_contracts" \
    "$fixture/models/g_01_nmr_forward/"
cp -a -- "$source_root/models/g_01_nmr_forward/provider/magnet_provider_bindings" \
    "$fixture/models/g_01_nmr_forward/provider/"
for file in deployment.toml image-inputs.txt; do
    cp -- "$source_root/models/g_01_nmr_forward/provider/$file" \
        "$fixture/models/g_01_nmr_forward/provider/$file"
done
cp -- "$source_root/models/g_01_nmr_forward/pyproject.toml" \
    "$fixture/models/g_01_nmr_forward/pyproject.toml"
cp -- "$source_root/models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/client_input.py" \
    "$fixture/models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/"
solvent_resource=magnet/datasets/nmrexp/jslots=8__maxbad=1000__trace=0__v1/20260205-195935/solvent_vocab.json
mkdir -p "$fixture/models/g_01_nmr_forward/${solvent_resource%/*}"
cp -- "$source_root/models/g_01_nmr_forward/$solvent_resource" \
    "$fixture/models/g_01_nmr_forward/$solvent_resource"
write_fixture models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/inference_canary.py $'NOT_PROVIDER_INPUT=1\n'
write_fixture models/g_01_nmr_forward/runner/release/checkpoint_canary.pt $'NOT_PROVIDER_INPUT\n'
revision=$(commit_fixture 'add independent G01 local product')
[[ "$(input_id "$revision" provider)" == "$provider_id" && \
    "$(input_id "$revision" provider default)" == "$provider_id" ]] ||
    fail 'adding or explicitly selecting G01 changed the default provider input identity'
g01_provider_id=$(input_id "$revision" provider g01_local)
[[ "$g01_provider_id" != "$provider_id" ]] || fail 'G01 selection reused the default provider identity'
mkdir "$work/provider-explicit-default" "$work/provider-g01"
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 default "$work/provider-explicit-default" >/dev/null
diff -qr "$work/provider-initial" "$work/provider-explicit-default" ||
    fail 'explicit default selection changed the captured files or bytes'
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 g01_local "$work/provider-g01" >/dev/null
assert_context_paths "$work/provider-g01" 'G01 provider context differs from its lightweight installed closure' \
    containers/provider/Dockerfile \
    models/g_01_nmr_forward/magnet/datasets/nmrexp/jslots=8__maxbad=1000__trace=0__v1/20260205-195935/solvent_vocab.json \
    models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/client_input.py \
    models/g_01_nmr_forward/magnet_runner_contracts/runner_g_01_nmr_forward/identity.py \
    models/g_01_nmr_forward/magnet_runner_contracts/runner_g_01_nmr_forward/session.py \
    models/g_01_nmr_forward/provider/deployment.toml \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/about/hello.md \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/analysis_failure_policy.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/analysis_failure_policy.toml \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/binding.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/binding_config_v2.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/identity.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/processor.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/prompts/interpreter.md \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/provider_input.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/runner.py \
    models/g_01_nmr_forward/pyproject.toml \
    products/g01_local/provider-deployment.toml \
    products/g01_local/provider/magnet_provider_products/g01_local/__init__.py \
    products/g01_local/provider/magnet_provider_products/g01_local/command.py \
    products/g01_local/provider/pyproject.toml \
    provider-core-install.lock \
    provider-core-release.json \
    provider/process.py \
    pyproject.toml \
    requirements.lock \
    scripts/provider-wheel-report.py \
    scripts/stage-wheels.py \
    shared/protocol.py \
    wheelhouse-tool-release.json
# Combined selection reuses the existing fixture E01 authority and adds only
# the real lightweight E02/G01 packages. It must not broaden sibling captures.
mkdir -p "$fixture/products/proart" "$fixture/models/e_02_ch_nmrexp/provider" \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp"
cp -a -- "$source_root/products/proart/." "$fixture/products/proart/"
cp -a -- "$source_root/models/e_02_ch_nmrexp/magnet_runner_contracts" \
    "$fixture/models/e_02_ch_nmrexp/"
cp -a -- "$source_root/models/e_02_ch_nmrexp/provider/magnet_provider_bindings" \
    "$fixture/models/e_02_ch_nmrexp/provider/"
cp -a -- "$source_root/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input" \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/"
for file in deployment.toml image-inputs.txt; do
    cp -- "$source_root/models/e_02_ch_nmrexp/provider/$file" \
        "$fixture/models/e_02_ch_nmrexp/provider/$file"
done
cp -- "$source_root/models/e_02_ch_nmrexp/pyproject.toml" \
    "$fixture/models/e_02_ch_nmrexp/pyproject.toml"
write_fixture models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/inference_canary.py $'NOT_PROVIDER_INPUT=1\n'
write_fixture models/e_02_ch_nmrexp/runner/release/checkpoint_canary.pt $'NOT_PROVIDER_INPUT\n'
revision=$(commit_fixture 'add combined ProArt selection')
proart_provider_id=$(input_id "$revision" provider proart)
[[ "$proart_provider_id" =~ ^sha256:[0-9a-f]{64}$ && \
    "$proart_provider_id" != "$provider_id" && "$proart_provider_id" != "$g01_provider_id" && \
    "$(input_id "$revision" provider)" == "$provider_id" && \
    "$(input_id "$revision" provider default)" == "$provider_id" && \
    "$(input_id "$revision" provider g01_local)" == "$g01_provider_id" ]] ||
    fail 'combined selection changed sibling input identities or reused one'
mkdir "$work/provider-proart"
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 proart "$work/provider-proart" >/dev/null
# Prior assertions established both sibling contexts. Reuse only their shared
# implementation/core leaves, excluding each sibling product package.
{
    sed '/^products\//d' "$work/provider-singleton-paths"
    sed '/^products\//d' "$work/actual-paths"
    printf '%s\n' \
        models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py \
        models/e_02_ch_nmrexp/magnet_runner_contracts/runner_e_02_ch_nmrexp/identity.py \
        models/e_02_ch_nmrexp/magnet_runner_contracts/runner_e_02_ch_nmrexp/session.py \
        models/e_02_ch_nmrexp/provider/deployment.toml \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/__init__.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/about/hello.md \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/analysis_failure_policy.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/analysis_failure_policy.toml \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/binding.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/binding_config_v2.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/binding_policy.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/generation_backend.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/identity.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/processor.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/prompts/interpreter.md \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/provider_input.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/runner.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/unix_runner_backend.py \
        models/e_02_ch_nmrexp/pyproject.toml \
        products/proart/provider-deployment.toml \
        products/proart/provider/magnet_provider_products/proart/__init__.py \
        products/proart/provider/magnet_provider_products/proart/command.py \
        products/proart/provider/pyproject.toml
} | LC_ALL=C sort -u > "$work/proart-expected-paths"
list_context_paths "$work/provider-proart" "$work/proart-actual-paths"
diff -u "$work/proart-expected-paths" "$work/proart-actual-paths" ||
    fail 'ProArt capture differs from the closed three-binding source set'
printf '\n# combined selected drift\n' >> \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py"
revision=$(commit_fixture 'change combined-only E02 input')
[[ "$(input_id "$revision" provider proart)" != "$proart_provider_id" && \
    "$(input_id "$revision" provider)" == "$provider_id" && \
    "$(input_id "$revision" provider g01_local)" == "$g01_provider_id" ]] ||
    fail 'selected E02 drift missed ProArt or altered a sibling identity'
cp -- "$source_root/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py" \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py"
revision=$(commit_fixture 'restore combined-only E02 input')
[[ "$(input_id "$revision" provider proart)" == "$proart_provider_id" ]] ||
    fail 'restoring selected E02 bytes did not restore ProArt identity'
for product in '' '../default' 'missing_product' 'bad__key'; do
    if input_id "$revision" provider "$product" > /dev/null 2> "$work/product-rejection"; then
        fail 'malformed or unavailable committed product declaration was accepted'
    fi
done
printf '\n# unselected fixture drift\n' >> \
    "$fixture/models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py"
revision=$(commit_fixture 'change unselected embedded fixture binding')
[[ "$(input_id "$revision" provider)" == "$provider_id" ]] ||
    fail 'the unselected embedded fixture altered default provider inputs'
cp -- "$source_root/models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py" \
    "$fixture/models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py"
revision=$(commit_fixture 'restore unselected embedded fixture binding')
provider_contract_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"}],"product_id":"default"}'
for identity in "$provider_id" "$cpu_id" "$cuda_id"; do
    [[ "$identity" =~ ^sha256:[0-9a-f]{64}$ ]] ||
        fail 'image input identity is malformed'
done
[[ "$cpu_id" != "$cuda_id" ]] || fail 'runner target did not affect image input ID'

provider_reference="$(
    "$fixture/scripts/local-image-reference.sh" provider "$provider_id"
)"
runner_reference="$(
    "$fixture/scripts/local-image-reference.sh" runner "$cpu_id" \
        test_runner cpu
)"
cuda_reference="$(
    "$fixture/scripts/local-image-reference.sh" runner "$cuda_id" \
        test_runner cuda
)"
readonly docker_log="$work/provider-build.docker.log"
readonly build_stdout="$work/provider-build.stdout"
readonly build_stderr="$work/provider-build.stderr"
readonly build_tmp="$work/provider-build-tmp"
readonly build_retire_log="$work/image-retirement-after-build"
interactive_build_choice=0
mkdir "$build_tmp"

run_provider_build() {
    : > "$docker_log"
    : > "$build_stdout"
    : > "$build_stderr"
    rm -f -- "$build_retire_log"
    local -a invocation=(setsid --wait "$fixture/scripts/provider-deployment.sh" provider-build)
    if (( interactive_build_choice == 1 )); then
        local interactive_command
        printf -v interactive_command '%q provider-build' "$fixture/scripts/provider-deployment.sh"
        invocation=(timeout --signal=TERM --kill-after=2s 15s script -qec "$interactive_command" /dev/null)
    fi
    set +e
    env \
        PATH="$test_tools:$PATH" \
        TMPDIR="$build_tmp" \
        IMAGE_PLATFORM=linux/amd64 \
        NETWORK_INTERFACE_INPUT_ORIGIN=undefined NETWORK_INTERFACE_INPUT='' \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_BUILD_RETIRE_LOG="$build_retire_log" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$provider_id" \
        FAKE_DOCKER_IMAGE_REVISION="$revision" \
        FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$provider_contract_inventory" \
        "$@" \
        "${invocation[@]}" \
        > "$build_stdout" 2> "$build_stderr"
    build_status=$?
    set -e
}

for product_input in \
    'PRODUCT_INPUT_ORIGIN=environment' \
    'PRODUCT_INPUT_ORIGIN=file' \
    'PRODUCT_INPUT=' \
    'PRODUCT_INPUT=../default' \
    'PRODUCT_INPUT=unknown'; do
    run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=default "$product_input"
    [[ "$build_status" == 2 && ! -s "$docker_log" && \
        -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] ||
        fail 'invalid PRODUCT selection reached source capture or Docker effects'
done
g01_inventory='{"implementations":[{"implementation_ref":"g01","runner_contract_id":"magnet.g01.runner.v1","runner_ref":"g_01_nmr_forward"}],"product_id":"g01_local"}'
for product_action in config down provider-interpreter-outage-check runner-build; do
    : > "$docker_log"
    if env PATH="$test_tools:$PATH" FAKE_DOCKER_LOG="$docker_log" \
        PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=g01_local \
        "$fixture/scripts/provider-deployment.sh" "$product_action" \
        > "$build_stdout" 2> "$build_stderr"; then
        fail 'PRODUCT reached an unrelated deployment, resilience or runner action'
    fi
    [[ ! -s "$docker_log" && "$(<"$build_stderr")" == *'Cannot use PRODUCT'* ]] ||
        fail 'wrong-action PRODUCT rejection missed its owner or reached Docker effects'
done
run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=g01_local \
    FAKE_DOCKER_IMAGE_INPUT_ID="$g01_provider_id" \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$g01_inventory"
[[ "$build_status" == 0 && ! -s "$build_stderr" && \
    "$(cat "$docker_log")" == *"PROVIDER_CONTRACT_INVENTORY=$g01_inventory"* && \
    "$(<"$build_stdout")" == *"inputs=$g01_provider_id" ]] ||
    fail "G01 product image build did not use its captured identity and declared inventory build argument: $(cat "$build_stderr")"
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'G01 stream capture was not removed'

proart_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},{"implementation_ref":"e02","runner_contract_id":"magnet.e02.runner.v3","runner_ref":"e_02_ch_nmrexp"},{"implementation_ref":"g01","runner_contract_id":"magnet.g01.runner.v1","runner_ref":"g_01_nmr_forward"}],"product_id":"proart"}'
run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=proart \
    FAKE_DOCKER_IMAGE_INPUT_ID="$proart_provider_id" \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$proart_inventory"
[[ "$build_status" == 0 && ! -s "$build_stderr" && \
    "$(cat "$docker_log")" == *"PROVIDER_CONTRACT_INVENTORY=$proart_inventory"* && \
    "$(<"$build_stdout")" == *"inputs=$proart_provider_id" ]] ||
    fail 'ProArt build did not use its selected identity and three-contract inventory'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'ProArt stream capture was not removed'

# Cache selection is explicit; missing or relative paths must fail before Docker.
for invalid_choice in \
    'WHEELHOUSE_INPUT_ORIGIN=environment' \
    'WHEELHOUSE_INPUT=' \
    'WHEELHOUSE_INPUT=relative' \
    'WHEELHOUSE_INPUT=/missing-wheel-cache'; do
    run_provider_build "$invalid_choice"
    [[ "$build_status" == 2 && ! -s "$docker_log" && \
        -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] ||
        fail 'invalid wheelhouse selection reached Docker or retained capture'
done
run_provider_build WHEELHOUSE_INPUT_ORIGIN=undefined WHEELHOUSE_INPUT=''
[[ "$build_status" == 2 && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'must be set on the make command line'* ]] ||
    fail 'an unattended provider build silently selected a cache'

run_provider_build NETWORK_INTERFACE_INPUT_ORIGIN='command line' NETWORK_INTERFACE_INPUT=system
[[ "$build_status" == 2 && ! -s "$docker_log" ]] ||
    fail 'offline provider build accepted a network-route input'

run_provider_build FAKE_MUTATE_PATH="$fixture/unrelated.txt"
[[ "$build_status" == 0 && ! -s "$build_stderr" ]] ||
    fail 'provider build did not accept its verified captured context'
mapfile -t build_commands < "$docker_log"
[[ ${#build_commands[@]} -eq 7 && \
    "${build_commands[0]}" == *'run --rm --cidfile '* && \
    "${build_commands[0]}" == *'--pull=missing --network=none'* && \
    "${build_commands[1]}" == *"build --pull=false --network none --platform linux/amd64"* && \
    "${build_commands[1]}" == *"--build-arg SOURCE_REVISION=$revision"* && \
    "${build_commands[1]}" == *"--build-arg IMAGE_INPUT_ID=$provider_id"* && \
    "${build_commands[1]}" == *"--build-arg PROVIDER_CONTRACT_INVENTORY=$provider_contract_inventory"* && \
    "${build_commands[1]}" == *'--file source/containers/provider/Dockerfile -'* && \
    "${build_commands[5]}" == "tag sha256:0000000000000000000000000000000000000000000000000000000000000001 $provider_reference" && \
    "$(<"$build_stdout")" == \
        "built and verified $provider_reference image=sha256:0000000000000000000000000000000000000000000000000000000000000001 revision=$revision inputs=$provider_id" ]] ||
    fail 'provider build did not publish and verify its exact captured identity'
[[ -f "$build_retire_log" ]] || fail 'provider build did not retire images after releasing its lock'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'provider stream capture was not removed'
git -C "$fixture" restore -- unrelated.txt

run_provider_build FAKE_IMAGE_RETIRE_STATUS=7
[[ "$build_status" == 0 && -f "$build_retire_log" && \
    "$(<"$build_stdout")" == *'built and verified'* && \
    "$(<"$build_stderr")" == *'image was prepared'* && \
    "$(<"$build_stderr")" == *'retirement did not complete'* ]] ||
    fail 'retirement failure changed the completed provider build outcome'

run_provider_build FAKE_PROVIDER_REPORT_STATUS=7
[[ "$build_status" == 7 && "$(cat "$build_stderr")" == *'retirement is unconfirmed'* && \
    -n "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] ||
    fail 'failed selection did not retain its possibly borrowed inputs'
rm -rf -- "$build_tmp"/*

run_provider_build FAKE_PROVIDER_STREAM_STATUS=7
[[ "$build_status" == 7 && "$(cat "$docker_log")" != *'tag sha256:'* ]] ||
    fail 'failed stream was admitted as a provider image'

run_provider_build FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY='{}'
mapfile -t build_commands < "$docker_log"
[[ "$build_status" == 2 && ! -s "$build_stdout" && \
    ${#build_commands[@]} -eq 4 && \
    "$(<"$build_stderr")" == *'product contract inventory does not match'* ]] ||
    fail 'provider build accepted an image with the wrong product contracts'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'failed provider capture was not removed'

run_provider_build FAKE_DOCKER_BUILD_STATUS=7
mapfile -t build_commands < "$docker_log"
[[ "$build_status" == 7 && ! -f "$build_retire_log" && ! -s "$build_stdout" && \
    ${#build_commands[@]} -eq 2 && \
    "$(<"$build_stderr")" == *'no new input tag was published'* ]] ||
    fail 'provider build failure did not preserve its unverified effect state'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'failed provider build capture was not removed'

run_provider_build FAKE_DOCKER_IMAGE_INPUT_ID="sha256:$(printf 'f%.0s' {1..64})"
mapfile -t build_commands < "$docker_log"
[[ "$build_status" == 2 && ! -s "$build_stdout" && \
    ${#build_commands[@]} -eq 3 && \
    "$(<"$build_stderr")" == *'built image did not yield its expected identity'* ]] ||
    fail 'provider build accepted an unverified content-selected tag'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'unverified provider capture was not removed'

write_fixture unrelated.txt $'dirty\n'
run_provider_build
[[ "$build_status" == 2 && ! -s "$build_stdout" && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'uncommitted or untracked changes'* ]] ||
    fail 'provider build admitted a dirty checkout to Docker'
git -C "$fixture" restore -- unrelated.txt

mkdir -p \
    "$fixture/models/e_01_jvae_nmrexp/build/lib" \
    "$fixture/models/e_01_jvae_nmrexp/dist"
run_provider_build
[[ "$build_status" == 2 && ! -s "$build_stdout" && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'host-side Python package output exists'* && \
    "$(<"$build_stderr")" == *'residue: models/e_01_jvae_nmrexp/build'* && \
    "$(<"$build_stderr")" == *'residue: models/e_01_jvae_nmrexp/dist'* ]] ||
    fail 'provider build admitted ignored host-side Python package output'
rm -rf -- \
    "$fixture/models/e_01_jvae_nmrexp/build" \
    "$fixture/models/e_01_jvae_nmrexp/dist"

run_provider_build RUNNER_INPUT_ORIGIN='command line'
[[ "$build_status" == 2 && ! -s "$build_stdout" && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'RUNNER is not an input'* ]] ||
    fail 'provider build admitted a runner selector'

readonly runner_check_log="$work/runner-build.check.log"
readonly runner_stdout="$work/runner-build.stdout"
readonly runner_stderr="$work/runner-build.stderr"

run_runner_build() {
    : > "$docker_log"
    : > "$runner_check_log"
    : > "$runner_stdout"
    : > "$runner_stderr"
    rm -f -- "$build_retire_log"
    set +e
    env \
        PATH="$test_tools:$PATH" \
        TMPDIR="$build_tmp" \
        IMAGE_PLATFORM=linux/amd64 \
        NETWORK_INTERFACE_INPUT_ORIGIN=undefined NETWORK_INTERFACE_INPUT='' \
        RUNNER_INPUT=test_runner \
        RUNNER_INPUT_ORIGIN='command line' \
        TARGET_INPUT=cpu \
        TARGET_INPUT_ORIGIN='command line' \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_BUILD_RETIRE_LOG="$build_retire_log" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$cpu_id" \
        FAKE_DOCKER_IMAGE_REVISION="$revision" \
        FAKE_DOCKER_RUNNER_REF=test_runner \
        FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.test-runner.v1 \
        FAKE_DOCKER_RUNNER_TARGET=cpu \
        FAKE_RUNNER_CHECK_LOG="$runner_check_log" \
        "$@" \
        "$fixture/scripts/provider-deployment.sh" runner-build \
        > "$runner_stdout" 2> "$runner_stderr"
    runner_build_status=$?
    set -e
}

run_runner_build
mapfile -t build_commands < "$docker_log"
[[ "$runner_build_status" == 0 && ! -s "$runner_stderr" && \
    "$(<"$runner_check_log")" == '--target cpu' && \
    ${#build_commands[@]} -eq 6 && \
    "${build_commands[0]}" == *'run --rm --cidfile '* && \
    "${build_commands[1]}" == *"build --pull=false --network none --platform linux/amd64"* && \
    "${build_commands[1]}" == *"--build-arg RUNNER_TARGET=cpu"* && \
    "${build_commands[1]}" == *"--build-arg RUNNER_REF=test_runner"* && \
    "${build_commands[1]}" == *"--build-arg RUNNER_CONTRACT_ID=fixture.test-runner.v1"* && \
    "${build_commands[1]}" == *"--build-arg SOURCE_REVISION=$revision"* && \
    "${build_commands[1]}" == *"--build-arg IMAGE_INPUT_ID=$cpu_id"* && \
    "${build_commands[1]}" == *'--file models/test_runner/runner/Dockerfile.runner -'* && \
    "${build_commands[4]}" == "tag sha256:0000000000000000000000000000000000000000000000000000000000000001 $runner_reference" && \
    "$(<"$runner_stdout")" == \
        "built and verified $runner_reference image=sha256:0000000000000000000000000000000000000000000000000000000000000001 revision=$revision inputs=$cpu_id" ]] ||
    { printf 'runner status: %s\n' "$runner_build_status" >&2; cat "$runner_stderr" "$docker_log" >&2; fail 'runner build did not publish and verify its exact selected target'; }
[[ -f "$build_retire_log" ]] || fail 'runner build did not retire images after releasing its lock'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'runner stream capture was not removed'

run_runner_build FAKE_IMAGE_RETIRE_STATUS=7
[[ "$runner_build_status" == 0 && -f "$build_retire_log" && \
    "$(<"$runner_stdout")" == *'built and verified'* && \
    "$(<"$runner_stderr")" == *'retirement did not complete'* ]] ||
    fail 'retirement failure changed the completed runner build outcome'

run_runner_build FAKE_RUNNER_CHECK_STATUS=7
[[ "$runner_build_status" == 7 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == \
        *'No runner image build or disposable runner service was started'* ]] ||
    fail 'runner build did not preserve its input-check failure'

run_runner_build FAKE_RUNNER_CHECK_STATUS=124
[[ "$runner_build_status" == 124 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == *'status 124'* && \
    "$(<"$runner_stderr")" == *'outer deadline 10m'* ]] ||
    fail 'runner build did not explain its bounded input-check failure'

run_runner_build \
    FAKE_RUNNER_CHECK_MUTATE_PATH="$fixture/unrelated.txt"
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == *'uncommitted or untracked changes'* ]] ||
    fail 'runner build admitted checkout drift after its input check'
git -C "$fixture" restore -- unrelated.txt

run_runner_build FAKE_DOCKER_BUILD_STATUS=124
mapfile -t build_commands < "$docker_log"
[[ "$runner_build_status" == 124 && ! -f "$build_retire_log" && ! -s "$runner_stdout" && \
    ${#build_commands[@]} -eq 2 && \
    "$(<"$runner_stderr")" == *'no new input tag was published'* && \
    "$(<"$runner_stderr")" == *'outer deadline 6h'* ]] ||
    fail 'runner build did not preserve its six-hour deadline failure'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'runner stream capture was not removed'

run_runner_build FAKE_DOCKER_RUNNER_TARGET=cuda
mapfile -t build_commands < "$docker_log"
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    ${#build_commands[@]} -eq 3 && \
    "$(<"$runner_stderr")" == *'requires target cpu'* ]] ||
    fail 'runner build accepted an image with the wrong target label'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'runner stream capture was not removed'

run_runner_build FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.other-contract.v1
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    "$(<"$runner_stderr")" == *'requires contract fixture.test-runner.v1'* ]] ||
    fail 'runner build accepted an image with the wrong contract label'

write_fixture models/test_runner/magnet_runner_contracts/runner_test_runner/identity.py \
    $'RUNNER_REF = "other_runner"\nRUNNER_CONTRACT_ID = "fixture.test-runner.v1"\nRUNNER_IMAGE_ENVIRONMENT = "E01_RUNNER_IMAGE_REF"\nRUNNER_GPU_DEVICE_ENVIRONMENT = "E01_GPU_DEVICE"\n'
commit_fixture 'mismatch runner identity' >/dev/null
run_runner_build
[[ "$runner_build_status" == 2 && ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == *'captured identity selects other_runner'* ]] ||
    fail 'runner build admitted a captured identity for another runner'
write_fixture models/test_runner/magnet_runner_contracts/runner_test_runner/identity.py \
    $'RUNNER_REF = "test_runner"\nRUNNER_CONTRACT_ID = "fixture.test-runner.v1"\nRUNNER_IMAGE_ENVIRONMENT = "E01_RUNNER_IMAGE_REF"\nRUNNER_GPU_DEVICE_ENVIRONMENT = "E01_GPU_DEVICE"\n'
revision=$(commit_fixture 'restore runner identity')

run_runner_build FAKE_RUNNER_CHECK_COMMIT_REPO="$fixture"
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == \
        *'revision changed while the selected runner inputs were checked'* ]] ||
    fail 'runner build admitted a different clean revision after its input check'

readonly config_stdout="$work/deployment-config.stdout"
readonly config_stderr="$work/deployment-config.stderr"
readonly e01_runner_image_env=E01_RUNNER_IMAGE_REF
readonly e01_gpu_env=E01_GPU_DEVICE
readonly e01_binding_env=E01_BINDING_CONFIG_PATH
readonly e01_secret_env=E01_SECRET_ROOT
readonly other_runner_image_env=OTHER_RUNNER_IMAGE_REF
readonly other_gpu_env=OTHER_GPU_DEVICE
readonly other_binding_env=OTHER_BINDING_CONFIG_PATH
readonly other_secret_env=OTHER_SECRET_ROOT
readonly embedded_binding_env=EMBEDDED_FIXTURE_BINDING_CONFIG_PATH
readonly embedded_secret_env=EMBEDDED_FIXTURE_SECRET_ROOT
readonly cpu_variables=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nE01_RUNNER_IMAGE_REF true\nIMAGE_PLATFORM true\n'
readonly cuda_variables=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nE01_GPU_DEVICE true\nE01_RUNNER_IMAGE_REF true\nIMAGE_PLATFORM true\n'
readonly two_implementation_variables=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nE01_RUNNER_IMAGE_REF true\nOTHER_GPU_DEVICE true\nOTHER_RUNNER_IMAGE_REF true\nIMAGE_PLATFORM true\n'
readonly provider_echo_names="PROVIDER_IMAGE_REF $e01_runner_image_env \
PROVIDER_DEPLOYMENT $e01_gpu_env \
PROVIDER_CONFIG_PATH $e01_binding_env PROVIDER_SIGNING_CREDENTIAL_PATH \
$e01_secret_env"
readonly two_implementation_echo_names="$e01_runner_image_env \
$other_runner_image_env $e01_gpu_env $other_gpu_env $e01_binding_env \
$other_binding_env $e01_secret_env $other_secret_env"
readonly mixed_implementation_echo_names="$e01_runner_image_env \
$e01_gpu_env $e01_binding_env $embedded_binding_env $e01_secret_env \
$embedded_secret_env"

run_named_deployment_action() {
    local action=$1 stdout=$2 stderr=$3
    shift 3
    set +e
    env \
        PATH="$test_tools:$PATH" IMAGE_PLATFORM=linux/amd64 \
        DEPLOYMENT_INPUT=test DEPLOYMENT_INPUT_ORIGIN='command line' \
        DOCKER_HOST="unix://$work/fake-docker.sock" \
        MAGNET_DOCKER_ENDPOINT="unix://$work/fake-docker.sock" \
        XDG_RUNTIME_DIR="$work/runtime" \
        RUNNER_INPUT_ORIGIN=undefined TARGET_INPUT_ORIGIN=undefined \
        GPU_DEVICE_INPUT_ORIGIN=undefined \
        PROVIDER_LOCALHOST=0 "$@" \
        "$fixture/scripts/provider-deployment.sh" "$action" \
        > "$stdout" 2> "$stderr"
    deployment_action_status=$?
    set -e
}

run_deployment_config() {
    local preview_revision preview_product preview_id
    preview_revision="$(git -C "$fixture" rev-parse HEAD)"
    preview_product="$(python3 -B -P "$fixture/scripts/toml-to-bash.py" string "$fixture/config/deployments/test/deployment.toml" product_id)" || preview_product=default
    preview_id="$(input_id "$preview_revision" provider "$preview_product" 2>/dev/null)" || preview_id=$provider_id
    : > "$docker_log"
    : > "$config_stdout"
    : > "$config_stderr"
    run_named_deployment_action config "$config_stdout" "$config_stderr" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$preview_id" FAKE_DOCKER_IMAGE_REVISION="$preview_revision" \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$provider_echo_names" \
        "$@"
    config_status=$deployment_action_status
}

# A preview resolves the provider image, freezes selected inputs and removes its private staging.
write_fixture unrelated.txt $'dirty preview\n'
run_deployment_config
mapfile -t config_commands < <(sed -n '/^compose .* config/p' "$docker_log")
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    ${#config_commands[@]} -eq 2 && \
    "${config_commands[0]}" == \
        *"-f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml config --variables"* && \
    "${config_commands[1]}" == \
        *"-p magnet-deploy-provider-test --project-directory $fixture -f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml -f $fixture/compose/provider.yml -f $fixture/models/e_01_jvae_nmrexp/provider/provider.compose.yml -f $fixture/compose/provider-deployment.yml -f "*"/config/delivery.compose.json config"* && \
    "$(<"$config_stdout")" == *"PROVIDER_IMAGE_REF=sha256:0000000000000000000000000000000000000000000000000000000000000001"* && \
    "$(<"$config_stdout")" == *"$e01_runner_image_env=$runner_reference"* && \
    "$(<"$config_stdout")" == *"PROVIDER_DEPLOYMENT=test"* && \
    "$(<"$config_stdout")" == *"PROVIDER_CONFIG_PATH=$fixture/secrets/deployments/test/bundles/generation-"*"/config/provider.toml"* && \
    "$(<"$config_stdout")" == *"$e01_binding_env=$fixture/secrets/deployments/test/bundles/generation-"*"/config/implementations/e01.toml"* && \
    "$(<"$config_stdout")" == *"PROVIDER_SIGNING_CREDENTIAL_PATH=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/provider.signing.private.json"* && \
    "$(<"$config_stdout")" == *"$e01_secret_env=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/implementations/e01"* ]] ||
    fail "deployment config did not atomically project its exact committed inputs: $(<"$config_stderr")"
[[ -z "$(find "$fixture/secrets/deployments/test/bundles" -mindepth 1 -print -quit)" ]] ||
    fail 'successful preview retained its private input staging'
run_deployment_config FAKE_DOCKER_IDENTITY_RUN_STATUS=23
[[ "$config_status" == 2 && ! -s "$config_stdout" && \
    "$(<"$config_stderr")" == *'creation of probe magnet-deploy-provider-test-input-identity may still be pending'* && \
    "$(<"$config_stderr")" == *'Rerun the same provider deployment operation to reconcile it.'* ]] ||
    fail "ambiguous identity-probe failure was not preserved (status=$config_status; stderr=$(<"$config_stderr"))"
run_deployment_config FAKE_IDENTITY_RETIREMENT_STATUS=2
[[ "$config_status" == 2 && ! -s "$config_stdout" && \
    "$(<"$config_stderr")" == *'host process did not retire'* && \
    "$(<"$config_stderr")" == *'No deployment inputs were staged'* ]] ||
    fail 'unconfirmed identity-probe process retirement allowed input staging'
run_deployment_config FAKE_DELIVERY_MUTATE_DEFINITION=1
[[ "$config_status" == 0 && "$(<"$fixture/secrets/deployments/test/api.toml")" == 'definition = "changed"' ]] ||
    fail 'preview did not freeze the captured definition across source mutation'
assert_file_contains "$docker_log" "dst=/grants$fixture/selected-credential.json,readonly" \
    'freeze did not receive the exact selected credential grant'
assert_file_contains "$docker_log" "dst=/grants$fixture/selected-ca.crt,readonly" \
    'freeze did not receive the exact selected CA grant'
assert_file_excludes "$docker_log" '/unselected/' 'helper received an unselected trust input'
printf '%s\n' 'definition = "captured"' > "$fixture/secrets/deployments/test/api.toml"
chmod 0600 "$fixture/secrets/deployments/test/api.toml"

git -C "$fixture" restore -- unrelated.txt

run_deployment_config \
    RUNNER_INPUT_ORIGIN='command line' RUNNER_INPUT=other_runner
[[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
    "$(<"$config_stderr")" == *"RUNNER is not an input to repository operation 'config'"* ]] ||
    fail 'deployment config accepted a product-owned runner selector'

cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets-cuda.toml" \
    "$fixture/config/deployments/test/deployment.toml"
run_deployment_config FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cuda_variables"
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    "$(<"$config_stdout")" == *"$e01_runner_image_env=$cuda_reference"* && \
    "$(<"$config_stdout")" == \
        *"$e01_gpu_env=GPU-11111111-2222-3333-4444-555555555555"* ]] ||
    fail 'deployment config did not project the target-declared GPU input'
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets.toml" \
    "$fixture/config/deployments/test/deployment.toml"

run_deployment_config TARGET_INPUT_ORIGIN='command line'
[[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
    "$(<"$config_stderr")" == *"TARGET is not an input"* ]] ||
    fail 'deployment config accepted command-line target authority'

run_deployment_config GPU_DEVICE_INPUT_ORIGIN='command line'
[[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
    "$(<"$config_stderr")" == *"GPU_DEVICE is not an input"* ]] ||
    fail 'deployment config accepted command-line GPU authority'

run_deployment_config FAKE_DOCKER_COMPOSE_CONFIG_STATUS=7
[[ "$config_status" == 7 && ! -s "$config_stdout" ]] ||
    fail 'failed deployment config published a partial preview'

run_deployment_config FAKE_DOCKER_COMPOSE_VARIABLES_STATUS=7
[[ "$config_status" == 7 && ! -s "$config_stdout" ]] ||
    fail 'runner-input inspection failure lost deployment-preview context'

select_two_implementation_deployment() {
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/provider-deployment-two-implementations.toml" \
        "$fixture/products/default/provider-deployment.toml"
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets-two-implementations.toml" \
        "$fixture/config/deployments/test/deployment.toml"
}

select_mixed_deployment() {
    cp -- "$source_root/repository_checks/fixtures/provider-products/mixed.toml" \
        "$fixture/products/default/provider-deployment.toml"
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets.toml" \
        "$fixture/config/deployments/test/deployment.toml"
}

select_runnerless_deployment() {
    # This fixture switches both the default and explicitly named product to
    # a runnerless declaration; unrelated products remain independent.
    cp -- "$source_root/repository_checks/fixtures/provider-products/runnerless.toml" \
        "$fixture/products/default/provider-deployment.toml"
    mkdir -p "$fixture/products/runnerless_fixture/provider"
    cp -- "$source_root/repository_checks/fixtures/provider-products/runnerless.toml" \
        "$fixture/products/runnerless_fixture/provider-deployment.toml"
    cp -- "$fixture/products/default/provider/product.py" \
        "$fixture/products/default/provider/pyproject.toml" \
        "$fixture/products/runnerless_fixture/provider/"
    write_fixture products/runnerless_fixture/provider/image-inputs.txt \
        $'products/runnerless_fixture/provider/product.py\nproducts/runnerless_fixture/provider/pyproject.toml\n'
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets-runnerless.toml" \
        "$fixture/config/deployments/test/deployment.toml"
}

select_two_implementation_deployment
duplicate_manifest_cases=(
    $'implementation_ref = "e01"\nrunner_ref = "other_runner"\n'
    'repeats implementation ref: e01'
    $'implementation_ref = "other"\nrunner_ref = "test_runner"\n'
    'repeats runner ref: test_runner'
)
for ((case_index = 0; case_index < ${#duplicate_manifest_cases[@]}; case_index += 2)); do
    write_fixture models/other/provider/deployment.toml \
        "${duplicate_manifest_cases[case_index]}"
    run_deployment_config
    [[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
        "$(<"$config_stderr")" == *"${duplicate_manifest_cases[case_index + 1]}"* ]] ||
        fail 'provider product accepted duplicate implementation authority'
done
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/implementation-deployment-other.toml" \
    "$fixture/models/other/provider/deployment.toml"

two_implementation_revision=$(commit_fixture 'select two fixture implementations')
two_provider_id=$(input_id "$two_implementation_revision" provider)
mkdir "$work/provider-two-implementations"
"$fixture/scripts/image-build-inputs.sh" materialize provider \
    "$two_implementation_revision" linux/amd64 \
    "$work/provider-two-implementations" >/dev/null
[[ "$two_provider_id" != "$provider_id" ]] ||
    fail 'selecting another implementation did not alter provider inputs'
list_context_paths "$work/provider-two-implementations" "$work/provider-two-paths"
comm -13 "$work/provider-singleton-paths" "$work/provider-two-paths" \
    > "$work/provider-added-paths"
comm -23 "$work/provider-singleton-paths" "$work/provider-two-paths" \
    > "$work/provider-removed-paths"
printf '%s\n' \
    models/other/provider/binding.py \
    models/other/provider/deployment.toml \
    models/other/pyproject.toml > "$work/expected-paths"
[[ ! -s "$work/provider-removed-paths" ]] && \
    diff -u "$work/expected-paths" "$work/provider-added-paths" ||
    fail 'provider context omitted a selected implementation closure'
two_e01_id=$(input_id "$two_implementation_revision" runner test_runner cpu)
two_e01_reference="$(
    "$fixture/scripts/local-image-reference.sh" \
        runner "$two_e01_id" test_runner cpu
)"
other_id=$(input_id "$two_implementation_revision" runner other_runner edge)
other_reference="$(
    "$fixture/scripts/local-image-reference.sh" \
        runner "$other_id" other_runner edge
)"

run_deployment_config \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$two_implementation_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$two_implementation_echo_names"
mapfile -t config_commands < <(sed -n '/^compose .* config/p' "$docker_log")
two_config_output="$(<"$config_stdout")"
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    ${#config_commands[@]} -eq 3 && \
    "${config_commands[0]}" == *"models/test_runner/runner/targets/cpu/serve.compose.yml config --variables"* && \
    "${config_commands[1]}" == *"models/other_runner/runner/targets/edge/serve.compose.yml config --variables"* && \
    "${config_commands[2]}" == \
        *"-f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml -f $fixture/models/other_runner/runner/serve.compose.yml -f $fixture/models/other_runner/runner/targets/edge/serve.compose.yml -f $fixture/compose/provider.yml -f $fixture/models/e_01_jvae_nmrexp/provider/provider.compose.yml -f $fixture/models/other/provider/provider.compose.yml -f $fixture/compose/provider-deployment.yml -f "*"/config/delivery.compose.json config"* && \
    "$two_config_output" == *"$e01_runner_image_env=$two_e01_reference"* && \
    "$two_config_output" == *"$other_runner_image_env=$other_reference"* && \
    "$two_config_output" == *"$e01_gpu_env="$'\n'* && \
    "$two_config_output" == *"$other_gpu_env=GPU-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"* && \
    "$two_config_output" == *"$other_binding_env=$fixture/secrets/deployments/test/bundles/generation-"*"/config/implementations/other.toml"* && \
    "$two_config_output" == *"$other_secret_env=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/implementations/other"* ]] ||
    fail 'deployment config did not render every implementation in product order'

select_mixed_deployment
mixed_revision=$(commit_fixture 'select mixed runner-backed and embedded fixture implementations')
mixed_provider_id=$(input_id "$mixed_revision" provider)
mkdir "$work/provider-mixed"
"$fixture/scripts/image-build-inputs.sh" materialize provider \
    "$mixed_revision" linux/amd64 "$work/provider-mixed" >/dev/null
list_context_paths "$work/provider-mixed" "$work/provider-mixed-paths"
comm -13 "$work/provider-singleton-paths" "$work/provider-mixed-paths" \
    > "$work/provider-added-paths"
comm -23 "$work/provider-singleton-paths" "$work/provider-mixed-paths" \
    > "$work/provider-removed-paths"
printf '%s\n' \
    models/embedded_fixture/provider/deployment.toml \
    models/embedded_fixture/provider/embedded_fixture.toml.example \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/about/hello.md \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/analysis_failure_policy.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/analysis_failure_policy.toml \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/binding.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/binding_config_v1.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/identity.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/runtime_owner.py \
    models/embedded_fixture/provider/provider.compose.yml \
    models/embedded_fixture/pyproject.toml > "$work/expected-paths"
[[ "$mixed_provider_id" != "$provider_id" && \
    ! -s "$work/provider-removed-paths" ]] && \
    diff -u "$work/expected-paths" "$work/provider-added-paths" ||
    fail 'provider context omitted the runnerless implementation closure'

run_deployment_config \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names"
mapfile -t config_commands < <(sed -n '/^compose .* config/p' "$docker_log")
mixed_config_output="$(<"$config_stdout")"
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    ${#config_commands[@]} -eq 2 && \
    "${config_commands[0]}" == *"models/test_runner/runner/targets/cpu/serve.compose.yml config --variables"* && \
    "${config_commands[1]}" == \
        *"-f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml -f $fixture/compose/provider.yml -f $fixture/models/e_01_jvae_nmrexp/provider/provider.compose.yml -f $fixture/models/embedded_fixture/provider/provider.compose.yml -f $fixture/compose/provider-deployment.yml -f "*"/config/delivery.compose.json config"* && \
    "$mixed_config_output" == *"$e01_runner_image_env=$two_e01_reference"* && \
    "$mixed_config_output" == *"$embedded_binding_env=$fixture/secrets/deployments/test/bundles/generation-"*"/config/implementations/embedded_fixture.toml"* && \
    "$mixed_config_output" == *"$embedded_secret_env=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/implementations/embedded_fixture"* && \
    "$mixed_config_output" != *'EMBEDDED_FIXTURE_RUNNER_IMAGE_REF'* && \
    "$mixed_config_output" != *'EMBEDDED_FIXTURE_GPU_DEVICE'* ]] ||
    fail 'mixed deployment did not render the runnerless provider contribution without runner inputs'

write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations.embedded_fixture]\ntarget = []\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'implementation without a runner requirement: embedded_fixture'* ]] ||
    fail 'deployment targets accepted a runnerless implementation'

write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations.foreign]\ntarget = []\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'foreign implementation: foreign'* ]] ||
    fail 'deployment targets interpreted a foreign implementation body'

write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations]\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'do not match the runner-backed provider implementations'* ]] ||
    fail 'deployment targets accepted a missing runner-backed implementation'

select_runnerless_deployment
commit_fixture 'capture runnerless preview product' >/dev/null
write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "runnerless_fixture"\n\n[implementations.""]\ntarget = "cpu"\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'keys cannot represent empty table keys'* ]] ||
    fail 'runnerless deployment targets accepted an empty implementation key'

cp -- "$source_root/repository_checks/fixtures/image-build-inputs/provider-deployment.toml" \
    "$fixture/products/default/provider-deployment.toml"
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets.toml" \
    "$fixture/config/deployments/test/deployment.toml"
commit_fixture 'restore singleton deployment fixture' >/dev/null

provider_image_id="sha256:$(printf '1%.0s' {1..64})"
runner_image_id="sha256:$(printf '2%.0s' {1..64})"
cp -- "$source_root/repository_checks/fixtures/fake-image-identity-resolver.sh" \
    "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
commit_fixture 'install deployment-up image fixture' >/dev/null
readonly up_stdout="$work/deployment-up.stdout"
readonly up_stderr="$work/deployment-up.stderr"
readonly runner_container_id="$(printf 'a%.0s' {1..64})"
readonly provider_container_id="$(printf 'b%.0s' {1..64})"
readonly retired_runner_container_id="$(printf 'd%.0s' {1..64})"
readonly singleton_runner_images="test_runner=$runner_image_id"
readonly singleton_running_containers=$'runner-e01='"$runner_container_id"$'\nprovider='"$provider_container_id"
readonly singleton_container_images="$runner_container_id=$runner_image_id
$provider_container_id=$provider_image_id"
readonly owned_retired_topology=$'provider\tFalse\t'"$provider_container_id"$'\t'"$fixture"$'\ttest\nrunner\tFalse\t'"$retired_runner_container_id"$'\t'"$fixture"$'\ttest'
readonly malformed_owned_topology=$'runner/[old]\tFalse\t'"$retired_runner_container_id"$'\t'"$fixture"$'\ttest'
run_deployment_up() {
    : > "$docker_log"
    run_named_deployment_action up "$up_stdout" "$up_stderr" \
        XDG_RUNTIME_DIR="$work/runtime" \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_ROUTE_CHECKOUT="$fixture" \
        FAKE_VOLUME_SELECTED_PATH="$work/route-project" \
        FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
        FAKE_RUNNER_IMAGE_IDS="$singleton_runner_images" \
        FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$provider_contract_inventory" \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$provider_echo_names" \
        FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\nrunner-e01\n' \
        FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\nrunner-session-e01\n' \
        FAKE_DOCKER_RUNNING_CONTAINERS="$singleton_running_containers" \
        FAKE_DOCKER_CONTAINER_IMAGES="$singleton_container_images" "$@"
    up_status=$deployment_action_status
}

run_deployment_up FAKE_INITIAL_NAMESPACE_STATUS=1
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'Cannot determine provider identity probe identities'* && \
    "$(<"$up_stderr")" == *'before the identity probe was created'* && \
    "$(<"$up_stderr")" == *'No deployment inputs were staged.'* ]] ||
    fail 'an unqualified map-reader namespace created or admitted a provider identity probe'
assert_file_excludes "$docker_log" 'run --detach' \
    'an unqualified map-reader namespace created an identity probe'

run_deployment_up FAKE_DELIVERY_FREEZE_STATUS=7
[[ "$up_status" == 7 && ! -s "$up_stdout" && \
    "$(<"$up_stderr")" == *'selected provider inputs could not be frozen'* ]] ||
    fail 'failed input freezing did not preserve its refusal before replacement'
assert_file_excludes "$docker_log" ' stop provider' \
    'failed input freezing stopped the incumbent provider'
assert_file_excludes "$docker_log" ' up -d ' \
    'failed input freezing started deployment services'
[[ -z "$(find "$fixture/secrets/deployments/test/bundles" -mindepth 1 -print -quit)" ]] ||
    fail 'a retired failed freezer left unpublished inputs'

for missing_shared_volume in fixture-proxy-socket fixture-outbox-socket; do
    run_deployment_up FAKE_SHARED_VOLUME_MISSING="$missing_shared_volume"
    [[ "$up_status" != 0 && "$(<"$up_stderr")" == *'selected shared volume is unavailable'* ]] ||
        fail 'a missing shared socket volume did not refuse provider replacement'
    assert_file_excludes "$docker_log" ' run --name ' \
        'a missing shared socket volume started a one-off validator'
    assert_file_excludes "$docker_log" ' stop --timeout -1 provider' \
        'a missing shared socket volume stopped the incumbent'
done

for missing_shared_volume in fixture-proxy-socket fixture-outbox-socket; do
    run_deployment_up FAKE_SHARED_VOLUME_DISAPPEARS="$missing_shared_volume"
    [[ "$up_status" != 0 && "$(<"$up_stderr")" == *'selected shared volume is unavailable'* ]] ||
        fail 'a shared socket volume lost after startup validation did not refuse the signed read'
    assert_file_contains "$docker_log" ' validate-startup ' 'the disappearing-volume witness did not reach startup validation'
    assert_file_excludes "$docker_log" ' check-api ' 'a missing shared socket volume reached the signed read'
    assert_file_excludes "$docker_log" 'stop --timeout -1 provider' 'a missing shared socket volume stopped the incumbent'
    assert_file_excludes "$docker_log" 'volume create' 'provider validation created a shared volume'
    find "$fixture/secrets/deployments/test/bundles" -mindepth 1 -maxdepth 1 -type d -name 'generation-*' \
        -exec chmod -R u+w {} \; -exec rm -rf {} \;
done

run_deployment_up \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\n'
[[ "$up_status" != 0 && \
    "$(<"$up_stderr")" == *'runner-session-e01 volume'* ]] ||
    fail 'Cannot prove incomplete-runner-topology rejection: the fixture did not return its owning diagnostic.' \
        "$(<"$up_stderr")"
assert_file_excludes "$docker_log" ' run --name ' \
    'topology rejection started the provider validator'
assert_file_excludes "$docker_log" ' stop provider' \
    'topology rejection stopped the incumbent provider'

run_deployment_up \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'runner-session-e01\n'
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'provider-lifetime volume'* ]] ||
    fail 'provider replacement accepted a topology without its shared supervisor lifetime volume'
assert_file_excludes "$docker_log" ' run --name ' \
    'missing lifetime volume reached provider startup validation'
assert_file_excludes "$docker_log" ' stop --timeout ' \
    'missing lifetime volume stopped the incumbent provider'

for lifetime_record in \
    $'magnet-deploy-provider-test_provider-lifetime\tforeign-project\tprovider-lifetime\ttest' \
    $'magnet-deploy-provider-test_provider-lifetime\tmagnet-deploy-provider-test\tforeign-volume\ttest' \
    $'magnet-deploy-provider-test_provider-lifetime\tmagnet-deploy-provider-test\tprovider-lifetime\tforeign-deployment'; do
    run_deployment_up FAKE_DOCKER_VOLUME_OUTPUT="$lifetime_record"
    [[ "$up_status" == 2 && \
        "$(<"$up_stderr")" == *'provider-lifetime is not owned by this deployment'* ]] ||
        fail 'provider replacement accepted a lifetime volume with foreign ownership facts'
    assert_file_excludes "$docker_log" ' run --name ' \
        'foreign lifetime-volume ownership reached provider startup validation'
    assert_file_excludes "$docker_log" ' stop --timeout ' \
        'foreign lifetime-volume ownership stopped the incumbent provider'
done

run_deployment_up FAKE_DOCKER_PS_OUTPUT="$malformed_owned_topology"
[[ "$up_status" != 0 && "$(<"$up_stderr")" == *'malformed'* ]] ||
    fail 'provider replacement accepted a malformed owned service identity'
assert_file_excludes "$docker_log" ' stop provider' \
    'malformed service ownership stopped the incumbent provider'

run_deployment_up \
    FAKE_DOCKER_VOLUME_OUTPUT=$'magnet-deploy-provider-test_provider-lifetime\tmagnet-deploy-provider-test\tprovider-lifetime\ttest' \
    FAKE_DOCKER_COMPOSE_RUN_STATUS=7 \
    FAKE_DOCKER_COMPOSE_RUN_MUTATE_PATH="$fixture/config/deployments/test/provider.toml"
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 7 ]] || fail \
    "provider startup-validation fixture returned $up_status: $(<"$up_stderr")" \
    "fixture status: $(git -C "$fixture" status --short)"
[[ ! -s "$up_stdout" ]] ||
    fail 'provider startup-validation failure wrote stdout'
[[ ${#input_bundles[@]} -eq 1 ]] ||
    fail 'provider replacement did not retain exactly one input generation'
readonly input_bundle=${input_bundles[0]}
assert_file_equals "$input_bundle/config/provider.toml" 'config = 1' \
    'frozen provider config changed after the live config was edited'
assert_file_equals "$input_bundle/secrets/provider.signing.private.json" \
    '{"fixture": true}' 'frozen signing credential changed'
assert_file_equals "$input_bundle/config/implementations/e01.toml" 'e01 = 1' \
    'frozen implementation binding document changed'
assert_file_equals "$input_bundle/config/server-a-ca.crt" 'fixture CA' \
    'frozen selected CA certificate changed'
[[ -f "$input_bundle/secrets/implementations/e01/openai-chat-completions.d/.keep" ]] ||
    fail 'frozen implementation input omitted a directory entry'
assert_file_contains "$input_bundle/compose.yml" "$input_bundle" \
    'frozen Compose does not mount the retained input generation'
assert_file_excludes "$input_bundle/compose.yml" \
    "$fixture/config/deployments/test" \
    'frozen Compose still mounts live provider configuration'
assert_file_excludes "$input_bundle/compose.yml" \
    "$fixture/selected-credential.json" \
    'frozen Compose still mounts the live selected credential'
assert_file_excludes "$input_bundle/compose.yml" \
    "$fixture/secrets/deployments/test/implementations/e01" \
    'frozen Compose still mounts the live implementation input'
assert_file_excludes "$input_bundle/compose.yml" "$fixture/selected-ca.crt" \
    'frozen Compose still mounts the live selected CA certificate'
assert_file_contains "$up_stderr" 'startup validation' \
    'provider validation failure lost its operation context'
assert_file_contains "$up_stderr" 'input bundle retained' \
    'provider validation failure did not report retained inputs'
[[ -z "$(find "$input_bundle/config/provider.toml" \
    "$input_bundle/config/implementations" "$input_bundle/config/server-a-ca.crt" \
    "$input_bundle/secrets" -type f -perm /u+w -print -quit)" && \
    -z "$(find "$input_bundle" -type d -perm /u+w -print -quit)" ]] ||
    fail 'published runtime inputs or directories remain owner-writable'
[[ "$(stat -Lc '%a' -- "$input_bundle/config/deployment.toml")" == 600 && \
    "$(stat -Lc '%a' -- "$input_bundle/compose.yml")" == 400 && \
    "$(stat -Lc '%a' -- "$input_bundle/validation-route.compose.yml")" == 400 ]] ||
    fail 'published host-only deployment snapshots have unexpected permissions'

readonly stale_stage="$fixture/secrets/deployments/test/bundles/.staging.stale"
readonly external_sentinel="$work/external-input-sentinel"
printf 'unchanged\n' > "$external_sentinel"
chmod 0400 "$external_sentinel"
ln -s "$external_sentinel" "$stale_stage"
run_deployment_up \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" ]] ||
    fail "provider replacement did not reach healthy readiness: $(<"$up_stderr")"
assert_file_contains "$docker_log" 'volume inspect --format {{.Name}} fixture-proxy-socket' \
    'provider replacement did not inspect the shared proxy volume'
assert_file_contains "$docker_log" 'volume inspect --format {{.Name}} fixture-outbox-socket' \
    'provider replacement did not inspect the shared outbox volume'
assert_file_excludes "$docker_log" 'up -d --wait --wait-timeout 120 --no-build --pull never api' \
    'provider replacement started a private API proxy'
assert_file_contains "$docker_log" 'validation-route.compose.yml' \
    'signed validation did not use its isolated frozen route snapshot'
validation_start_line=$(first_file_line "$docker_log" 'volume inspect --format {{.Name}} fixture-proxy-socket')
validation_read_line=$(first_file_line "$docker_log" 'check-api /run/config/magnet-provider/provider.toml')
validation_cleanup_line=$(awk -v start="$validation_read_line" 'NR > start && /validation-route[.]compose[.]yml down --volumes --remove-orphans/ {print NR; exit}' "$docker_log")
provider_stop_line=$(first_file_line "$docker_log" 'stop --timeout -1 provider')
[[ -n "$validation_cleanup_line" ]] && (( validation_start_line < validation_read_line && validation_read_line < validation_cleanup_line && validation_cleanup_line < provider_stop_line )) ||
    fail 'shared-volume inspection and validation cleanup did not surround the signed read before incumbent stop'
[[ ${#input_bundles[@]} -eq 1 && ! -e "$input_bundle" && \
    ! -e "$stale_stage" && "$(stat -Lc '%a' "$external_sentinel")" == 400 && \
    "$(<"$external_sentinel")" == unchanged ]] ||
    fail 'healthy provider replacement retained superseded input generations'
assert_file_contains "$up_stdout" "inputs=${input_bundles[0]}" \
    'provider readiness did not identify its retained input generation'
route_container_id=$(printf 'd%.0s' {1..64})
route_status_row=$'service=api\toneoff=False\tdeployment=test\tid='"$route_container_id"$'\timage=fixture\tinputs=\trevision=\ttarget=\tstate=running\tstatus=healthy\tcheckout='"$fixture"
status_old_bundle="$fixture/secrets/deployments/test/bundles/generation-status"
mkdir "$status_old_bundle"
printf 'retained historical API composition\n' > "$status_old_bundle/compose.yml"
route_receipt=$'magnet-deploy-provider-test\tproxy\tfixture\ttest\t'"$status_old_bundle/compose.yml"$'\t'"$provider_image_id"
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="$route_status_row" FAKE_ROUTE_INSPECTION="$route_receipt"
[[ "$deployment_action_status" == 0 && "$(<"$up_stdout")" == *'service=api'* ]] ||
    fail "provider status did not recognize the route in its retained frozen plan: $(<"$up_stderr")"
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="$route_status_row" \
    FAKE_ROUTE_INSPECTION="${route_receipt/$'\tfixture\t'/$'\tforeign\t'}"
[[ "$deployment_action_status" != 0 ]] ||
    fail 'provider status accepted a route container with a foreign binding receipt'
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="${route_status_row/service=api/service=unapproved-name}" \
    FAKE_ROUTE_INSPECTION="$route_receipt" FAKE_ROUTE_SERVICE_NAME=unapproved-name
[[ "$deployment_action_status" != 0 ]] ||
    fail 'provider status accepted a route outside the SDK stable service names'
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="$route_status_row" FAKE_ROUTE_INSPECTION="$route_receipt" \
    FAKE_ROUTE_BAD_DEPENDENCY=1
[[ "$deployment_action_status" != 0 ]] ||
    fail 'provider status accepted a historical API route without its completed initializer'
rm -rf "$status_old_bundle"
provider_stop_line=$(first_file_line "$docker_log" 'stop --timeout -1 provider')
runner_reconciliation_line=$(first_file_line "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-e01')
(( provider_stop_line < runner_reconciliation_line )) ||
    fail 'obsolete owned services were not retired after the provider stopped'

readonly retired_api_bundle="$fixture/secrets/deployments/test/bundles/generation-retire"
readonly retired_api_volume=magnet-deploy-provider-test-route-old
readonly retired_api_receipt="$work/retired-api-volume"
mkdir "$retired_api_bundle"
printf 'retained old composition\n' > "$retired_api_bundle/compose.yml"
run_deployment_up \
    FAKE_OLD_API_VOLUME="$retired_api_volume" \
    FAKE_OLD_API_REMOVED="$retired_api_receipt" \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
[[ "$up_status" == 0 && -f "$retired_api_receipt" && ! -e "$retired_api_bundle" ]] ||
    fail 'provider replacement did not retire the unused old API volume before pruning its frozen inputs'
assert_file_excludes "$docker_log" 'volume rm fixture-proxy-socket' \
    'old API retirement attempted to remove the shared proxy socket'
assert_file_excludes "$docker_log" 'volume rm fixture-outbox-socket' \
    'old API retirement attempted to remove the shared outbox socket'

rm -f "$retired_api_receipt"
mkdir "$retired_api_bundle"
printf 'retained old composition\n' > "$retired_api_bundle/compose.yml"
run_deployment_up \
    FAKE_OLD_API_VOLUME=magnet-deploy-provider-test-route-fixture \
    FAKE_CURRENT_EXTERNAL_VOLUME=magnet-deploy-provider-test-route-fixture \
    FAKE_OLD_API_REMOVED="$retired_api_receipt" \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
[[ "$up_status" == 0 && ! -e "$retired_api_receipt" && ! -e "$retired_api_bundle" ]] ||
    fail 'provider replacement removed an API volume still used by the selected plan'

for retirement_failure in borrower foreign inspect replaced remove remove-after interrupt; do
    rm -f "$retired_api_receipt"
    mkdir "$retired_api_bundle"
    printf 'retained old composition\n' > "$retired_api_bundle/compose.yml"
    retirement_settings=()
    case "$retirement_failure" in
        borrower) retirement_settings+=(FAKE_OLD_API_BORROWER=1) ;;
        foreign) retirement_settings+=(FAKE_OLD_API_OWNER=foreign-project) ;;
        inspect) retirement_settings+=(FAKE_OLD_API_INSPECT_STATUS=7) ;;
        replaced)
            rm -f "$work/old-api-inspected"
            retirement_settings+=(FAKE_OLD_API_SWAP=1 FAKE_OLD_API_INSPECTED="$work/old-api-inspected")
            ;;
        remove) retirement_settings+=(FAKE_DOCKER_VOLUME_RM_STATUS=7) ;;
        remove-after) retirement_settings+=(FAKE_DOCKER_VOLUME_RM_STATUS=7 FAKE_OLD_API_REMOVE_AFTER=1) ;;
        interrupt) retirement_settings+=(FAKE_DOCKER_VOLUME_RM_STATUS=130 FAKE_OLD_API_REMOVE_AFTER=1) ;;
    esac
    run_deployment_up \
        FAKE_OLD_API_VOLUME="$retired_api_volume" \
        FAKE_OLD_API_REMOVED="$retired_api_receipt" \
        FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
        FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
        "${retirement_settings[@]}"
    [[ "$up_status" != 0 && -d "$retired_api_bundle" && \
        "$(<"$up_stderr")" == *'new provider may already be serving'* ]] ||
        fail "old API retirement did not retain ownership evidence after $retirement_failure"
    if [[ "$retirement_failure" == remove-after || "$retirement_failure" == interrupt ]]; then
        [[ -f "$retired_api_receipt" && "$(<"$up_stderr")" == *'may have been removed'* ]] ||
            fail 'old API retirement lost the uncertain removal effect'
        if [[ "$retirement_failure" == interrupt && "$up_status" != 130 ]]; then
            fail 'old API retirement lost the interrupted exit status'
        fi
    else
        [[ ! -f "$retired_api_receipt" ]] ||
            fail "old API retirement removed a volume after $retirement_failure"
    fi
    assert_file_excludes "$docker_log" 'volume rm fixture-proxy-socket' \
        'old API retirement attempted to remove the shared proxy socket'
    assert_file_excludes "$docker_log" 'volume rm fixture-outbox-socket' \
        'old API retirement attempted to remove the shared outbox socket'
    if [[ "$retirement_failure" == replaced ]]; then
        assert_file_contains "$up_stderr" 'changed during inspection' \
            'old API replacement lost its ownership-change diagnosis'
    fi
    rm -rf "$retired_api_bundle"
done

mkdir "$retired_api_bundle"
run_deployment_up \
    FAKE_OLD_API_VOLUME="$retired_api_volume" \
    FAKE_OLD_API_REMOVED="$retired_api_receipt" \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
[[ "$up_status" != 0 && -d "$retired_api_bundle" && \
    "$(<"$up_stderr")" == *'retained deployment plan is missing'* ]] ||
    fail 'old API retirement discarded a generation with missing ownership evidence'
rmdir "$retired_api_bundle"

for stop_status in 124 130 143; do
    run_deployment_up \
        FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
        FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
        FAKE_DOCKER_STOP_STATUS="$stop_status"
    [[ "$up_status" == "$stop_status" ]] ||
        fail 'unconfirmed provider stop lost its timeout or interruption status'
    assert_file_contains "$docker_log" 'stop --timeout -1 provider' \
        'provider replacement requested a finite force-kill timeout'
    if grep -F "compose -p magnet-deploy-provider-test --project-directory $fixture " "$docker_log" | grep -F ' up -d ' >/dev/null; then
        fail 'unconfirmed provider stop allowed production replacement containers to start'
    fi
    assert_file_contains "$up_stderr" 'may still be draining' \
        'unconfirmed provider stop omitted its retained-drain uncertainty'
done

run_deployment_up FAKE_DOCKER_COMPOSE_UP_STATUS=7
[[ "$up_status" == 7 && "$(<"$up_stderr")" == *'runner reconciliation did not complete'* ]] ||
    fail 'failed runner reconciliation lost its stopped-provider diagnosis'
assert_file_contains "$docker_log" ' check-api ' 'runner reconciliation preceded the signed candidate read'
assert_file_excludes "$docker_log" '--force-recreate provider' 'failed runner reconciliation started the provider'

run_deployment_up FAKE_DOCKER_DOWN_STATUS=7
[[ "$up_status" != 0 ]] || fail 'unconfirmed validation route cleanup allowed provider replacement'
assert_file_excludes "$docker_log" 'stop --timeout -1 provider' 'unconfirmed validation route cleanup stopped the incumbent'
[[ -n "$(find "$fixture/secrets/deployments/test/bundles" -name validation-route.compose.yml -print -quit)" ]] ||
    fail 'unconfirmed route cleanup discarded its retained generation'

run_deployment_up FAKE_VALIDATION_FOREIGN=1
[[ "$up_status" != 0 ]] || fail 'foreign validation-project container was accepted for cleanup'
assert_file_excludes "$docker_log" ' down --volumes --remove-orphans' 'foreign validation-project container reached removal'
assert_file_excludes "$docker_log" 'stop --timeout -1 provider' 'foreign validation-project container stopped the incumbent'

readonly orphan_generation="$fixture/secrets/deployments/test/bundles/generation-orphan"
mkdir "$orphan_generation"
for orphan_case in borrower inspection; do
    if [[ "$orphan_case" == borrower ]]; then
        run_deployment_up FAKE_VALIDATION_ORPHAN=1
    else
        run_deployment_up FAKE_VALIDATION_INSPECTION_STATUS=7
    fi
    [[ "$up_status" != 0 && -d "$orphan_generation" ]] ||
        fail "missing validation snapshot with $orphan_case was not retained"
    assert_file_excludes "$docker_log" 'stop --timeout -1 provider' \
        "missing validation snapshot with $orphan_case stopped the incumbent"
done
rmdir "$orphan_generation"

for stopped_record in $'running\t0\tfalse' $'exited\t137\tfalse' $'exited\t0\ttrue'; do
    run_deployment_up \
        FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
        FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
        FAKE_DOCKER_STOPPED_STATE_OUTPUT="$stopped_record"
    [[ "$up_status" != 0 ]] || fail 'unproved provider drain allowed replacement'
    if grep -F "compose -p magnet-deploy-provider-test --project-directory $fixture " "$docker_log" | grep -F ' up -d ' >/dev/null; then
        fail 'unproved provider drain allowed production runner reconciliation or replacement'
    fi
done

run_deployment_up \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
    FAKE_IMAGE_RETIRE_STATUS=7
[[ "$up_status" == 0 ]] || fail 'image-retirement failure changed successful deployment status'
assert_file_contains "$up_stdout" 'Provider deployment ready:' 'retirement failure lost successful readiness evidence'
assert_file_contains "$up_stderr" 'Provider deployment is ready' 'retirement failure claimed the deployment failed'
assert_file_contains "$up_stderr" 'packages/images/retire' 'retirement failure omitted its separate recovery command'

select_two_implementation_deployment
commit_fixture 'exercise two-implementation replacement' >/dev/null
other_runner_image_id="sha256:$(printf '3%.0s' {1..64})"
other_container_id="$(printf 'c%.0s' {1..64})"
two_runner_images="test_runner=$runner_image_id
other_runner=$other_runner_image_id"
two_running_containers="runner-e01=$runner_container_id
runner-other=$other_container_id
provider=$provider_container_id"
two_container_images="$runner_container_id=$runner_image_id
$other_container_id=$other_runner_image_id
$provider_container_id=$provider_image_id"
two_provider_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},{"implementation_ref":"other","runner_contract_id":"fixture.other-runner.v1","runner_ref":"other_runner"}],"product_id":"default"}'
run_deployment_up \
    FAKE_RUNNER_IMAGE_IDS="$two_runner_images" \
    FAKE_DOCKER_RUNNING_CONTAINERS="$two_running_containers" \
    FAKE_DOCKER_CONTAINER_IMAGES="$two_container_images" \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$two_provider_inventory" \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$two_implementation_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$two_implementation_echo_names" \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\nrunner-e01\nrunner-other\n' \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\nrunner-session-e01\nrunner-session-other\n' \
    FAKE_DOCKER_COMPOSE_CONFIG_MUTATE_PATH="$fixture/config/deployments/test/deployment.toml"
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" && \
    "$(<"$up_stdout")" == *'runners=2'* && ${#input_bundles[@]} -eq 1 && \
    -f "${input_bundles[0]}/config/deployment.toml" && \
    -f "${input_bundles[0]}/config/implementations/other.toml" && \
    -f "${input_bundles[0]}/secrets/implementations/other/batch-credentials.d/.keep" ]] ||
    fail "two-implementation replacement did not retain its complete product inputs: $(<"$up_stderr")"
assert_file_contains "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-e01 runner-other' \
    "provider replacement did not reconcile runners in product order: $(<"$docker_log")"
assert_file_contains "${input_bundles[0]}/compose.yml" \
    "$e01_runner_image_env=$runner_image_id" \
    'frozen composition omitted the exact E01 runner image'
assert_file_contains "${input_bundles[0]}/compose.yml" \
    "$other_runner_image_env=$other_runner_image_id" \
    'frozen composition omitted the exact other runner image'
e01_ps_line=$(first_file_line "$docker_log" \
    'ps -q --no-trunc --status running runner-e01')
e01_inspect_line=$(first_file_line "$docker_log" \
    "inspect --format {{.Image}} $runner_container_id")
other_ps_line=$(first_file_line "$docker_log" \
    'ps -q --no-trunc --status running runner-other')
other_inspect_line=$(first_file_line "$docker_log" \
    "inspect --format {{.Image}} $other_container_id")
provider_up_line=$(first_file_line "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never --force-recreate provider')
(( e01_ps_line < e01_inspect_line && \
    e01_inspect_line < other_ps_line && \
    other_ps_line < other_inspect_line && \
    other_inspect_line < provider_up_line )) ||
    fail 'provider replacement did not verify every runner before provider startup'
retirement_line=$(first_file_line "$docker_log" image-retirement-after-up)
(( provider_up_line < retirement_line )) || fail 'image retirement ran before provider startup completed'
assert_file_excludes "${input_bundles[0]}/config/deployment.toml" \
    'concurrent composition drift' \
    'frozen target selection changed with the live deployment document'

select_mixed_deployment
embedded_record='{"implementation_ref":"embedded_fixture"}'
mixed_provider_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},'"$embedded_record"'],"product_id":"default"}'
mixed_runner_backed_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},{"implementation_ref":"embedded_fixture","runner_contract_id":"fixture.other-runner.v1","runner_ref":"other_runner"}],"product_id":"default"}'
write_fixture models/embedded_fixture/provider/deployment.toml \
    $'implementation_ref = "embedded_fixture"\nrunner_ref = "other_runner"\n'
commit_fixture 'make only the host embedded fixture runner-backed' >/dev/null
run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory"
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'contract inventory does not match'* ]] ||
    fail 'host-only runner requirement was not rejected by product inventory reconciliation'
assert_file_excludes "$docker_log" ' run --name ' \
    'contract-inventory mismatch reached provider startup validation'

cp -- "$source_root/models/embedded_fixture/provider/deployment.toml" \
    "$fixture/models/embedded_fixture/provider/deployment.toml"
commit_fixture 'make the host embedded fixture runnerless again' >/dev/null
run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_runner_backed_inventory"
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'contract inventory does not match'* ]] ||
    fail 'installed-product-only runner requirement was not rejected by host inventory reconciliation'

run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names" \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\nrunner-e01\nrunner-embedded_fixture\n'
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'invented runner-embedded_fixture service'* ]] ||
    fail 'mixed deployment accepted an invented runnerless service'
assert_file_excludes "$docker_log" ' run --name ' \
    'invented runnerless service reached provider startup validation'

run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names" \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\nrunner-session-e01\nrunner-session-embedded_fixture\n'
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'invented runner-session-embedded_fixture volume'* ]] ||
    fail 'mixed deployment accepted an invented runnerless volume'
assert_file_excludes "$docker_log" ' run --name ' \
    'invented runnerless volume reached provider startup validation'

run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" && \
    "$(<"$up_stdout")" == *'runners=1'* && ${#input_bundles[@]} -eq 1 && \
    -f "${input_bundles[0]}/config/implementations/embedded_fixture.toml" && \
    -d "${input_bundles[0]}/secrets/implementations/embedded_fixture" ]] ||
    fail "mixed replacement did not retain runnerless provider inputs: $(<"$up_stderr")"
assert_file_contains "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-e01' \
    'mixed replacement did not reconcile its one declared runner'
assert_file_excludes "$docker_log" \
    'runner-embedded_fixture' \
    'mixed replacement reconciled its runnerless implementation'
assert_file_excludes "${input_bundles[0]}/compose.yml" \
    'EMBEDDED_FIXTURE_RUNNER_IMAGE_REF' \
    'mixed frozen composition invented a runner image input'

select_runnerless_deployment
: > "$work/runnerless-runner-check.log"
FAKE_RUNNER_CHECK_LOG="$work/runnerless-runner-check.log" \
    "$fixture/scripts/check-product-runner-inputs.sh" --product runnerless_fixture
[[ ! -s "$work/runnerless-runner-check.log" ]] ||
    fail 'product runner-input check invoked a runner for a runnerless implementation'
commit_fixture 'exercise provider-only replacement' >/dev/null
# A newly declared product is admitted by its manifest, not a code-maintained
# list of products. Deliberately withhold the wheelhouse after admission so the
# check can prove no source capture or Docker effect began.
run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=runnerless_fixture \
    WHEELHOUSE_INPUT_ORIGIN=undefined WHEELHOUSE_INPUT=''
[[ "$build_status" == 2 && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'WHEELHOUSE must be set on the make command line'* ]] ||
    fail 'declared runnerless product was rejected before ordinary build input admission'
runnerless_provider_inventory='{"implementations":['"$embedded_record"'],"product_id":"runnerless_fixture"}'
run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$runnerless_provider_inventory" \
    FAKE_RUNNER_IMAGE_IDS='' \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nIMAGE_PLATFORM true\n' \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$embedded_binding_env $embedded_secret_env" \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\n' \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\n' \
    FAKE_DOCKER_RUNNING_CONTAINERS="provider=$provider_container_id" \
    FAKE_DOCKER_CONTAINER_IMAGES="$provider_container_id=$provider_image_id" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" && \
    "$(<"$up_stdout")" == *'runners=0'* && ${#input_bundles[@]} -eq 1 && \
    -f "${input_bundles[0]}/config/implementations/embedded_fixture.toml" && \
    -d "${input_bundles[0]}/secrets/implementations/embedded_fixture" ]] ||
    fail "provider-only replacement did not reach healthy startup: $(<"$up_stderr")"
assert_file_excludes "$docker_log" 'models/test_runner/runner' \
    'provider-only replacement inspected runner Compose inputs'
assert_file_excludes "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-' \
    'provider-only replacement attempted runner reconciliation'
assert_file_contains "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never --force-recreate provider' \
    'provider-only replacement did not reach provider startup'
select_two_implementation_deployment
cp -- "$source_root/scripts/resolve-image-identity.sh" \
    "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
commit_fixture 'restore two-implementation deployment and image identity resolver' >/dev/null

readonly runner_runtime_stdout="$work/runner-runtime.stdout"
readonly runner_runtime_stderr="$work/runner-runtime.stderr"

run_runner_runtime() {
    local proof_action=runner-check
    if [[ "${1:-}" == runner-memory-check ]]; then
        proof_action=$1
        shift
    fi
    : > "$docker_log"
    : > "$runner_check_log"
    : > "$runner_runtime_stdout"
    : > "$runner_runtime_stderr"
    set +e
    env \
        PATH="$test_tools:$PATH" \
        XDG_RUNTIME_DIR="$work/runtime" \
        IMAGE_PLATFORM=linux/amd64 \
        RUNNER_INPUT=test_runner \
        RUNNER_INPUT_ORIGIN='command line' \
        TARGET_INPUT=cpu \
        TARGET_INPUT_ORIGIN='command line' \
        GPU_DEVICE_INPUT_ORIGIN=undefined \
        DEPLOYMENT_INPUT_ORIGIN=undefined \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_BUILD_RETIRE_LOG="$build_retire_log" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$cpu_id" \
        FAKE_DOCKER_IMAGE_REVISION="$revision" \
        FAKE_DOCKER_RUNNER_REF=test_runner \
        FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.test-runner.v1 \
        FAKE_DOCKER_RUNNER_TARGET=cpu \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_OUTPUT=$'services:\n  runner: {}\n' \
        FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider-check\nrunner\n' \
        FAKE_RUNNER_CHECK_LOG="$runner_check_log" \
        "$@" \
        "$fixture/scripts/provider-deployment.sh" "$proof_action" \
        > "$runner_runtime_stdout" 2> "$runner_runtime_stderr"
    runner_runtime_status=$?
    set -e
}

for outcome in success lost-volume lost-probe probe-failed; do
    rm -f "$work/runner-proof-state.json"
    lost=0
    [[ "$outcome" != lost-volume ]] || lost=1
    lost_probe=0
    [[ "$outcome" != lost-probe ]] || lost_probe=1
    failed_probe=0
    [[ "$outcome" != probe-failed ]] || failed_probe=1
    run_runner_runtime \
        FAKE_RUNNER_PROOF_MODE=1 \
        FAKE_RUNNER_PROOF_ENGINE="$source_root/repository_checks/fixtures/runner-proof-engine.py" \
        FAKE_RUNNER_PROOF_STATE="$work/runner-proof-state.json" \
        FAKE_RUNNER_PROOF_LOST_VOLUME="$lost" \
        FAKE_RUNNER_PROOF_LOST_PROBE="$lost_probe" \
        FAKE_RUNNER_PROOF_FAILED_PROBE="$failed_probe"
    if [[ "$outcome" == success ]]; then
        [[ "$runner_runtime_status" == 0 ]] || { cat "$runner_runtime_stderr" >&2; fail 'runner proof replacement did not complete'; }
        assert_file_contains "$runner_runtime_stdout" 'Runner composition proved:' 'runner proof replacement lost its result'
        assert_file_contains "$docker_log" 'volume rm ' 'runner proof did not remove its exact volume'
        assert_file_excludes "$docker_log" 'down --volumes' 'runner proof used broad Compose cleanup'
    elif [[ "$outcome" == probe-failed ]]; then
        [[ "$runner_runtime_status" == 17 ]] || fail 'runner proof lost the probe exit status'
        assert_file_contains "$runner_runtime_stderr" 'probe exited with status 17' 'runner proof hid the probe failure'
        assert_file_excludes "$docker_log" 'rm --force ' 'failed probe evidence was removed'
        assert_file_excludes "$docker_log" 'volume rm ' 'failed probe volume was removed'
        python3 - "$work/runner-proof-state.json" <<'PY'
import json, sys
state = json.load(open(sys.argv[1]))
assert state.get('volume') and set(state['containers']) == {'a' * 64, 'b' * 64}
PY
    else
        [[ "$runner_runtime_status" != 0 ]] || fail 'runner proof accepted a lost volume creation reply'
        assert_file_contains "$runner_runtime_stderr" 'creation outcome is uncertain' 'lost creation reply was not reported'
        assert_file_excludes "$docker_log" 'volume rm ' 'lost creation reply led to volume removal'
        assert_file_excludes "$docker_log" 'rm --force ' 'lost creation reply led to container removal'
        python3 - "$work/runner-proof-state.json" "$outcome" <<'PY'
import json, sys
state = json.load(open(sys.argv[1]))
assert state.get('volume'), 'uncertain volume was not retained'
if sys.argv[2] == 'lost-probe':
    assert set(state['containers']) == {'a' * 64, 'b' * 64}, 'uncertain probe or runner was not retained'
    assert state['containers']['a' * 64]['labels']['com.docker.compose.service'] == 'runner'
    assert state['containers']['b' * 64]['labels']['com.docker.compose.service'] == 'provider-check'
PY
    fi
done

rm -f "$work/runner-proof-state.json" "$work/runner-proof-held"
: > "$docker_log"
env PATH="$test_tools:$PATH" XDG_RUNTIME_DIR="$work/runtime" IMAGE_PLATFORM=linux/amd64 \
    RUNNER_INPUT=test_runner RUNNER_INPUT_ORIGIN='command line' \
    TARGET_INPUT=cpu TARGET_INPUT_ORIGIN='command line' GPU_DEVICE_INPUT_ORIGIN=undefined \
    DEPLOYMENT_INPUT_ORIGIN=undefined FAKE_DOCKER_LOG="$docker_log" \
    FAKE_DOCKER_IMAGE_INPUT_ID="$cpu_id" FAKE_DOCKER_IMAGE_REVISION="$revision" \
    FAKE_DOCKER_RUNNER_REF=test_runner FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.test-runner.v1 \
    FAKE_DOCKER_RUNNER_TARGET=cpu FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_OUTPUT=$'services:\n  runner: {}\n' \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider-check\nrunner\n' \
    FAKE_RUNNER_CHECK_LOG="$runner_check_log" FAKE_RUNNER_PROOF_MODE=1 \
    FAKE_RUNNER_PROOF_ENGINE="$source_root/repository_checks/fixtures/runner-proof-engine.py" \
    FAKE_RUNNER_PROOF_STATE="$work/runner-proof-state.json" \
    FAKE_RUNNER_PROOF_HOLD_VOLUME="$work/runner-proof-held" \
    "$fixture/scripts/provider-deployment.sh" runner-check > "$runner_runtime_stdout" 2> "$runner_runtime_stderr" &
proof_pid=$!
for ((attempt=0; attempt<200; attempt++)); do
    [[ ! -e "$work/runner-proof-held" ]] || break
    sleep 0.05
done
if [[ ! -e "$work/runner-proof-held" ]]; then
    kill "$proof_pid" 2>/dev/null || :
    wait "$proof_pid" 2>/dev/null || :
    fail 'runner proof cancellation fixture did not reach volume creation'
fi
kill -TERM "$proof_pid"
status=0
wait "$proof_pid" || status=$?
[[ "$status" == 143 ]] || fail 'runner proof did not preserve the termination status'
grep -Fq 'its Docker effect remains uncertain' "$runner_runtime_stderr" || {
    cat "$runner_runtime_stderr" >&2
    fail 'runner proof cancellation hid client uncertainty'
}
if kill -0 "$(<"$work/runner-proof-held")" 2>/dev/null; then
    fail 'runner proof cancellation returned while its client still ran'
fi
assert_file_contains "$docker_log" 'volume create' 'runner proof cancellation did not reach volume creation'
assert_file_excludes "$docker_log" 'volume rm ' 'runner proof cancellation removed an uncertain volume'
python3 - "$work/runner-proof-state.json" <<'PY'
import json, sys
assert json.load(open(sys.argv[1])).get('volume'), 'cancelled volume was not retained'
PY

# Bootstrap proof exercises host orchestration with an authored engine and
# fixtures. Actual CONNECT, TLS and child behavior are qualified elsewhere.
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/provider-deployment.toml" \
    "$fixture/products/default/provider-deployment.toml"
cp -- "$source_root/repository_checks/fixtures/fake-image-identity-resolver.sh" \
    "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
write_fixture products/default/deployment.toml.example \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations.e01]\ntarget = "cpu"\n'
write_fixture compose/provider-check.yml $'services:\n  fixture: {}\n'
write_fixture products/default/provider/proof/provider-check.compose.yml $'services: {}\n'
commit_fixture 'add provider proof host fixtures' >/dev/null

run_provider_bootstrap() {
    : > "$docker_log"
    rm -f "$work/proof-count" "$work/proof-project" "$work/route-project" "$work/proof-route-started" "$work/proof-fixture-started"
    run_named_deployment_action provider-check "$work/proof.stdout" "$work/proof.stderr" \
        DEPLOYMENT_INPUT_ORIGIN=undefined DEPLOYMENT_INPUT='' \
        RUNNER_INPUT_ORIGIN=undefined TARGET_INPUT_ORIGIN=undefined \
        FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
        FAKE_ROUTE_CHECKOUT="$fixture" \
        FAKE_RUNNER_IMAGE_IDS="$singleton_runner_images" \
        FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$provider_contract_inventory" \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$provider_echo_names" \
        FAKE_DOCKER_RUNNING_CONTAINERS="$singleton_running_containers" \
        FAKE_DOCKER_CONTAINER_IMAGES="$singleton_container_images" \
        FAKE_PROOF_MODE=1 FAKE_PROOF_COUNT_PATH="$work/proof-count" \
        FAKE_PROOF_PROJECT_PATH="$work/proof-project" FAKE_VOLUME_SELECTED_PATH="$work/route-project" \
        FAKE_PROOF_ROUTE_STARTED_PATH="$work/proof-route-started" \
        FAKE_PROOF_FIXTURE_STARTED_PATH="$work/proof-fixture-started" \
        FAKE_RUNNER_CHECK_LOG="$runner_check_log" "$@"
    proof_status=$deployment_action_status
}

run_provider_bootstrap FAKE_ACL_SET_STATUS=23
[[ "$proof_status" != 0 ]] || fail 'provider proof accepted an ACL setup failure'
assert_file_contains "$work/proof.stderr" 'default ACLs could not be removed' \
    'provider proof lost the ACL setup failure'
assert_file_excludes "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture' \
    'provider proof started the fixture after ACL setup failed'

for fault in network helper identity volume volume-inspect changed-volume foreign-container duplicate-container; do
    case "$fault" in
        network) run_provider_bootstrap FAKE_PROOF_NETWORK_INTERNAL=false ;;
        helper) run_provider_bootstrap FAKE_PROOF_HELPER_STATUS=7 ;;
        identity) run_provider_bootstrap FAKE_PROOF_FIXTURE_CHANGE=1 ;;
        volume) run_provider_bootstrap FAKE_FOREIGN_VOLUME_MODE=proof ;;
        volume-inspect) run_provider_bootstrap FAKE_FOREIGN_VOLUME_MODE=proof-inspect-fail ;;
        changed-volume) run_provider_bootstrap FAKE_FOREIGN_VOLUME_MODE=proof-after-start FAKE_PROOF_FIXTURE_CHANGE_AFTER_ROUTE=1 ;;
        foreign-container) run_provider_bootstrap FAKE_PROOF_FOREIGN_CONTAINER=1 FAKE_PROOF_FIXTURE_CHANGE=1 ;;
        duplicate-container) run_provider_bootstrap FAKE_PROOF_DUPLICATE_CONTAINER=1 FAKE_PROOF_FIXTURE_CHANGE=1 ;;
    esac
    [[ "$proof_status" != 0 ]] || fail "provider proof accepted $fault bootstrap failure"
    [[ "$(<"$docker_log")" == *'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture'* ]] ||
        fail "provider proof did not reach fixture bootstrap for $fault: $(<"$work/proof.stderr")"
    assert_file_contains "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture' \
        "provider proof did not start the fixture before $fault refusal"
    assert_file_excludes "$docker_log" 'up -d --no-recreate --no-build --pull never' \
        "provider proof started remaining services after $fault failure"
    if [[ "$fault" != network ]]; then
        assert_file_contains "$docker_log" 'network inspect' \
            "provider proof did not inspect its internal network before $fault refusal"
    fi
    case "$fault" in
        network) assert_file_contains "$work/proof.stderr" 'internal project receipt' 'proof network test did not reach receipt validation' ;;
        helper) assert_file_contains "$work/proof.stderr" 'fixture route could not be rendered' 'proof helper test did not reach route rendering' ;;
        identity) assert_file_contains "$work/proof.stderr" 'fixture identity or observed address changed' 'proof identity test did not reach the second observation' ;;
        volume) assert_file_contains "$work/proof.stderr" 'ownership does not match this deployment' 'proof volume test did not reach ownership validation' ;;
        volume-inspect) assert_file_contains "$work/proof.stderr" 'Docker could not confirm its ownership' 'proof volume test did not reach failed inspection' ;;
        changed-volume)
            assert_file_contains "$docker_log" 'up -d --wait --wait-timeout 120 --no-recreate --no-build --pull never api' \
                'changed proof volume was tested before route startup'
            assert_file_contains "$work/proof.stderr" 'ownership does not match this deployment' 'changed proof volume did not reach cleanup ownership validation'
            ;;
    esac
    if [[ "$fault" == volume || "$fault" == volume-inspect || "$fault" == changed-volume ]]; then
        assert_file_excludes "$docker_log" 'compose-route.yml down --timeout 0 --volumes --remove-orphans' \
            'proof cleanup used the route-bearing snapshot after refusing a foreign volume'
    fi
    if [[ "$fault" == foreign-container || "$fault" == duplicate-container ]]; then
        fixture_start_line=$(first_file_line "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture')
        if awk -v start="$fixture_start_line" 'NR > start && / (kill|down) / {found=1} END {exit !found}' "$docker_log"; then
            fail 'foreign proof container reached kill or down during cleanup'
        fi
        assert_file_contains "$work/proof.stderr" 'unconfirmed container ownership; preserving it and fixture' \
            "$fault did not retain its fixture"
    fi
    if [[ "$fault" == network || "$fault" == helper || "$fault" == identity ]]; then
        fixture_start_line=$(first_file_line "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture')
        if ! awk -v start="$fixture_start_line" 'NR > start && / down --timeout 0 --volumes --remove-orphans/ {found=1} END {exit !found}' "$docker_log"; then
            fail "owned proof fixture did not reach confirmed cleanup after $fault refusal"
        fi
    fi
done

run_provider_bootstrap FAKE_DOCKER_DOWN_STATUS=7
[[ "$proof_status" != 0 ]] || fail 'provider proof accepted uncertain project cleanup'
assert_file_contains "$work/proof.stderr" 'preserving private fixture' \
    'uncertain proof cleanup did not retain its fixture'

select_two_implementation_deployment
cp -- "$source_root/scripts/resolve-image-identity.sh" "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
revision=$(commit_fixture 'restore product after provider proof host fixtures')

# Dirty and remove selected worktree files after capturing the revision. The
# materialized context must still come exclusively from that Git snapshot.
write_fixture models/test_runner/runner/common.py $'DIRTY=1\n'
chmod 0755 "$fixture/models/test_runner/runner/common.py"
rm "$fixture/models/test_runner/runner/targets/cpu/requirements.lock"
mkdir "$work/context"
captured_cpu_id="$(
    "$fixture/scripts/image-build-inputs.sh" materialize runner "$revision" \
        linux/amd64 test_runner cpu "$work/context"
)"
[[ "$captured_cpu_id" == "$cpu_id" ]] ||
    fail 'runner ID and materialized context disagree'
printf '%s\n' \
    models/test_runner/magnet_runner_contracts/runner_test_runner/identity.py \
    models/test_runner/runner/Dockerfile.runner \
    models/test_runner/runner/build-requirements.lock \
    models/test_runner/runner/common.py \
    models/test_runner/runner/targets/cpu/requirements.lock \
    provider-core-native-install.lock \
    provider-core-release.json \
    scripts/provider-wheel-report.py \
    scripts/runner-wheel-report.py \
    scripts/stage-wheels.py \
    shared/protocol.py \
    wheelhouse-tool-release.json > "$work/expected-paths"
find "$work/context" -mindepth 1 ! -type d -printf '%P\n' | LC_ALL=C sort \
    > "$work/actual-paths"
diff -u "$work/expected-paths" "$work/actual-paths" ||
    fail 'runner context did not contain exactly the selected target inputs'
git -C "$fixture" cat-file blob \
    "$revision:models/test_runner/runner/common.py" > "$work/expected-common"
git -C "$fixture" cat-file blob \
    "$revision:models/test_runner/runner/targets/cpu/requirements.lock" \
    > "$work/expected-lock"
[[ "$(stat -c '%a' "$work/context/models/test_runner/runner/common.py")" == 644 ]] && \
    cmp --silent "$work/expected-common" \
        "$work/context/models/test_runner/runner/common.py" && \
    cmp --silent "$work/expected-lock" \
        "$work/context/models/test_runner/runner/targets/cpu/requirements.lock" ||
    fail 'runner context did not preserve the captured Git bytes and mode'
git -C "$fixture" restore -- \
    models/test_runner/runner/build-requirements.lock \
    models/test_runner/runner/common.py \
    models/test_runner/runner/targets/cpu/requirements.lock

write_fixture unrelated.txt $'two\n'
revision=$(commit_fixture unrelated)
provider_after_unrelated=$(input_id "$revision" provider)
cpu_after_unrelated=$(input_id "$revision" runner test_runner cpu)
[[ "$provider_after_unrelated" == "$two_provider_id" && \
    "$cpu_after_unrelated" == "$cpu_id" ]] || fail \
    'unrelated revision change altered a component input ID'

write_fixture models/e_01_jvae_nmrexp/provider/binding.py $'BINDING=2\n'
revision=$(commit_fixture selected-binding)
[[ "$(input_id "$revision" provider)" != "$two_provider_id" ]] ||
    fail 'a selected binding change did not alter provider inputs'
write_fixture models/e_01_jvae_nmrexp/provider/binding.py $'BINDING=1\n'
revision=$(commit_fixture restore-binding)
[[ "$(input_id "$revision" provider)" == "$two_provider_id" ]] ||
    fail 'restoring a selected binding did not restore provider inputs'

rm "$fixture/models/other/provider/image-inputs.txt"
revision=$(commit_fixture 'remove selected binding manifest')
if input_id "$revision" provider >/dev/null 2>&1; then
    fail 'provider inputs accepted a selected implementation without a manifest'
fi
write_fixture models/other/provider/image-inputs.txt \
    $'models/other/provider/binding.py\nmodels/other/pyproject.toml\n'
revision=$(commit_fixture 'restore selected binding manifest')

write_fixture shared/protocol.py $'PROTOCOL=2\n'
revision=$(commit_fixture shared)
changed_cpu_id=$(input_id "$revision" runner test_runner cpu)
changed_cuda_id=$(input_id "$revision" runner test_runner cuda)
[[ "$(input_id "$revision" provider)" != "$provider_id" && \
    "$changed_cpu_id" != "$cpu_id" && "$changed_cuda_id" != "$cuda_id" ]] ||
    fail 'shared input change did not alter every owning component ID'

write_fixture models/test_runner/runner/targets/cpu/requirements.lock $'cpu==2 \\\n    --hash=sha256:'"${core_digest%% *}"$'\n'
revision=$(commit_fixture cpu-lock)
cpu_after_lock_id=$(input_id "$revision" runner test_runner cpu)
[[ "$cpu_after_lock_id" != "$changed_cpu_id" && \
    "$(input_id "$revision" runner test_runner cuda)" == "$changed_cuda_id" ]] ||
    fail 'one target lock altered the wrong runner input identity'

chmod 0755 "$fixture/models/test_runner/runner/targets/cpu/requirements.lock"
revision=$(commit_fixture executable-target-lock)
if input_id "$revision" runner test_runner cpu >/dev/null 2>&1; then
    fail 'executable runner target lock was accepted'
fi
chmod 0644 "$fixture/models/test_runner/runner/targets/cpu/requirements.lock"
revision=$(commit_fixture regular-target-lock)
[[ "$(input_id "$revision" runner test_runner cpu)" == "$cpu_after_lock_id" ]] ||
    fail 'restoring the runner target lock mode did not restore its identity'

chmod 0755 "$fixture/models/test_runner/runner/common.py"
revision=$(commit_fixture executable-mode)
[[ "$(input_id "$revision" runner test_runner cpu)" != "$cpu_after_lock_id" ]] ||
    fail 'Git executable intent did not affect runner input identity'
mkdir "$work/executable-context"
"$fixture/scripts/image-build-inputs.sh" materialize runner "$revision" \
    linux/amd64 test_runner cpu "$work/executable-context" >/dev/null
[[ "$(stat -c '%a' "$work/executable-context/models/test_runner/runner/common.py")" == 755 ]] ||
    fail 'runner context did not preserve executable Git intent'
[[ "$(
    "$fixture/scripts/image-build-inputs.sh" id runner "$revision" \
        linux/arm64 test_runner cpu
)" != "$(input_id "$revision" runner test_runner cpu)" ]] ||
    fail 'platform did not affect runner input identity'

write_fixture models/test_runner/runner/image-inputs.txt \
    $'models/test_runner/runner/Dockerfile.runner\nmodels/test_runner/runner/build-requirements.lock\nmodels/test_runner/runner/common.py\nmodels/test_runner/runner/targets/\nshared/protocol.py\n'
revision=$(commit_fixture target-tree)
if input_id "$revision" runner test_runner cpu >/dev/null 2>&1; then
    fail 'runner common manifest admitted the target tree'
fi

write_fixture containers/provider/image-inputs.txt \
    $'containers/provider/Dockerfile\nprovider/\nprovider/process.py\nshared/protocol.py\n'
revision=$(commit_fixture overlapping-inputs)
if input_id "$revision" provider >/dev/null 2>&1; then
    fail 'provider manifest admitted a path already selected by a tree'
fi

rm "$fixture/containers/provider/image-inputs.txt"
ln -s provider/ "$fixture/containers/provider/image-inputs.txt"
revision=$(commit_fixture symlink-manifest)
if input_id "$revision" provider >/dev/null 2>&1; then
    fail 'symlinked image input manifest was accepted'
fi

printf '%s\n' \
    'image build input identities, contexts, and deployment preview are coherent'
/config/deployments/\n/secrets/\nbuild/\ndist/\n'

# Exercise the repository-wide and product-scoped runner check on a host
# filesystem that admits executables. The installed test image deliberately
# mounts its writable /tmp noexec; scripted runner checks cannot run there.
# Reuse this fixture's real declaration readers and existing runner checkers.
product_checks="$work/product-runner-checks"
write_fixture products/extra_fixture/provider-deployment.toml \
    
git -C "$fixture" config user.name 'Image Input Check'
git -C "$fixture" config user.email 'image-input-check@example.invalid'
git -C "$fixture" config core.filemode true

commit_fixture() {
    git -C "$fixture" add --all
    git -C "$fixture" commit --quiet -m "$1"
    git -C "$fixture" rev-parse --verify HEAD
}

input_id() {
    local revision=$1 role=$2
    shift 2
    "$fixture/scripts/image-build-inputs.sh" id "$role" "$revision" \
        linux/amd64 "$@"
}

revision=$(commit_fixture initial)
provider_id=$(input_id "$revision" provider)
cpu_id=$(input_id "$revision" runner test_runner cpu)
cuda_id=$(input_id "$revision" runner test_runner cuda)
mkdir "$work/provider-initial"
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 "$work/provider-initial" >/dev/null
assert_context_paths "$work/provider-initial" \
    'provider context did not contain exactly its selected product closure' \
    containers/provider/Dockerfile \
    models/e_01_jvae_nmrexp/provider/binding.py \
    models/e_01_jvae_nmrexp/provider/deployment.toml \
    models/e_01_jvae_nmrexp/pyproject.toml \
    products/default/provider-deployment.toml \
    products/default/provider/product.py \
    products/default/provider/pyproject.toml \
    provider-core-install.lock \
    provider-core-release.json \
    provider/process.py \
    pyproject.toml \
    requirements.lock \
    scripts/provider-wheel-report.py \
    scripts/stage-wheels.py \
    shared/protocol.py \
    wheelhouse-tool-release.json
cp "$work/actual-paths" "$work/provider-singleton-paths"
mkdir "$work/provider-stream"
"$fixture/scripts/image-build-inputs.sh" materialize-stream provider "$revision" \
    linux/amd64 default "$work/provider-stream" "$work/provider-sources.json" >/dev/null
printf 'changed after Git capture\n' > "$work/provider-stream/provider/process.py"
python3 -I - "$work/provider-sources.json" "$work/provider-stream/provider/process.py" <<'PY'
import hashlib, json, pathlib, sys
entries = json.loads(pathlib.Path(sys.argv[1]).read_text())
entry = next(item for item in entries if item['destination'] == 'source/provider/process.py')
assert entry['sha256'] == hashlib.sha256(b'PROVIDER=1\n').hexdigest()
assert entry['sha256'] != hashlib.sha256(pathlib.Path(sys.argv[2]).read_bytes()).hexdigest()
assert entry['executable'] is False
PY

# The second real product must change only its selected closure, not the
# default identity. Capture actual lightweight G01 declarations/packages;
# inference and artifact canaries must remain outside the builder context.
mkdir -p "$fixture/products/g01_local" "$fixture/models/g_01_nmr_forward/provider" \
    "$fixture/models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward"
cp -a -- "$source_root/products/g01_local/." "$fixture/products/g01_local/"
cp -a -- "$source_root/models/g_01_nmr_forward/magnet_runner_contracts" \
    "$fixture/models/g_01_nmr_forward/"
cp -a -- "$source_root/models/g_01_nmr_forward/provider/magnet_provider_bindings" \
    "$fixture/models/g_01_nmr_forward/provider/"
for file in deployment.toml image-inputs.txt; do
    cp -- "$source_root/models/g_01_nmr_forward/provider/$file" \
        "$fixture/models/g_01_nmr_forward/provider/$file"
done
cp -- "$source_root/models/g_01_nmr_forward/pyproject.toml" \
    "$fixture/models/g_01_nmr_forward/pyproject.toml"
cp -- "$source_root/models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/client_input.py" \
    "$fixture/models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/"
solvent_resource=magnet/datasets/nmrexp/jslots=8__maxbad=1000__trace=0__v1/20260205-195935/solvent_vocab.json
mkdir -p "$fixture/models/g_01_nmr_forward/${solvent_resource%/*}"
cp -- "$source_root/models/g_01_nmr_forward/$solvent_resource" \
    "$fixture/models/g_01_nmr_forward/$solvent_resource"
write_fixture models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/inference_canary.py $'NOT_PROVIDER_INPUT=1\n'
write_fixture models/g_01_nmr_forward/runner/release/checkpoint_canary.pt $'NOT_PROVIDER_INPUT\n'
revision=$(commit_fixture 'add independent G01 local product')
[[ "$(input_id "$revision" provider)" == "$provider_id" && \
    "$(input_id "$revision" provider default)" == "$provider_id" ]] ||
    fail 'adding or explicitly selecting G01 changed the default provider input identity'
g01_provider_id=$(input_id "$revision" provider g01_local)
[[ "$g01_provider_id" != "$provider_id" ]] || fail 'G01 selection reused the default provider identity'
mkdir "$work/provider-explicit-default" "$work/provider-g01"
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 default "$work/provider-explicit-default" >/dev/null
diff -qr "$work/provider-initial" "$work/provider-explicit-default" ||
    fail 'explicit default selection changed the captured files or bytes'
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 g01_local "$work/provider-g01" >/dev/null
assert_context_paths "$work/provider-g01" 'G01 provider context differs from its lightweight installed closure' \
    containers/provider/Dockerfile \
    models/g_01_nmr_forward/magnet/datasets/nmrexp/jslots=8__maxbad=1000__trace=0__v1/20260205-195935/solvent_vocab.json \
    models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/client_input.py \
    models/g_01_nmr_forward/magnet_runner_contracts/runner_g_01_nmr_forward/identity.py \
    models/g_01_nmr_forward/magnet_runner_contracts/runner_g_01_nmr_forward/session.py \
    models/g_01_nmr_forward/provider/deployment.toml \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/about/hello.md \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/analysis_failure_policy.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/analysis_failure_policy.toml \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/binding.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/binding_config_v2.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/identity.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/processor.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/prompts/interpreter.md \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/provider_input.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/runner.py \
    models/g_01_nmr_forward/pyproject.toml \
    products/g01_local/provider-deployment.toml \
    products/g01_local/provider/magnet_provider_products/g01_local/__init__.py \
    products/g01_local/provider/magnet_provider_products/g01_local/command.py \
    products/g01_local/provider/pyproject.toml \
    provider-core-install.lock \
    provider-core-release.json \
    provider/process.py \
    pyproject.toml \
    requirements.lock \
    scripts/provider-wheel-report.py \
    scripts/stage-wheels.py \
    shared/protocol.py \
    wheelhouse-tool-release.json
# Combined selection reuses the existing fixture E01 authority and adds only
# the real lightweight E02/G01 packages. It must not broaden sibling captures.
mkdir -p "$fixture/products/proart" "$fixture/models/e_02_ch_nmrexp/provider" \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp"
cp -a -- "$source_root/products/proart/." "$fixture/products/proart/"
cp -a -- "$source_root/models/e_02_ch_nmrexp/magnet_runner_contracts" \
    "$fixture/models/e_02_ch_nmrexp/"
cp -a -- "$source_root/models/e_02_ch_nmrexp/provider/magnet_provider_bindings" \
    "$fixture/models/e_02_ch_nmrexp/provider/"
cp -a -- "$source_root/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input" \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/"
for file in deployment.toml image-inputs.txt; do
    cp -- "$source_root/models/e_02_ch_nmrexp/provider/$file" \
        "$fixture/models/e_02_ch_nmrexp/provider/$file"
done
cp -- "$source_root/models/e_02_ch_nmrexp/pyproject.toml" \
    "$fixture/models/e_02_ch_nmrexp/pyproject.toml"
write_fixture models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/inference_canary.py $'NOT_PROVIDER_INPUT=1\n'
write_fixture models/e_02_ch_nmrexp/runner/release/checkpoint_canary.pt $'NOT_PROVIDER_INPUT\n'
revision=$(commit_fixture 'add combined ProArt selection')
proart_provider_id=$(input_id "$revision" provider proart)
[[ "$proart_provider_id" =~ ^sha256:[0-9a-f]{64}$ && \
    "$proart_provider_id" != "$provider_id" && "$proart_provider_id" != "$g01_provider_id" && \
    "$(input_id "$revision" provider)" == "$provider_id" && \
    "$(input_id "$revision" provider default)" == "$provider_id" && \
    "$(input_id "$revision" provider g01_local)" == "$g01_provider_id" ]] ||
    fail 'combined selection changed sibling input identities or reused one'
mkdir "$work/provider-proart"
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 proart "$work/provider-proart" >/dev/null
# Prior assertions established both sibling contexts. Reuse only their shared
# implementation/core leaves, excluding each sibling product package.
{
    sed '/^products\//d' "$work/provider-singleton-paths"
    sed '/^products\//d' "$work/actual-paths"
    printf '%s\n' \
        models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py \
        models/e_02_ch_nmrexp/magnet_runner_contracts/runner_e_02_ch_nmrexp/identity.py \
        models/e_02_ch_nmrexp/magnet_runner_contracts/runner_e_02_ch_nmrexp/session.py \
        models/e_02_ch_nmrexp/provider/deployment.toml \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/__init__.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/about/hello.md \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/analysis_failure_policy.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/analysis_failure_policy.toml \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/binding.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/binding_config_v2.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/binding_policy.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/generation_backend.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/identity.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/processor.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/prompts/interpreter.md \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/provider_input.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/runner.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/unix_runner_backend.py \
        models/e_02_ch_nmrexp/pyproject.toml \
        products/proart/provider-deployment.toml \
        products/proart/provider/magnet_provider_products/proart/__init__.py \
        products/proart/provider/magnet_provider_products/proart/command.py \
        products/proart/provider/pyproject.toml
} | LC_ALL=C sort -u > "$work/proart-expected-paths"
list_context_paths "$work/provider-proart" "$work/proart-actual-paths"
diff -u "$work/proart-expected-paths" "$work/proart-actual-paths" ||
    fail 'ProArt capture differs from the closed three-binding source set'
printf '\n# combined selected drift\n' >> \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py"
revision=$(commit_fixture 'change combined-only E02 input')
[[ "$(input_id "$revision" provider proart)" != "$proart_provider_id" && \
    "$(input_id "$revision" provider)" == "$provider_id" && \
    "$(input_id "$revision" provider g01_local)" == "$g01_provider_id" ]] ||
    fail 'selected E02 drift missed ProArt or altered a sibling identity'
cp -- "$source_root/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py" \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py"
revision=$(commit_fixture 'restore combined-only E02 input')
[[ "$(input_id "$revision" provider proart)" == "$proart_provider_id" ]] ||
    fail 'restoring selected E02 bytes did not restore ProArt identity'
for product in '' '../default' 'missing_product' 'bad__key'; do
    if input_id "$revision" provider "$product" > /dev/null 2> "$work/product-rejection"; then
        fail 'malformed or unavailable committed product declaration was accepted'
    fi
done
printf '\n# unselected fixture drift\n' >> \
    "$fixture/models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py"
revision=$(commit_fixture 'change unselected embedded fixture binding')
[[ "$(input_id "$revision" provider)" == "$provider_id" ]] ||
    fail 'the unselected embedded fixture altered default provider inputs'
cp -- "$source_root/models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py" \
    "$fixture/models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py"
revision=$(commit_fixture 'restore unselected embedded fixture binding')
provider_contract_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"}],"product_id":"default"}'
for identity in "$provider_id" "$cpu_id" "$cuda_id"; do
    [[ "$identity" =~ ^sha256:[0-9a-f]{64}$ ]] ||
        fail 'image input identity is malformed'
done
[[ "$cpu_id" != "$cuda_id" ]] || fail 'runner target did not affect image input ID'

provider_reference="$(
    "$fixture/scripts/local-image-reference.sh" provider "$provider_id"
)"
runner_reference="$(
    "$fixture/scripts/local-image-reference.sh" runner "$cpu_id" \
        test_runner cpu
)"
cuda_reference="$(
    "$fixture/scripts/local-image-reference.sh" runner "$cuda_id" \
        test_runner cuda
)"
readonly docker_log="$work/provider-build.docker.log"
readonly build_stdout="$work/provider-build.stdout"
readonly build_stderr="$work/provider-build.stderr"
readonly build_tmp="$work/provider-build-tmp"
readonly build_retire_log="$work/image-retirement-after-build"
interactive_build_choice=0
mkdir "$build_tmp"

run_provider_build() {
    : > "$docker_log"
    : > "$build_stdout"
    : > "$build_stderr"
    rm -f -- "$build_retire_log"
    local -a invocation=(setsid --wait "$fixture/scripts/provider-deployment.sh" provider-build)
    if (( interactive_build_choice == 1 )); then
        local interactive_command
        printf -v interactive_command '%q provider-build' "$fixture/scripts/provider-deployment.sh"
        invocation=(timeout --signal=TERM --kill-after=2s 15s script -qec "$interactive_command" /dev/null)
    fi
    set +e
    env \
        PATH="$test_tools:$PATH" \
        TMPDIR="$build_tmp" \
        IMAGE_PLATFORM=linux/amd64 \
        NETWORK_INTERFACE_INPUT_ORIGIN=undefined NETWORK_INTERFACE_INPUT='' \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_BUILD_RETIRE_LOG="$build_retire_log" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$provider_id" \
        FAKE_DOCKER_IMAGE_REVISION="$revision" \
        FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$provider_contract_inventory" \
        "$@" \
        "${invocation[@]}" \
        > "$build_stdout" 2> "$build_stderr"
    build_status=$?
    set -e
}

for product_input in \
    'PRODUCT_INPUT_ORIGIN=environment' \
    'PRODUCT_INPUT_ORIGIN=file' \
    'PRODUCT_INPUT=' \
    'PRODUCT_INPUT=../default' \
    'PRODUCT_INPUT=unknown'; do
    run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=default "$product_input"
    [[ "$build_status" == 2 && ! -s "$docker_log" && \
        -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] ||
        fail 'invalid PRODUCT selection reached source capture or Docker effects'
done
g01_inventory='{"implementations":[{"implementation_ref":"g01","runner_contract_id":"magnet.g01.runner.v1","runner_ref":"g_01_nmr_forward"}],"product_id":"g01_local"}'
for product_action in config down provider-interpreter-outage-check runner-build; do
    : > "$docker_log"
    if env PATH="$test_tools:$PATH" FAKE_DOCKER_LOG="$docker_log" \
        PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=g01_local \
        "$fixture/scripts/provider-deployment.sh" "$product_action" \
        > "$build_stdout" 2> "$build_stderr"; then
        fail 'PRODUCT reached an unrelated deployment, resilience or runner action'
    fi
    [[ ! -s "$docker_log" && "$(<"$build_stderr")" == *'Cannot use PRODUCT'* ]] ||
        fail 'wrong-action PRODUCT rejection missed its owner or reached Docker effects'
done
run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=g01_local \
    FAKE_DOCKER_IMAGE_INPUT_ID="$g01_provider_id" \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$g01_inventory"
[[ "$build_status" == 0 && ! -s "$build_stderr" && \
    "$(cat "$docker_log")" == *"PROVIDER_CONTRACT_INVENTORY=$g01_inventory"* && \
    "$(<"$build_stdout")" == *"inputs=$g01_provider_id" ]] ||
    fail "G01 product image build did not use its captured identity and declared inventory build argument: $(cat "$build_stderr")"
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'G01 stream capture was not removed'

proart_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},{"implementation_ref":"e02","runner_contract_id":"magnet.e02.runner.v3","runner_ref":"e_02_ch_nmrexp"},{"implementation_ref":"g01","runner_contract_id":"magnet.g01.runner.v1","runner_ref":"g_01_nmr_forward"}],"product_id":"proart"}'
run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=proart \
    FAKE_DOCKER_IMAGE_INPUT_ID="$proart_provider_id" \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$proart_inventory"
[[ "$build_status" == 0 && ! -s "$build_stderr" && \
    "$(cat "$docker_log")" == *"PROVIDER_CONTRACT_INVENTORY=$proart_inventory"* && \
    "$(<"$build_stdout")" == *"inputs=$proart_provider_id" ]] ||
    fail 'ProArt build did not use its selected identity and three-contract inventory'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'ProArt stream capture was not removed'

# Cache selection is explicit; missing or relative paths must fail before Docker.
for invalid_choice in \
    'WHEELHOUSE_INPUT_ORIGIN=environment' \
    'WHEELHOUSE_INPUT=' \
    'WHEELHOUSE_INPUT=relative' \
    'WHEELHOUSE_INPUT=/missing-wheel-cache'; do
    run_provider_build "$invalid_choice"
    [[ "$build_status" == 2 && ! -s "$docker_log" && \
        -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] ||
        fail 'invalid wheelhouse selection reached Docker or retained capture'
done
run_provider_build WHEELHOUSE_INPUT_ORIGIN=undefined WHEELHOUSE_INPUT=''
[[ "$build_status" == 2 && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'must be set on the make command line'* ]] ||
    fail 'an unattended provider build silently selected a cache'

run_provider_build NETWORK_INTERFACE_INPUT_ORIGIN='command line' NETWORK_INTERFACE_INPUT=system
[[ "$build_status" == 2 && ! -s "$docker_log" ]] ||
    fail 'offline provider build accepted a network-route input'

run_provider_build FAKE_MUTATE_PATH="$fixture/unrelated.txt"
[[ "$build_status" == 0 && ! -s "$build_stderr" ]] ||
    fail 'provider build did not accept its verified captured context'
mapfile -t build_commands < "$docker_log"
[[ ${#build_commands[@]} -eq 7 && \
    "${build_commands[0]}" == *'run --rm --cidfile '* && \
    "${build_commands[0]}" == *'--pull=missing --network=none'* && \
    "${build_commands[1]}" == *"build --pull=false --network none --platform linux/amd64"* && \
    "${build_commands[1]}" == *"--build-arg SOURCE_REVISION=$revision"* && \
    "${build_commands[1]}" == *"--build-arg IMAGE_INPUT_ID=$provider_id"* && \
    "${build_commands[1]}" == *"--build-arg PROVIDER_CONTRACT_INVENTORY=$provider_contract_inventory"* && \
    "${build_commands[1]}" == *'--file source/containers/provider/Dockerfile -'* && \
    "${build_commands[5]}" == "tag sha256:0000000000000000000000000000000000000000000000000000000000000001 $provider_reference" && \
    "$(<"$build_stdout")" == \
        "built and verified $provider_reference image=sha256:0000000000000000000000000000000000000000000000000000000000000001 revision=$revision inputs=$provider_id" ]] ||
    fail 'provider build did not publish and verify its exact captured identity'
[[ -f "$build_retire_log" ]] || fail 'provider build did not retire images after releasing its lock'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'provider stream capture was not removed'
git -C "$fixture" restore -- unrelated.txt

run_provider_build FAKE_IMAGE_RETIRE_STATUS=7
[[ "$build_status" == 0 && -f "$build_retire_log" && \
    "$(<"$build_stdout")" == *'built and verified'* && \
    "$(<"$build_stderr")" == *'image was prepared'* && \
    "$(<"$build_stderr")" == *'retirement did not complete'* ]] ||
    fail 'retirement failure changed the completed provider build outcome'

run_provider_build FAKE_PROVIDER_REPORT_STATUS=7
[[ "$build_status" == 7 && "$(cat "$build_stderr")" == *'retirement is unconfirmed'* && \
    -n "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] ||
    fail 'failed selection did not retain its possibly borrowed inputs'
rm -rf -- "$build_tmp"/*

run_provider_build FAKE_PROVIDER_STREAM_STATUS=7
[[ "$build_status" == 7 && "$(cat "$docker_log")" != *'tag sha256:'* ]] ||
    fail 'failed stream was admitted as a provider image'

run_provider_build FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY='{}'
mapfile -t build_commands < "$docker_log"
[[ "$build_status" == 2 && ! -s "$build_stdout" && \
    ${#build_commands[@]} -eq 4 && \
    "$(<"$build_stderr")" == *'product contract inventory does not match'* ]] ||
    fail 'provider build accepted an image with the wrong product contracts'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'failed provider capture was not removed'

run_provider_build FAKE_DOCKER_BUILD_STATUS=7
mapfile -t build_commands < "$docker_log"
[[ "$build_status" == 7 && ! -f "$build_retire_log" && ! -s "$build_stdout" && \
    ${#build_commands[@]} -eq 2 && \
    "$(<"$build_stderr")" == *'no new input tag was published'* ]] ||
    fail 'provider build failure did not preserve its unverified effect state'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'failed provider build capture was not removed'

run_provider_build FAKE_DOCKER_IMAGE_INPUT_ID="sha256:$(printf 'f%.0s' {1..64})"
mapfile -t build_commands < "$docker_log"
[[ "$build_status" == 2 && ! -s "$build_stdout" && \
    ${#build_commands[@]} -eq 3 && \
    "$(<"$build_stderr")" == *'built image did not yield its expected identity'* ]] ||
    fail 'provider build accepted an unverified content-selected tag'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'unverified provider capture was not removed'

write_fixture unrelated.txt $'dirty\n'
run_provider_build
[[ "$build_status" == 2 && ! -s "$build_stdout" && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'uncommitted or untracked changes'* ]] ||
    fail 'provider build admitted a dirty checkout to Docker'
git -C "$fixture" restore -- unrelated.txt

mkdir -p \
    "$fixture/models/e_01_jvae_nmrexp/build/lib" \
    "$fixture/models/e_01_jvae_nmrexp/dist"
run_provider_build
[[ "$build_status" == 2 && ! -s "$build_stdout" && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'host-side Python package output exists'* && \
    "$(<"$build_stderr")" == *'residue: models/e_01_jvae_nmrexp/build'* && \
    "$(<"$build_stderr")" == *'residue: models/e_01_jvae_nmrexp/dist'* ]] ||
    fail 'provider build admitted ignored host-side Python package output'
rm -rf -- \
    "$fixture/models/e_01_jvae_nmrexp/build" \
    "$fixture/models/e_01_jvae_nmrexp/dist"

run_provider_build RUNNER_INPUT_ORIGIN='command line'
[[ "$build_status" == 2 && ! -s "$build_stdout" && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'RUNNER is not an input'* ]] ||
    fail 'provider build admitted a runner selector'

readonly runner_check_log="$work/runner-build.check.log"
readonly runner_stdout="$work/runner-build.stdout"
readonly runner_stderr="$work/runner-build.stderr"

run_runner_build() {
    : > "$docker_log"
    : > "$runner_check_log"
    : > "$runner_stdout"
    : > "$runner_stderr"
    rm -f -- "$build_retire_log"
    set +e
    env \
        PATH="$test_tools:$PATH" \
        TMPDIR="$build_tmp" \
        IMAGE_PLATFORM=linux/amd64 \
        NETWORK_INTERFACE_INPUT_ORIGIN=undefined NETWORK_INTERFACE_INPUT='' \
        RUNNER_INPUT=test_runner \
        RUNNER_INPUT_ORIGIN='command line' \
        TARGET_INPUT=cpu \
        TARGET_INPUT_ORIGIN='command line' \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_BUILD_RETIRE_LOG="$build_retire_log" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$cpu_id" \
        FAKE_DOCKER_IMAGE_REVISION="$revision" \
        FAKE_DOCKER_RUNNER_REF=test_runner \
        FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.test-runner.v1 \
        FAKE_DOCKER_RUNNER_TARGET=cpu \
        FAKE_RUNNER_CHECK_LOG="$runner_check_log" \
        "$@" \
        "$fixture/scripts/provider-deployment.sh" runner-build \
        > "$runner_stdout" 2> "$runner_stderr"
    runner_build_status=$?
    set -e
}

run_runner_build
mapfile -t build_commands < "$docker_log"
[[ "$runner_build_status" == 0 && ! -s "$runner_stderr" && \
    "$(<"$runner_check_log")" == '--target cpu' && \
    ${#build_commands[@]} -eq 6 && \
    "${build_commands[0]}" == *'run --rm --cidfile '* && \
    "${build_commands[1]}" == *"build --pull=false --network none --platform linux/amd64"* && \
    "${build_commands[1]}" == *"--build-arg RUNNER_TARGET=cpu"* && \
    "${build_commands[1]}" == *"--build-arg RUNNER_REF=test_runner"* && \
    "${build_commands[1]}" == *"--build-arg RUNNER_CONTRACT_ID=fixture.test-runner.v1"* && \
    "${build_commands[1]}" == *"--build-arg SOURCE_REVISION=$revision"* && \
    "${build_commands[1]}" == *"--build-arg IMAGE_INPUT_ID=$cpu_id"* && \
    "${build_commands[1]}" == *'--file models/test_runner/runner/Dockerfile.runner -'* && \
    "${build_commands[4]}" == "tag sha256:0000000000000000000000000000000000000000000000000000000000000001 $runner_reference" && \
    "$(<"$runner_stdout")" == \
        "built and verified $runner_reference image=sha256:0000000000000000000000000000000000000000000000000000000000000001 revision=$revision inputs=$cpu_id" ]] ||
    { printf 'runner status: %s\n' "$runner_build_status" >&2; cat "$runner_stderr" "$docker_log" >&2; fail 'runner build did not publish and verify its exact selected target'; }
[[ -f "$build_retire_log" ]] || fail 'runner build did not retire images after releasing its lock'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'runner stream capture was not removed'

run_runner_build FAKE_IMAGE_RETIRE_STATUS=7
[[ "$runner_build_status" == 0 && -f "$build_retire_log" && \
    "$(<"$runner_stdout")" == *'built and verified'* && \
    "$(<"$runner_stderr")" == *'retirement did not complete'* ]] ||
    fail 'retirement failure changed the completed runner build outcome'

run_runner_build FAKE_RUNNER_CHECK_STATUS=7
[[ "$runner_build_status" == 7 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == \
        *'No runner image build or disposable runner service was started'* ]] ||
    fail 'runner build did not preserve its input-check failure'

run_runner_build FAKE_RUNNER_CHECK_STATUS=124
[[ "$runner_build_status" == 124 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == *'status 124'* && \
    "$(<"$runner_stderr")" == *'outer deadline 10m'* ]] ||
    fail 'runner build did not explain its bounded input-check failure'

run_runner_build \
    FAKE_RUNNER_CHECK_MUTATE_PATH="$fixture/unrelated.txt"
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == *'uncommitted or untracked changes'* ]] ||
    fail 'runner build admitted checkout drift after its input check'
git -C "$fixture" restore -- unrelated.txt

run_runner_build FAKE_DOCKER_BUILD_STATUS=124
mapfile -t build_commands < "$docker_log"
[[ "$runner_build_status" == 124 && ! -f "$build_retire_log" && ! -s "$runner_stdout" && \
    ${#build_commands[@]} -eq 2 && \
    "$(<"$runner_stderr")" == *'no new input tag was published'* && \
    "$(<"$runner_stderr")" == *'outer deadline 6h'* ]] ||
    fail 'runner build did not preserve its six-hour deadline failure'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'runner stream capture was not removed'

run_runner_build FAKE_DOCKER_RUNNER_TARGET=cuda
mapfile -t build_commands < "$docker_log"
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    ${#build_commands[@]} -eq 3 && \
    "$(<"$runner_stderr")" == *'requires target cpu'* ]] ||
    fail 'runner build accepted an image with the wrong target label'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'runner stream capture was not removed'

run_runner_build FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.other-contract.v1
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    "$(<"$runner_stderr")" == *'requires contract fixture.test-runner.v1'* ]] ||
    fail 'runner build accepted an image with the wrong contract label'

write_fixture models/test_runner/magnet_runner_contracts/runner_test_runner/identity.py \
    $'RUNNER_REF = "other_runner"\nRUNNER_CONTRACT_ID = "fixture.test-runner.v1"\nRUNNER_IMAGE_ENVIRONMENT = "E01_RUNNER_IMAGE_REF"\nRUNNER_GPU_DEVICE_ENVIRONMENT = "E01_GPU_DEVICE"\n'
commit_fixture 'mismatch runner identity' >/dev/null
run_runner_build
[[ "$runner_build_status" == 2 && ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == *'captured identity selects other_runner'* ]] ||
    fail 'runner build admitted a captured identity for another runner'
write_fixture models/test_runner/magnet_runner_contracts/runner_test_runner/identity.py \
    $'RUNNER_REF = "test_runner"\nRUNNER_CONTRACT_ID = "fixture.test-runner.v1"\nRUNNER_IMAGE_ENVIRONMENT = "E01_RUNNER_IMAGE_REF"\nRUNNER_GPU_DEVICE_ENVIRONMENT = "E01_GPU_DEVICE"\n'
revision=$(commit_fixture 'restore runner identity')

run_runner_build FAKE_RUNNER_CHECK_COMMIT_REPO="$fixture"
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == \
        *'revision changed while the selected runner inputs were checked'* ]] ||
    fail 'runner build admitted a different clean revision after its input check'

readonly config_stdout="$work/deployment-config.stdout"
readonly config_stderr="$work/deployment-config.stderr"
readonly e01_runner_image_env=E01_RUNNER_IMAGE_REF
readonly e01_gpu_env=E01_GPU_DEVICE
readonly e01_binding_env=E01_BINDING_CONFIG_PATH
readonly e01_secret_env=E01_SECRET_ROOT
readonly other_runner_image_env=OTHER_RUNNER_IMAGE_REF
readonly other_gpu_env=OTHER_GPU_DEVICE
readonly other_binding_env=OTHER_BINDING_CONFIG_PATH
readonly other_secret_env=OTHER_SECRET_ROOT
readonly embedded_binding_env=EMBEDDED_FIXTURE_BINDING_CONFIG_PATH
readonly embedded_secret_env=EMBEDDED_FIXTURE_SECRET_ROOT
readonly cpu_variables=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nE01_RUNNER_IMAGE_REF true\nIMAGE_PLATFORM true\n'
readonly cuda_variables=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nE01_GPU_DEVICE true\nE01_RUNNER_IMAGE_REF true\nIMAGE_PLATFORM true\n'
readonly two_implementation_variables=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nE01_RUNNER_IMAGE_REF true\nOTHER_GPU_DEVICE true\nOTHER_RUNNER_IMAGE_REF true\nIMAGE_PLATFORM true\n'
readonly provider_echo_names="PROVIDER_IMAGE_REF $e01_runner_image_env \
PROVIDER_DEPLOYMENT $e01_gpu_env \
PROVIDER_CONFIG_PATH $e01_binding_env PROVIDER_SIGNING_CREDENTIAL_PATH \
$e01_secret_env"
readonly two_implementation_echo_names="$e01_runner_image_env \
$other_runner_image_env $e01_gpu_env $other_gpu_env $e01_binding_env \
$other_binding_env $e01_secret_env $other_secret_env"
readonly mixed_implementation_echo_names="$e01_runner_image_env \
$e01_gpu_env $e01_binding_env $embedded_binding_env $e01_secret_env \
$embedded_secret_env"

run_named_deployment_action() {
    local action=$1 stdout=$2 stderr=$3
    shift 3
    set +e
    env \
        PATH="$test_tools:$PATH" IMAGE_PLATFORM=linux/amd64 \
        DEPLOYMENT_INPUT=test DEPLOYMENT_INPUT_ORIGIN='command line' \
        DOCKER_HOST="unix://$work/fake-docker.sock" \
        MAGNET_DOCKER_ENDPOINT="unix://$work/fake-docker.sock" \
        XDG_RUNTIME_DIR="$work/runtime" \
        RUNNER_INPUT_ORIGIN=undefined TARGET_INPUT_ORIGIN=undefined \
        GPU_DEVICE_INPUT_ORIGIN=undefined \
        PROVIDER_LOCALHOST=0 "$@" \
        "$fixture/scripts/provider-deployment.sh" "$action" \
        > "$stdout" 2> "$stderr"
    deployment_action_status=$?
    set -e
}

run_deployment_config() {
    local preview_revision preview_product preview_id
    preview_revision="$(git -C "$fixture" rev-parse HEAD)"
    preview_product="$(python3 -B -P "$fixture/scripts/toml-to-bash.py" string "$fixture/config/deployments/test/deployment.toml" product_id)" || preview_product=default
    preview_id="$(input_id "$preview_revision" provider "$preview_product" 2>/dev/null)" || preview_id=$provider_id
    : > "$docker_log"
    : > "$config_stdout"
    : > "$config_stderr"
    run_named_deployment_action config "$config_stdout" "$config_stderr" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$preview_id" FAKE_DOCKER_IMAGE_REVISION="$preview_revision" \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$provider_echo_names" \
        "$@"
    config_status=$deployment_action_status
}

# A preview resolves the provider image, freezes selected inputs and removes its private staging.
write_fixture unrelated.txt $'dirty preview\n'
run_deployment_config
mapfile -t config_commands < <(sed -n '/^compose .* config/p' "$docker_log")
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    ${#config_commands[@]} -eq 2 && \
    "${config_commands[0]}" == \
        *"-f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml config --variables"* && \
    "${config_commands[1]}" == \
        *"-p magnet-deploy-provider-test --project-directory $fixture -f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml -f $fixture/compose/provider.yml -f $fixture/models/e_01_jvae_nmrexp/provider/provider.compose.yml -f $fixture/compose/provider-deployment.yml -f "*"/config/delivery.compose.json config"* && \
    "$(<"$config_stdout")" == *"PROVIDER_IMAGE_REF=sha256:0000000000000000000000000000000000000000000000000000000000000001"* && \
    "$(<"$config_stdout")" == *"$e01_runner_image_env=$runner_reference"* && \
    "$(<"$config_stdout")" == *"PROVIDER_DEPLOYMENT=test"* && \
    "$(<"$config_stdout")" == *"PROVIDER_CONFIG_PATH=$fixture/secrets/deployments/test/bundles/generation-"*"/config/provider.toml"* && \
    "$(<"$config_stdout")" == *"$e01_binding_env=$fixture/secrets/deployments/test/bundles/generation-"*"/config/implementations/e01.toml"* && \
    "$(<"$config_stdout")" == *"PROVIDER_SIGNING_CREDENTIAL_PATH=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/provider.signing.private.json"* && \
    "$(<"$config_stdout")" == *"$e01_secret_env=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/implementations/e01"* ]] ||
    fail "deployment config did not atomically project its exact committed inputs: $(<"$config_stderr")"
[[ -z "$(find "$fixture/secrets/deployments/test/bundles" -mindepth 1 -print -quit)" ]] ||
    fail 'successful preview retained its private input staging'
run_deployment_config FAKE_DOCKER_IDENTITY_RUN_STATUS=23
[[ "$config_status" == 2 && ! -s "$config_stdout" && \
    "$(<"$config_stderr")" == *'creation of probe magnet-deploy-provider-test-input-identity may still be pending'* && \
    "$(<"$config_stderr")" == *'Rerun the same provider deployment operation to reconcile it.'* ]] ||
    fail "ambiguous identity-probe failure was not preserved (status=$config_status; stderr=$(<"$config_stderr"))"
run_deployment_config FAKE_IDENTITY_RETIREMENT_STATUS=2
[[ "$config_status" == 2 && ! -s "$config_stdout" && \
    "$(<"$config_stderr")" == *'host process did not retire'* && \
    "$(<"$config_stderr")" == *'No deployment inputs were staged'* ]] ||
    fail 'unconfirmed identity-probe process retirement allowed input staging'
run_deployment_config FAKE_DELIVERY_MUTATE_DEFINITION=1
[[ "$config_status" == 0 && "$(<"$fixture/secrets/deployments/test/api.toml")" == 'definition = "changed"' ]] ||
    fail 'preview did not freeze the captured definition across source mutation'
assert_file_contains "$docker_log" "dst=/grants$fixture/selected-credential.json,readonly" \
    'freeze did not receive the exact selected credential grant'
assert_file_contains "$docker_log" "dst=/grants$fixture/selected-ca.crt,readonly" \
    'freeze did not receive the exact selected CA grant'
assert_file_excludes "$docker_log" '/unselected/' 'helper received an unselected trust input'
printf '%s\n' 'definition = "captured"' > "$fixture/secrets/deployments/test/api.toml"
chmod 0600 "$fixture/secrets/deployments/test/api.toml"

git -C "$fixture" restore -- unrelated.txt

run_deployment_config \
    RUNNER_INPUT_ORIGIN='command line' RUNNER_INPUT=other_runner
[[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
    "$(<"$config_stderr")" == *"RUNNER is not an input to repository operation 'config'"* ]] ||
    fail 'deployment config accepted a product-owned runner selector'

cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets-cuda.toml" \
    "$fixture/config/deployments/test/deployment.toml"
run_deployment_config FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cuda_variables"
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    "$(<"$config_stdout")" == *"$e01_runner_image_env=$cuda_reference"* && \
    "$(<"$config_stdout")" == \
        *"$e01_gpu_env=GPU-11111111-2222-3333-4444-555555555555"* ]] ||
    fail 'deployment config did not project the target-declared GPU input'
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets.toml" \
    "$fixture/config/deployments/test/deployment.toml"

run_deployment_config TARGET_INPUT_ORIGIN='command line'
[[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
    "$(<"$config_stderr")" == *"TARGET is not an input"* ]] ||
    fail 'deployment config accepted command-line target authority'

run_deployment_config GPU_DEVICE_INPUT_ORIGIN='command line'
[[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
    "$(<"$config_stderr")" == *"GPU_DEVICE is not an input"* ]] ||
    fail 'deployment config accepted command-line GPU authority'

run_deployment_config FAKE_DOCKER_COMPOSE_CONFIG_STATUS=7
[[ "$config_status" == 7 && ! -s "$config_stdout" ]] ||
    fail 'failed deployment config published a partial preview'

run_deployment_config FAKE_DOCKER_COMPOSE_VARIABLES_STATUS=7
[[ "$config_status" == 7 && ! -s "$config_stdout" ]] ||
    fail 'runner-input inspection failure lost deployment-preview context'

select_two_implementation_deployment() {
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/provider-deployment-two-implementations.toml" \
        "$fixture/products/default/provider-deployment.toml"
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets-two-implementations.toml" \
        "$fixture/config/deployments/test/deployment.toml"
}

select_mixed_deployment() {
    cp -- "$source_root/repository_checks/fixtures/provider-products/mixed.toml" \
        "$fixture/products/default/provider-deployment.toml"
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets.toml" \
        "$fixture/config/deployments/test/deployment.toml"
}

select_runnerless_deployment() {
    # This fixture switches both the default and explicitly named product to
    # a runnerless declaration; unrelated products remain independent.
    cp -- "$source_root/repository_checks/fixtures/provider-products/runnerless.toml" \
        "$fixture/products/default/provider-deployment.toml"
    mkdir -p "$fixture/products/runnerless_fixture/provider"
    cp -- "$source_root/repository_checks/fixtures/provider-products/runnerless.toml" \
        "$fixture/products/runnerless_fixture/provider-deployment.toml"
    cp -- "$fixture/products/default/provider/product.py" \
        "$fixture/products/default/provider/pyproject.toml" \
        "$fixture/products/runnerless_fixture/provider/"
    write_fixture products/runnerless_fixture/provider/image-inputs.txt \
        $'products/runnerless_fixture/provider/product.py\nproducts/runnerless_fixture/provider/pyproject.toml\n'
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets-runnerless.toml" \
        "$fixture/config/deployments/test/deployment.toml"
}

select_two_implementation_deployment
duplicate_manifest_cases=(
    $'implementation_ref = "e01"\nrunner_ref = "other_runner"\n'
    'repeats implementation ref: e01'
    $'implementation_ref = "other"\nrunner_ref = "test_runner"\n'
    'repeats runner ref: test_runner'
)
for ((case_index = 0; case_index < ${#duplicate_manifest_cases[@]}; case_index += 2)); do
    write_fixture models/other/provider/deployment.toml \
        "${duplicate_manifest_cases[case_index]}"
    run_deployment_config
    [[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
        "$(<"$config_stderr")" == *"${duplicate_manifest_cases[case_index + 1]}"* ]] ||
        fail 'provider product accepted duplicate implementation authority'
done
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/implementation-deployment-other.toml" \
    "$fixture/models/other/provider/deployment.toml"

two_implementation_revision=$(commit_fixture 'select two fixture implementations')
two_provider_id=$(input_id "$two_implementation_revision" provider)
mkdir "$work/provider-two-implementations"
"$fixture/scripts/image-build-inputs.sh" materialize provider \
    "$two_implementation_revision" linux/amd64 \
    "$work/provider-two-implementations" >/dev/null
[[ "$two_provider_id" != "$provider_id" ]] ||
    fail 'selecting another implementation did not alter provider inputs'
list_context_paths "$work/provider-two-implementations" "$work/provider-two-paths"
comm -13 "$work/provider-singleton-paths" "$work/provider-two-paths" \
    > "$work/provider-added-paths"
comm -23 "$work/provider-singleton-paths" "$work/provider-two-paths" \
    > "$work/provider-removed-paths"
printf '%s\n' \
    models/other/provider/binding.py \
    models/other/provider/deployment.toml \
    models/other/pyproject.toml > "$work/expected-paths"
[[ ! -s "$work/provider-removed-paths" ]] && \
    diff -u "$work/expected-paths" "$work/provider-added-paths" ||
    fail 'provider context omitted a selected implementation closure'
two_e01_id=$(input_id "$two_implementation_revision" runner test_runner cpu)
two_e01_reference="$(
    "$fixture/scripts/local-image-reference.sh" \
        runner "$two_e01_id" test_runner cpu
)"
other_id=$(input_id "$two_implementation_revision" runner other_runner edge)
other_reference="$(
    "$fixture/scripts/local-image-reference.sh" \
        runner "$other_id" other_runner edge
)"

run_deployment_config \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$two_implementation_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$two_implementation_echo_names"
mapfile -t config_commands < <(sed -n '/^compose .* config/p' "$docker_log")
two_config_output="$(<"$config_stdout")"
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    ${#config_commands[@]} -eq 3 && \
    "${config_commands[0]}" == *"models/test_runner/runner/targets/cpu/serve.compose.yml config --variables"* && \
    "${config_commands[1]}" == *"models/other_runner/runner/targets/edge/serve.compose.yml config --variables"* && \
    "${config_commands[2]}" == \
        *"-f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml -f $fixture/models/other_runner/runner/serve.compose.yml -f $fixture/models/other_runner/runner/targets/edge/serve.compose.yml -f $fixture/compose/provider.yml -f $fixture/models/e_01_jvae_nmrexp/provider/provider.compose.yml -f $fixture/models/other/provider/provider.compose.yml -f $fixture/compose/provider-deployment.yml -f "*"/config/delivery.compose.json config"* && \
    "$two_config_output" == *"$e01_runner_image_env=$two_e01_reference"* && \
    "$two_config_output" == *"$other_runner_image_env=$other_reference"* && \
    "$two_config_output" == *"$e01_gpu_env="$'\n'* && \
    "$two_config_output" == *"$other_gpu_env=GPU-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"* && \
    "$two_config_output" == *"$other_binding_env=$fixture/secrets/deployments/test/bundles/generation-"*"/config/implementations/other.toml"* && \
    "$two_config_output" == *"$other_secret_env=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/implementations/other"* ]] ||
    fail 'deployment config did not render every implementation in product order'

select_mixed_deployment
mixed_revision=$(commit_fixture 'select mixed runner-backed and embedded fixture implementations')
mixed_provider_id=$(input_id "$mixed_revision" provider)
mkdir "$work/provider-mixed"
"$fixture/scripts/image-build-inputs.sh" materialize provider \
    "$mixed_revision" linux/amd64 "$work/provider-mixed" >/dev/null
list_context_paths "$work/provider-mixed" "$work/provider-mixed-paths"
comm -13 "$work/provider-singleton-paths" "$work/provider-mixed-paths" \
    > "$work/provider-added-paths"
comm -23 "$work/provider-singleton-paths" "$work/provider-mixed-paths" \
    > "$work/provider-removed-paths"
printf '%s\n' \
    models/embedded_fixture/provider/deployment.toml \
    models/embedded_fixture/provider/embedded_fixture.toml.example \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/about/hello.md \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/analysis_failure_policy.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/analysis_failure_policy.toml \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/binding.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/binding_config_v1.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/identity.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/runtime_owner.py \
    models/embedded_fixture/provider/provider.compose.yml \
    models/embedded_fixture/pyproject.toml > "$work/expected-paths"
[[ "$mixed_provider_id" != "$provider_id" && \
    ! -s "$work/provider-removed-paths" ]] && \
    diff -u "$work/expected-paths" "$work/provider-added-paths" ||
    fail 'provider context omitted the runnerless implementation closure'

run_deployment_config \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names"
mapfile -t config_commands < <(sed -n '/^compose .* config/p' "$docker_log")
mixed_config_output="$(<"$config_stdout")"
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    ${#config_commands[@]} -eq 2 && \
    "${config_commands[0]}" == *"models/test_runner/runner/targets/cpu/serve.compose.yml config --variables"* && \
    "${config_commands[1]}" == \
        *"-f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml -f $fixture/compose/provider.yml -f $fixture/models/e_01_jvae_nmrexp/provider/provider.compose.yml -f $fixture/models/embedded_fixture/provider/provider.compose.yml -f $fixture/compose/provider-deployment.yml -f "*"/config/delivery.compose.json config"* && \
    "$mixed_config_output" == *"$e01_runner_image_env=$two_e01_reference"* && \
    "$mixed_config_output" == *"$embedded_binding_env=$fixture/secrets/deployments/test/bundles/generation-"*"/config/implementations/embedded_fixture.toml"* && \
    "$mixed_config_output" == *"$embedded_secret_env=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/implementations/embedded_fixture"* && \
    "$mixed_config_output" != *'EMBEDDED_FIXTURE_RUNNER_IMAGE_REF'* && \
    "$mixed_config_output" != *'EMBEDDED_FIXTURE_GPU_DEVICE'* ]] ||
    fail 'mixed deployment did not render the runnerless provider contribution without runner inputs'

write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations.embedded_fixture]\ntarget = []\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'implementation without a runner requirement: embedded_fixture'* ]] ||
    fail 'deployment targets accepted a runnerless implementation'

write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations.foreign]\ntarget = []\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'foreign implementation: foreign'* ]] ||
    fail 'deployment targets interpreted a foreign implementation body'

write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations]\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'do not match the runner-backed provider implementations'* ]] ||
    fail 'deployment targets accepted a missing runner-backed implementation'

select_runnerless_deployment
commit_fixture 'capture runnerless preview product' >/dev/null
write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "runnerless_fixture"\n\n[implementations.""]\ntarget = "cpu"\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'keys cannot represent empty table keys'* ]] ||
    fail 'runnerless deployment targets accepted an empty implementation key'

cp -- "$source_root/repository_checks/fixtures/image-build-inputs/provider-deployment.toml" \
    "$fixture/products/default/provider-deployment.toml"
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets.toml" \
    "$fixture/config/deployments/test/deployment.toml"
commit_fixture 'restore singleton deployment fixture' >/dev/null

provider_image_id="sha256:$(printf '1%.0s' {1..64})"
runner_image_id="sha256:$(printf '2%.0s' {1..64})"
cp -- "$source_root/repository_checks/fixtures/fake-image-identity-resolver.sh" \
    "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
commit_fixture 'install deployment-up image fixture' >/dev/null
readonly up_stdout="$work/deployment-up.stdout"
readonly up_stderr="$work/deployment-up.stderr"
readonly runner_container_id="$(printf 'a%.0s' {1..64})"
readonly provider_container_id="$(printf 'b%.0s' {1..64})"
readonly retired_runner_container_id="$(printf 'd%.0s' {1..64})"
readonly singleton_runner_images="test_runner=$runner_image_id"
readonly singleton_running_containers=$'runner-e01='"$runner_container_id"$'\nprovider='"$provider_container_id"
readonly singleton_container_images="$runner_container_id=$runner_image_id
$provider_container_id=$provider_image_id"
readonly owned_retired_topology=$'provider\tFalse\t'"$provider_container_id"$'\t'"$fixture"$'\ttest\nrunner\tFalse\t'"$retired_runner_container_id"$'\t'"$fixture"$'\ttest'
readonly malformed_owned_topology=$'runner/[old]\tFalse\t'"$retired_runner_container_id"$'\t'"$fixture"$'\ttest'
run_deployment_up() {
    : > "$docker_log"
    run_named_deployment_action up "$up_stdout" "$up_stderr" \
        XDG_RUNTIME_DIR="$work/runtime" \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_ROUTE_CHECKOUT="$fixture" \
        FAKE_VOLUME_SELECTED_PATH="$work/route-project" \
        FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
        FAKE_RUNNER_IMAGE_IDS="$singleton_runner_images" \
        FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$provider_contract_inventory" \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$provider_echo_names" \
        FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\nrunner-e01\n' \
        FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\nrunner-session-e01\n' \
        FAKE_DOCKER_RUNNING_CONTAINERS="$singleton_running_containers" \
        FAKE_DOCKER_CONTAINER_IMAGES="$singleton_container_images" "$@"
    up_status=$deployment_action_status
}

run_deployment_up FAKE_INITIAL_NAMESPACE_STATUS=1
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'Cannot determine provider identity probe identities'* && \
    "$(<"$up_stderr")" == *'before the identity probe was created'* && \
    "$(<"$up_stderr")" == *'No deployment inputs were staged.'* ]] ||
    fail 'an unqualified map-reader namespace created or admitted a provider identity probe'
assert_file_excludes "$docker_log" 'run --detach' \
    'an unqualified map-reader namespace created an identity probe'

run_deployment_up FAKE_DELIVERY_FREEZE_STATUS=7
[[ "$up_status" == 7 && ! -s "$up_stdout" && \
    "$(<"$up_stderr")" == *'selected provider inputs could not be frozen'* ]] ||
    fail 'failed input freezing did not preserve its refusal before replacement'
assert_file_excludes "$docker_log" ' stop provider' \
    'failed input freezing stopped the incumbent provider'
assert_file_excludes "$docker_log" ' up -d ' \
    'failed input freezing started deployment services'
[[ -z "$(find "$fixture/secrets/deployments/test/bundles" -mindepth 1 -print -quit)" ]] ||
    fail 'a retired failed freezer left unpublished inputs'

for missing_shared_volume in fixture-proxy-socket fixture-outbox-socket; do
    run_deployment_up FAKE_SHARED_VOLUME_MISSING="$missing_shared_volume"
    [[ "$up_status" != 0 && "$(<"$up_stderr")" == *'selected shared volume is unavailable'* ]] ||
        fail 'a missing shared socket volume did not refuse provider replacement'
    assert_file_excludes "$docker_log" ' run --name ' \
        'a missing shared socket volume started a one-off validator'
    assert_file_excludes "$docker_log" ' stop --timeout -1 provider' \
        'a missing shared socket volume stopped the incumbent'
done

for missing_shared_volume in fixture-proxy-socket fixture-outbox-socket; do
    run_deployment_up FAKE_SHARED_VOLUME_DISAPPEARS="$missing_shared_volume"
    [[ "$up_status" != 0 && "$(<"$up_stderr")" == *'selected shared volume is unavailable'* ]] ||
        fail 'a shared socket volume lost after startup validation did not refuse the signed read'
    assert_file_contains "$docker_log" ' validate-startup ' 'the disappearing-volume witness did not reach startup validation'
    assert_file_excludes "$docker_log" ' check-api ' 'a missing shared socket volume reached the signed read'
    assert_file_excludes "$docker_log" 'stop --timeout -1 provider' 'a missing shared socket volume stopped the incumbent'
    assert_file_excludes "$docker_log" 'volume create' 'provider validation created a shared volume'
    find "$fixture/secrets/deployments/test/bundles" -mindepth 1 -maxdepth 1 -type d -name 'generation-*' \
        -exec chmod -R u+w {} \; -exec rm -rf {} \;
done

run_deployment_up \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\n'
[[ "$up_status" != 0 && \
    "$(<"$up_stderr")" == *'runner-session-e01 volume'* ]] ||
    fail 'Cannot prove incomplete-runner-topology rejection: the fixture did not return its owning diagnostic.' \
        "$(<"$up_stderr")"
assert_file_excludes "$docker_log" ' run --name ' \
    'topology rejection started the provider validator'
assert_file_excludes "$docker_log" ' stop provider' \
    'topology rejection stopped the incumbent provider'

run_deployment_up \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'runner-session-e01\n'
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'provider-lifetime volume'* ]] ||
    fail 'provider replacement accepted a topology without its shared supervisor lifetime volume'
assert_file_excludes "$docker_log" ' run --name ' \
    'missing lifetime volume reached provider startup validation'
assert_file_excludes "$docker_log" ' stop --timeout ' \
    'missing lifetime volume stopped the incumbent provider'

for lifetime_record in \
    $'magnet-deploy-provider-test_provider-lifetime\tforeign-project\tprovider-lifetime\ttest' \
    $'magnet-deploy-provider-test_provider-lifetime\tmagnet-deploy-provider-test\tforeign-volume\ttest' \
    $'magnet-deploy-provider-test_provider-lifetime\tmagnet-deploy-provider-test\tprovider-lifetime\tforeign-deployment'; do
    run_deployment_up FAKE_DOCKER_VOLUME_OUTPUT="$lifetime_record"
    [[ "$up_status" == 2 && \
        "$(<"$up_stderr")" == *'provider-lifetime is not owned by this deployment'* ]] ||
        fail 'provider replacement accepted a lifetime volume with foreign ownership facts'
    assert_file_excludes "$docker_log" ' run --name ' \
        'foreign lifetime-volume ownership reached provider startup validation'
    assert_file_excludes "$docker_log" ' stop --timeout ' \
        'foreign lifetime-volume ownership stopped the incumbent provider'
done

run_deployment_up FAKE_DOCKER_PS_OUTPUT="$malformed_owned_topology"
[[ "$up_status" != 0 && "$(<"$up_stderr")" == *'malformed'* ]] ||
    fail 'provider replacement accepted a malformed owned service identity'
assert_file_excludes "$docker_log" ' stop provider' \
    'malformed service ownership stopped the incumbent provider'

run_deployment_up \
    FAKE_DOCKER_VOLUME_OUTPUT=$'magnet-deploy-provider-test_provider-lifetime\tmagnet-deploy-provider-test\tprovider-lifetime\ttest' \
    FAKE_DOCKER_COMPOSE_RUN_STATUS=7 \
    FAKE_DOCKER_COMPOSE_RUN_MUTATE_PATH="$fixture/config/deployments/test/provider.toml"
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 7 ]] || fail \
    "provider startup-validation fixture returned $up_status: $(<"$up_stderr")" \
    "fixture status: $(git -C "$fixture" status --short)"
[[ ! -s "$up_stdout" ]] ||
    fail 'provider startup-validation failure wrote stdout'
[[ ${#input_bundles[@]} -eq 1 ]] ||
    fail 'provider replacement did not retain exactly one input generation'
readonly input_bundle=${input_bundles[0]}
assert_file_equals "$input_bundle/config/provider.toml" 'config = 1' \
    'frozen provider config changed after the live config was edited'
assert_file_equals "$input_bundle/secrets/provider.signing.private.json" \
    '{"fixture": true}' 'frozen signing credential changed'
assert_file_equals "$input_bundle/config/implementations/e01.toml" 'e01 = 1' \
    'frozen implementation binding document changed'
assert_file_equals "$input_bundle/config/server-a-ca.crt" 'fixture CA' \
    'frozen selected CA certificate changed'
[[ -f "$input_bundle/secrets/implementations/e01/openai-chat-completions.d/.keep" ]] ||
    fail 'frozen implementation input omitted a directory entry'
assert_file_contains "$input_bundle/compose.yml" "$input_bundle" \
    'frozen Compose does not mount the retained input generation'
assert_file_excludes "$input_bundle/compose.yml" \
    "$fixture/config/deployments/test" \
    'frozen Compose still mounts live provider configuration'
assert_file_excludes "$input_bundle/compose.yml" \
    "$fixture/selected-credential.json" \
    'frozen Compose still mounts the live selected credential'
assert_file_excludes "$input_bundle/compose.yml" \
    "$fixture/secrets/deployments/test/implementations/e01" \
    'frozen Compose still mounts the live implementation input'
assert_file_excludes "$input_bundle/compose.yml" "$fixture/selected-ca.crt" \
    'frozen Compose still mounts the live selected CA certificate'
assert_file_contains "$up_stderr" 'startup validation' \
    'provider validation failure lost its operation context'
assert_file_contains "$up_stderr" 'input bundle retained' \
    'provider validation failure did not report retained inputs'
[[ -z "$(find "$input_bundle/config/provider.toml" \
    "$input_bundle/config/implementations" "$input_bundle/config/server-a-ca.crt" \
    "$input_bundle/secrets" -type f -perm /u+w -print -quit)" && \
    -z "$(find "$input_bundle" -type d -perm /u+w -print -quit)" ]] ||
    fail 'published runtime inputs or directories remain owner-writable'
[[ "$(stat -Lc '%a' -- "$input_bundle/config/deployment.toml")" == 600 && \
    "$(stat -Lc '%a' -- "$input_bundle/compose.yml")" == 400 && \
    "$(stat -Lc '%a' -- "$input_bundle/validation-route.compose.yml")" == 400 ]] ||
    fail 'published host-only deployment snapshots have unexpected permissions'

readonly stale_stage="$fixture/secrets/deployments/test/bundles/.staging.stale"
readonly external_sentinel="$work/external-input-sentinel"
printf 'unchanged\n' > "$external_sentinel"
chmod 0400 "$external_sentinel"
ln -s "$external_sentinel" "$stale_stage"
run_deployment_up \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" ]] ||
    fail "provider replacement did not reach healthy readiness: $(<"$up_stderr")"
assert_file_contains "$docker_log" 'volume inspect --format {{.Name}} fixture-proxy-socket' \
    'provider replacement did not inspect the shared proxy volume'
assert_file_contains "$docker_log" 'volume inspect --format {{.Name}} fixture-outbox-socket' \
    'provider replacement did not inspect the shared outbox volume'
assert_file_excludes "$docker_log" 'up -d --wait --wait-timeout 120 --no-build --pull never api' \
    'provider replacement started a private API proxy'
assert_file_contains "$docker_log" 'validation-route.compose.yml' \
    'signed validation did not use its isolated frozen route snapshot'
validation_start_line=$(first_file_line "$docker_log" 'volume inspect --format {{.Name}} fixture-proxy-socket')
validation_read_line=$(first_file_line "$docker_log" 'check-api /run/config/magnet-provider/provider.toml')
validation_cleanup_line=$(awk -v start="$validation_read_line" 'NR > start && /validation-route[.]compose[.]yml down --volumes --remove-orphans/ {print NR; exit}' "$docker_log")
provider_stop_line=$(first_file_line "$docker_log" 'stop --timeout -1 provider')
[[ -n "$validation_cleanup_line" ]] && (( validation_start_line < validation_read_line && validation_read_line < validation_cleanup_line && validation_cleanup_line < provider_stop_line )) ||
    fail 'shared-volume inspection and validation cleanup did not surround the signed read before incumbent stop'
[[ ${#input_bundles[@]} -eq 1 && ! -e "$input_bundle" && \
    ! -e "$stale_stage" && "$(stat -Lc '%a' "$external_sentinel")" == 400 && \
    "$(<"$external_sentinel")" == unchanged ]] ||
    fail 'healthy provider replacement retained superseded input generations'
assert_file_contains "$up_stdout" "inputs=${input_bundles[0]}" \
    'provider readiness did not identify its retained input generation'
route_container_id=$(printf 'd%.0s' {1..64})
route_status_row=$'service=api\toneoff=False\tdeployment=test\tid='"$route_container_id"$'\timage=fixture\tinputs=\trevision=\ttarget=\tstate=running\tstatus=healthy\tcheckout='"$fixture"
status_old_bundle="$fixture/secrets/deployments/test/bundles/generation-status"
mkdir "$status_old_bundle"
printf 'retained historical API composition\n' > "$status_old_bundle/compose.yml"
route_receipt=$'magnet-deploy-provider-test\tproxy\tfixture\ttest\t'"$status_old_bundle/compose.yml"$'\t'"$provider_image_id"
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="$route_status_row" FAKE_ROUTE_INSPECTION="$route_receipt"
[[ "$deployment_action_status" == 0 && "$(<"$up_stdout")" == *'service=api'* ]] ||
    fail "provider status did not recognize the route in its retained frozen plan: $(<"$up_stderr")"
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="$route_status_row" \
    FAKE_ROUTE_INSPECTION="${route_receipt/$'\tfixture\t'/$'\tforeign\t'}"
[[ "$deployment_action_status" != 0 ]] ||
    fail 'provider status accepted a route container with a foreign binding receipt'
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="${route_status_row/service=api/service=unapproved-name}" \
    FAKE_ROUTE_INSPECTION="$route_receipt" FAKE_ROUTE_SERVICE_NAME=unapproved-name
[[ "$deployment_action_status" != 0 ]] ||
    fail 'provider status accepted a route outside the SDK stable service names'
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="$route_status_row" FAKE_ROUTE_INSPECTION="$route_receipt" \
    FAKE_ROUTE_BAD_DEPENDENCY=1
[[ "$deployment_action_status" != 0 ]] ||
    fail 'provider status accepted a historical API route without its completed initializer'
rm -rf "$status_old_bundle"
provider_stop_line=$(first_file_line "$docker_log" 'stop --timeout -1 provider')
runner_reconciliation_line=$(first_file_line "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-e01')
(( provider_stop_line < runner_reconciliation_line )) ||
    fail 'obsolete owned services were not retired after the provider stopped'

readonly retired_api_bundle="$fixture/secrets/deployments/test/bundles/generation-retire"
readonly retired_api_volume=magnet-deploy-provider-test-route-old
readonly retired_api_receipt="$work/retired-api-volume"
mkdir "$retired_api_bundle"
printf 'retained old composition\n' > "$retired_api_bundle/compose.yml"
run_deployment_up \
    FAKE_OLD_API_VOLUME="$retired_api_volume" \
    FAKE_OLD_API_REMOVED="$retired_api_receipt" \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
[[ "$up_status" == 0 && -f "$retired_api_receipt" && ! -e "$retired_api_bundle" ]] ||
    fail 'provider replacement did not retire the unused old API volume before pruning its frozen inputs'
assert_file_excludes "$docker_log" 'volume rm fixture-proxy-socket' \
    'old API retirement attempted to remove the shared proxy socket'
assert_file_excludes "$docker_log" 'volume rm fixture-outbox-socket' \
    'old API retirement attempted to remove the shared outbox socket'

rm -f "$retired_api_receipt"
mkdir "$retired_api_bundle"
printf 'retained old composition\n' > "$retired_api_bundle/compose.yml"
run_deployment_up \
    FAKE_OLD_API_VOLUME=magnet-deploy-provider-test-route-fixture \
    FAKE_CURRENT_EXTERNAL_VOLUME=magnet-deploy-provider-test-route-fixture \
    FAKE_OLD_API_REMOVED="$retired_api_receipt" \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
[[ "$up_status" == 0 && ! -e "$retired_api_receipt" && ! -e "$retired_api_bundle" ]] ||
    fail 'provider replacement removed an API volume still used by the selected plan'

for retirement_failure in borrower foreign inspect replaced remove remove-after interrupt; do
    rm -f "$retired_api_receipt"
    mkdir "$retired_api_bundle"
    printf 'retained old composition\n' > "$retired_api_bundle/compose.yml"
    retirement_settings=()
    case "$retirement_failure" in
        borrower) retirement_settings+=(FAKE_OLD_API_BORROWER=1) ;;
        foreign) retirement_settings+=(FAKE_OLD_API_OWNER=foreign-project) ;;
        inspect) retirement_settings+=(FAKE_OLD_API_INSPECT_STATUS=7) ;;
        replaced)
            rm -f "$work/old-api-inspected"
            retirement_settings+=(FAKE_OLD_API_SWAP=1 FAKE_OLD_API_INSPECTED="$work/old-api-inspected")
            ;;
        remove) retirement_settings+=(FAKE_DOCKER_VOLUME_RM_STATUS=7) ;;
        remove-after) retirement_settings+=(FAKE_DOCKER_VOLUME_RM_STATUS=7 FAKE_OLD_API_REMOVE_AFTER=1) ;;
        interrupt) retirement_settings+=(FAKE_DOCKER_VOLUME_RM_STATUS=130 FAKE_OLD_API_REMOVE_AFTER=1) ;;
    esac
    run_deployment_up \
        FAKE_OLD_API_VOLUME="$retired_api_volume" \
        FAKE_OLD_API_REMOVED="$retired_api_receipt" \
        FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
        FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
        "${retirement_settings[@]}"
    [[ "$up_status" != 0 && -d "$retired_api_bundle" && \
        "$(<"$up_stderr")" == *'new provider may already be serving'* ]] ||
        fail "old API retirement did not retain ownership evidence after $retirement_failure"
    if [[ "$retirement_failure" == remove-after || "$retirement_failure" == interrupt ]]; then
        [[ -f "$retired_api_receipt" && "$(<"$up_stderr")" == *'may have been removed'* ]] ||
            fail 'old API retirement lost the uncertain removal effect'
        if [[ "$retirement_failure" == interrupt && "$up_status" != 130 ]]; then
            fail 'old API retirement lost the interrupted exit status'
        fi
    else
        [[ ! -f "$retired_api_receipt" ]] ||
            fail "old API retirement removed a volume after $retirement_failure"
    fi
    assert_file_excludes "$docker_log" 'volume rm fixture-proxy-socket' \
        'old API retirement attempted to remove the shared proxy socket'
    assert_file_excludes "$docker_log" 'volume rm fixture-outbox-socket' \
        'old API retirement attempted to remove the shared outbox socket'
    if [[ "$retirement_failure" == replaced ]]; then
        assert_file_contains "$up_stderr" 'changed during inspection' \
            'old API replacement lost its ownership-change diagnosis'
    fi
    rm -rf "$retired_api_bundle"
done

mkdir "$retired_api_bundle"
run_deployment_up \
    FAKE_OLD_API_VOLUME="$retired_api_volume" \
    FAKE_OLD_API_REMOVED="$retired_api_receipt" \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
[[ "$up_status" != 0 && -d "$retired_api_bundle" && \
    "$(<"$up_stderr")" == *'retained deployment plan is missing'* ]] ||
    fail 'old API retirement discarded a generation with missing ownership evidence'
rmdir "$retired_api_bundle"

for stop_status in 124 130 143; do
    run_deployment_up \
        FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
        FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
        FAKE_DOCKER_STOP_STATUS="$stop_status"
    [[ "$up_status" == "$stop_status" ]] ||
        fail 'unconfirmed provider stop lost its timeout or interruption status'
    assert_file_contains "$docker_log" 'stop --timeout -1 provider' \
        'provider replacement requested a finite force-kill timeout'
    if grep -F "compose -p magnet-deploy-provider-test --project-directory $fixture " "$docker_log" | grep -F ' up -d ' >/dev/null; then
        fail 'unconfirmed provider stop allowed production replacement containers to start'
    fi
    assert_file_contains "$up_stderr" 'may still be draining' \
        'unconfirmed provider stop omitted its retained-drain uncertainty'
done

run_deployment_up FAKE_DOCKER_COMPOSE_UP_STATUS=7
[[ "$up_status" == 7 && "$(<"$up_stderr")" == *'runner reconciliation did not complete'* ]] ||
    fail 'failed runner reconciliation lost its stopped-provider diagnosis'
assert_file_contains "$docker_log" ' check-api ' 'runner reconciliation preceded the signed candidate read'
assert_file_excludes "$docker_log" '--force-recreate provider' 'failed runner reconciliation started the provider'

run_deployment_up FAKE_DOCKER_DOWN_STATUS=7
[[ "$up_status" != 0 ]] || fail 'unconfirmed validation route cleanup allowed provider replacement'
assert_file_excludes "$docker_log" 'stop --timeout -1 provider' 'unconfirmed validation route cleanup stopped the incumbent'
[[ -n "$(find "$fixture/secrets/deployments/test/bundles" -name validation-route.compose.yml -print -quit)" ]] ||
    fail 'unconfirmed route cleanup discarded its retained generation'

run_deployment_up FAKE_VALIDATION_FOREIGN=1
[[ "$up_status" != 0 ]] || fail 'foreign validation-project container was accepted for cleanup'
assert_file_excludes "$docker_log" ' down --volumes --remove-orphans' 'foreign validation-project container reached removal'
assert_file_excludes "$docker_log" 'stop --timeout -1 provider' 'foreign validation-project container stopped the incumbent'

readonly orphan_generation="$fixture/secrets/deployments/test/bundles/generation-orphan"
mkdir "$orphan_generation"
for orphan_case in borrower inspection; do
    if [[ "$orphan_case" == borrower ]]; then
        run_deployment_up FAKE_VALIDATION_ORPHAN=1
    else
        run_deployment_up FAKE_VALIDATION_INSPECTION_STATUS=7
    fi
    [[ "$up_status" != 0 && -d "$orphan_generation" ]] ||
        fail "missing validation snapshot with $orphan_case was not retained"
    assert_file_excludes "$docker_log" 'stop --timeout -1 provider' \
        "missing validation snapshot with $orphan_case stopped the incumbent"
done
rmdir "$orphan_generation"

for stopped_record in $'running\t0\tfalse' $'exited\t137\tfalse' $'exited\t0\ttrue'; do
    run_deployment_up \
        FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
        FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
        FAKE_DOCKER_STOPPED_STATE_OUTPUT="$stopped_record"
    [[ "$up_status" != 0 ]] || fail 'unproved provider drain allowed replacement'
    if grep -F "compose -p magnet-deploy-provider-test --project-directory $fixture " "$docker_log" | grep -F ' up -d ' >/dev/null; then
        fail 'unproved provider drain allowed production runner reconciliation or replacement'
    fi
done

run_deployment_up \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
    FAKE_IMAGE_RETIRE_STATUS=7
[[ "$up_status" == 0 ]] || fail 'image-retirement failure changed successful deployment status'
assert_file_contains "$up_stdout" 'Provider deployment ready:' 'retirement failure lost successful readiness evidence'
assert_file_contains "$up_stderr" 'Provider deployment is ready' 'retirement failure claimed the deployment failed'
assert_file_contains "$up_stderr" 'packages/images/retire' 'retirement failure omitted its separate recovery command'

select_two_implementation_deployment
commit_fixture 'exercise two-implementation replacement' >/dev/null
other_runner_image_id="sha256:$(printf '3%.0s' {1..64})"
other_container_id="$(printf 'c%.0s' {1..64})"
two_runner_images="test_runner=$runner_image_id
other_runner=$other_runner_image_id"
two_running_containers="runner-e01=$runner_container_id
runner-other=$other_container_id
provider=$provider_container_id"
two_container_images="$runner_container_id=$runner_image_id
$other_container_id=$other_runner_image_id
$provider_container_id=$provider_image_id"
two_provider_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},{"implementation_ref":"other","runner_contract_id":"fixture.other-runner.v1","runner_ref":"other_runner"}],"product_id":"default"}'
run_deployment_up \
    FAKE_RUNNER_IMAGE_IDS="$two_runner_images" \
    FAKE_DOCKER_RUNNING_CONTAINERS="$two_running_containers" \
    FAKE_DOCKER_CONTAINER_IMAGES="$two_container_images" \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$two_provider_inventory" \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$two_implementation_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$two_implementation_echo_names" \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\nrunner-e01\nrunner-other\n' \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\nrunner-session-e01\nrunner-session-other\n' \
    FAKE_DOCKER_COMPOSE_CONFIG_MUTATE_PATH="$fixture/config/deployments/test/deployment.toml"
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" && \
    "$(<"$up_stdout")" == *'runners=2'* && ${#input_bundles[@]} -eq 1 && \
    -f "${input_bundles[0]}/config/deployment.toml" && \
    -f "${input_bundles[0]}/config/implementations/other.toml" && \
    -f "${input_bundles[0]}/secrets/implementations/other/batch-credentials.d/.keep" ]] ||
    fail "two-implementation replacement did not retain its complete product inputs: $(<"$up_stderr")"
assert_file_contains "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-e01 runner-other' \
    "provider replacement did not reconcile runners in product order: $(<"$docker_log")"
assert_file_contains "${input_bundles[0]}/compose.yml" \
    "$e01_runner_image_env=$runner_image_id" \
    'frozen composition omitted the exact E01 runner image'
assert_file_contains "${input_bundles[0]}/compose.yml" \
    "$other_runner_image_env=$other_runner_image_id" \
    'frozen composition omitted the exact other runner image'
e01_ps_line=$(first_file_line "$docker_log" \
    'ps -q --no-trunc --status running runner-e01')
e01_inspect_line=$(first_file_line "$docker_log" \
    "inspect --format {{.Image}} $runner_container_id")
other_ps_line=$(first_file_line "$docker_log" \
    'ps -q --no-trunc --status running runner-other')
other_inspect_line=$(first_file_line "$docker_log" \
    "inspect --format {{.Image}} $other_container_id")
provider_up_line=$(first_file_line "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never --force-recreate provider')
(( e01_ps_line < e01_inspect_line && \
    e01_inspect_line < other_ps_line && \
    other_ps_line < other_inspect_line && \
    other_inspect_line < provider_up_line )) ||
    fail 'provider replacement did not verify every runner before provider startup'
retirement_line=$(first_file_line "$docker_log" image-retirement-after-up)
(( provider_up_line < retirement_line )) || fail 'image retirement ran before provider startup completed'
assert_file_excludes "${input_bundles[0]}/config/deployment.toml" \
    'concurrent composition drift' \
    'frozen target selection changed with the live deployment document'

select_mixed_deployment
embedded_record='{"implementation_ref":"embedded_fixture"}'
mixed_provider_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},'"$embedded_record"'],"product_id":"default"}'
mixed_runner_backed_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},{"implementation_ref":"embedded_fixture","runner_contract_id":"fixture.other-runner.v1","runner_ref":"other_runner"}],"product_id":"default"}'
write_fixture models/embedded_fixture/provider/deployment.toml \
    $'implementation_ref = "embedded_fixture"\nrunner_ref = "other_runner"\n'
commit_fixture 'make only the host embedded fixture runner-backed' >/dev/null
run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory"
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'contract inventory does not match'* ]] ||
    fail 'host-only runner requirement was not rejected by product inventory reconciliation'
assert_file_excludes "$docker_log" ' run --name ' \
    'contract-inventory mismatch reached provider startup validation'

cp -- "$source_root/models/embedded_fixture/provider/deployment.toml" \
    "$fixture/models/embedded_fixture/provider/deployment.toml"
commit_fixture 'make the host embedded fixture runnerless again' >/dev/null
run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_runner_backed_inventory"
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'contract inventory does not match'* ]] ||
    fail 'installed-product-only runner requirement was not rejected by host inventory reconciliation'

run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names" \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\nrunner-e01\nrunner-embedded_fixture\n'
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'invented runner-embedded_fixture service'* ]] ||
    fail 'mixed deployment accepted an invented runnerless service'
assert_file_excludes "$docker_log" ' run --name ' \
    'invented runnerless service reached provider startup validation'

run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names" \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\nrunner-session-e01\nrunner-session-embedded_fixture\n'
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'invented runner-session-embedded_fixture volume'* ]] ||
    fail 'mixed deployment accepted an invented runnerless volume'
assert_file_excludes "$docker_log" ' run --name ' \
    'invented runnerless volume reached provider startup validation'

run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" && \
    "$(<"$up_stdout")" == *'runners=1'* && ${#input_bundles[@]} -eq 1 && \
    -f "${input_bundles[0]}/config/implementations/embedded_fixture.toml" && \
    -d "${input_bundles[0]}/secrets/implementations/embedded_fixture" ]] ||
    fail "mixed replacement did not retain runnerless provider inputs: $(<"$up_stderr")"
assert_file_contains "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-e01' \
    'mixed replacement did not reconcile its one declared runner'
assert_file_excludes "$docker_log" \
    'runner-embedded_fixture' \
    'mixed replacement reconciled its runnerless implementation'
assert_file_excludes "${input_bundles[0]}/compose.yml" \
    'EMBEDDED_FIXTURE_RUNNER_IMAGE_REF' \
    'mixed frozen composition invented a runner image input'

select_runnerless_deployment
: > "$work/runnerless-runner-check.log"
FAKE_RUNNER_CHECK_LOG="$work/runnerless-runner-check.log" \
    "$fixture/scripts/check-product-runner-inputs.sh" --product runnerless_fixture
[[ ! -s "$work/runnerless-runner-check.log" ]] ||
    fail 'product runner-input check invoked a runner for a runnerless implementation'
commit_fixture 'exercise provider-only replacement' >/dev/null
# A newly declared product is admitted by its manifest, not a code-maintained
# list of products. Deliberately withhold the wheelhouse after admission so the
# check can prove no source capture or Docker effect began.
run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=runnerless_fixture \
    WHEELHOUSE_INPUT_ORIGIN=undefined WHEELHOUSE_INPUT=''
[[ "$build_status" == 2 && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'WHEELHOUSE must be set on the make command line'* ]] ||
    fail 'declared runnerless product was rejected before ordinary build input admission'
runnerless_provider_inventory='{"implementations":['"$embedded_record"'],"product_id":"runnerless_fixture"}'
run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$runnerless_provider_inventory" \
    FAKE_RUNNER_IMAGE_IDS='' \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nIMAGE_PLATFORM true\n' \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$embedded_binding_env $embedded_secret_env" \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\n' \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\n' \
    FAKE_DOCKER_RUNNING_CONTAINERS="provider=$provider_container_id" \
    FAKE_DOCKER_CONTAINER_IMAGES="$provider_container_id=$provider_image_id" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" && \
    "$(<"$up_stdout")" == *'runners=0'* && ${#input_bundles[@]} -eq 1 && \
    -f "${input_bundles[0]}/config/implementations/embedded_fixture.toml" && \
    -d "${input_bundles[0]}/secrets/implementations/embedded_fixture" ]] ||
    fail "provider-only replacement did not reach healthy startup: $(<"$up_stderr")"
assert_file_excludes "$docker_log" 'models/test_runner/runner' \
    'provider-only replacement inspected runner Compose inputs'
assert_file_excludes "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-' \
    'provider-only replacement attempted runner reconciliation'
assert_file_contains "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never --force-recreate provider' \
    'provider-only replacement did not reach provider startup'
select_two_implementation_deployment
cp -- "$source_root/scripts/resolve-image-identity.sh" \
    "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
commit_fixture 'restore two-implementation deployment and image identity resolver' >/dev/null

readonly runner_runtime_stdout="$work/runner-runtime.stdout"
readonly runner_runtime_stderr="$work/runner-runtime.stderr"

run_runner_runtime() {
    local proof_action=runner-check
    if [[ "${1:-}" == runner-memory-check ]]; then
        proof_action=$1
        shift
    fi
    : > "$docker_log"
    : > "$runner_check_log"
    : > "$runner_runtime_stdout"
    : > "$runner_runtime_stderr"
    set +e
    env \
        PATH="$test_tools:$PATH" \
        XDG_RUNTIME_DIR="$work/runtime" \
        IMAGE_PLATFORM=linux/amd64 \
        RUNNER_INPUT=test_runner \
        RUNNER_INPUT_ORIGIN='command line' \
        TARGET_INPUT=cpu \
        TARGET_INPUT_ORIGIN='command line' \
        GPU_DEVICE_INPUT_ORIGIN=undefined \
        DEPLOYMENT_INPUT_ORIGIN=undefined \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_BUILD_RETIRE_LOG="$build_retire_log" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$cpu_id" \
        FAKE_DOCKER_IMAGE_REVISION="$revision" \
        FAKE_DOCKER_RUNNER_REF=test_runner \
        FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.test-runner.v1 \
        FAKE_DOCKER_RUNNER_TARGET=cpu \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_OUTPUT=$'services:\n  runner: {}\n' \
        FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider-check\nrunner\n' \
        FAKE_RUNNER_CHECK_LOG="$runner_check_log" \
        "$@" \
        "$fixture/scripts/provider-deployment.sh" "$proof_action" \
        > "$runner_runtime_stdout" 2> "$runner_runtime_stderr"
    runner_runtime_status=$?
    set -e
}

for outcome in success lost-volume lost-probe probe-failed; do
    rm -f "$work/runner-proof-state.json"
    lost=0
    [[ "$outcome" != lost-volume ]] || lost=1
    lost_probe=0
    [[ "$outcome" != lost-probe ]] || lost_probe=1
    failed_probe=0
    [[ "$outcome" != probe-failed ]] || failed_probe=1
    run_runner_runtime \
        FAKE_RUNNER_PROOF_MODE=1 \
        FAKE_RUNNER_PROOF_ENGINE="$source_root/repository_checks/fixtures/runner-proof-engine.py" \
        FAKE_RUNNER_PROOF_STATE="$work/runner-proof-state.json" \
        FAKE_RUNNER_PROOF_LOST_VOLUME="$lost" \
        FAKE_RUNNER_PROOF_LOST_PROBE="$lost_probe" \
        FAKE_RUNNER_PROOF_FAILED_PROBE="$failed_probe"
    if [[ "$outcome" == success ]]; then
        [[ "$runner_runtime_status" == 0 ]] || { cat "$runner_runtime_stderr" >&2; fail 'runner proof replacement did not complete'; }
        assert_file_contains "$runner_runtime_stdout" 'Runner composition proved:' 'runner proof replacement lost its result'
        assert_file_contains "$docker_log" 'volume rm ' 'runner proof did not remove its exact volume'
        assert_file_excludes "$docker_log" 'down --volumes' 'runner proof used broad Compose cleanup'
    elif [[ "$outcome" == probe-failed ]]; then
        [[ "$runner_runtime_status" == 17 ]] || fail 'runner proof lost the probe exit status'
        assert_file_contains "$runner_runtime_stderr" 'probe exited with status 17' 'runner proof hid the probe failure'
        assert_file_excludes "$docker_log" 'rm --force ' 'failed probe evidence was removed'
        assert_file_excludes "$docker_log" 'volume rm ' 'failed probe volume was removed'
        python3 - "$work/runner-proof-state.json" <<'PY'
import json, sys
state = json.load(open(sys.argv[1]))
assert state.get('volume') and set(state['containers']) == {'a' * 64, 'b' * 64}
PY
    else
        [[ "$runner_runtime_status" != 0 ]] || fail 'runner proof accepted a lost volume creation reply'
        assert_file_contains "$runner_runtime_stderr" 'creation outcome is uncertain' 'lost creation reply was not reported'
        assert_file_excludes "$docker_log" 'volume rm ' 'lost creation reply led to volume removal'
        assert_file_excludes "$docker_log" 'rm --force ' 'lost creation reply led to container removal'
        python3 - "$work/runner-proof-state.json" "$outcome" <<'PY'
import json, sys
state = json.load(open(sys.argv[1]))
assert state.get('volume'), 'uncertain volume was not retained'
if sys.argv[2] == 'lost-probe':
    assert set(state['containers']) == {'a' * 64, 'b' * 64}, 'uncertain probe or runner was not retained'
    assert state['containers']['a' * 64]['labels']['com.docker.compose.service'] == 'runner'
    assert state['containers']['b' * 64]['labels']['com.docker.compose.service'] == 'provider-check'
PY
    fi
done

rm -f "$work/runner-proof-state.json" "$work/runner-proof-held"
: > "$docker_log"
env PATH="$test_tools:$PATH" XDG_RUNTIME_DIR="$work/runtime" IMAGE_PLATFORM=linux/amd64 \
    RUNNER_INPUT=test_runner RUNNER_INPUT_ORIGIN='command line' \
    TARGET_INPUT=cpu TARGET_INPUT_ORIGIN='command line' GPU_DEVICE_INPUT_ORIGIN=undefined \
    DEPLOYMENT_INPUT_ORIGIN=undefined FAKE_DOCKER_LOG="$docker_log" \
    FAKE_DOCKER_IMAGE_INPUT_ID="$cpu_id" FAKE_DOCKER_IMAGE_REVISION="$revision" \
    FAKE_DOCKER_RUNNER_REF=test_runner FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.test-runner.v1 \
    FAKE_DOCKER_RUNNER_TARGET=cpu FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_OUTPUT=$'services:\n  runner: {}\n' \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider-check\nrunner\n' \
    FAKE_RUNNER_CHECK_LOG="$runner_check_log" FAKE_RUNNER_PROOF_MODE=1 \
    FAKE_RUNNER_PROOF_ENGINE="$source_root/repository_checks/fixtures/runner-proof-engine.py" \
    FAKE_RUNNER_PROOF_STATE="$work/runner-proof-state.json" \
    FAKE_RUNNER_PROOF_HOLD_VOLUME="$work/runner-proof-held" \
    "$fixture/scripts/provider-deployment.sh" runner-check > "$runner_runtime_stdout" 2> "$runner_runtime_stderr" &
proof_pid=$!
for ((attempt=0; attempt<200; attempt++)); do
    [[ ! -e "$work/runner-proof-held" ]] || break
    sleep 0.05
done
if [[ ! -e "$work/runner-proof-held" ]]; then
    kill "$proof_pid" 2>/dev/null || :
    wait "$proof_pid" 2>/dev/null || :
    fail 'runner proof cancellation fixture did not reach volume creation'
fi
kill -TERM "$proof_pid"
status=0
wait "$proof_pid" || status=$?
[[ "$status" == 143 ]] || fail 'runner proof did not preserve the termination status'
grep -Fq 'its Docker effect remains uncertain' "$runner_runtime_stderr" || {
    cat "$runner_runtime_stderr" >&2
    fail 'runner proof cancellation hid client uncertainty'
}
if kill -0 "$(<"$work/runner-proof-held")" 2>/dev/null; then
    fail 'runner proof cancellation returned while its client still ran'
fi
assert_file_contains "$docker_log" 'volume create' 'runner proof cancellation did not reach volume creation'
assert_file_excludes "$docker_log" 'volume rm ' 'runner proof cancellation removed an uncertain volume'
python3 - "$work/runner-proof-state.json" <<'PY'
import json, sys
assert json.load(open(sys.argv[1])).get('volume'), 'cancelled volume was not retained'
PY

# Bootstrap proof exercises host orchestration with an authored engine and
# fixtures. Actual CONNECT, TLS and child behavior are qualified elsewhere.
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/provider-deployment.toml" \
    "$fixture/products/default/provider-deployment.toml"
cp -- "$source_root/repository_checks/fixtures/fake-image-identity-resolver.sh" \
    "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
write_fixture products/default/deployment.toml.example \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations.e01]\ntarget = "cpu"\n'
write_fixture compose/provider-check.yml $'services:\n  fixture: {}\n'
write_fixture products/default/provider/proof/provider-check.compose.yml $'services: {}\n'
commit_fixture 'add provider proof host fixtures' >/dev/null

run_provider_bootstrap() {
    : > "$docker_log"
    rm -f "$work/proof-count" "$work/proof-project" "$work/route-project" "$work/proof-route-started" "$work/proof-fixture-started"
    run_named_deployment_action provider-check "$work/proof.stdout" "$work/proof.stderr" \
        DEPLOYMENT_INPUT_ORIGIN=undefined DEPLOYMENT_INPUT='' \
        RUNNER_INPUT_ORIGIN=undefined TARGET_INPUT_ORIGIN=undefined \
        FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
        FAKE_ROUTE_CHECKOUT="$fixture" \
        FAKE_RUNNER_IMAGE_IDS="$singleton_runner_images" \
        FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$provider_contract_inventory" \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$provider_echo_names" \
        FAKE_DOCKER_RUNNING_CONTAINERS="$singleton_running_containers" \
        FAKE_DOCKER_CONTAINER_IMAGES="$singleton_container_images" \
        FAKE_PROOF_MODE=1 FAKE_PROOF_COUNT_PATH="$work/proof-count" \
        FAKE_PROOF_PROJECT_PATH="$work/proof-project" FAKE_VOLUME_SELECTED_PATH="$work/route-project" \
        FAKE_PROOF_ROUTE_STARTED_PATH="$work/proof-route-started" \
        FAKE_PROOF_FIXTURE_STARTED_PATH="$work/proof-fixture-started" \
        FAKE_RUNNER_CHECK_LOG="$runner_check_log" "$@"
    proof_status=$deployment_action_status
}

run_provider_bootstrap FAKE_ACL_SET_STATUS=23
[[ "$proof_status" != 0 ]] || fail 'provider proof accepted an ACL setup failure'
assert_file_contains "$work/proof.stderr" 'default ACLs could not be removed' \
    'provider proof lost the ACL setup failure'
assert_file_excludes "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture' \
    'provider proof started the fixture after ACL setup failed'

for fault in network helper identity volume volume-inspect changed-volume foreign-container duplicate-container; do
    case "$fault" in
        network) run_provider_bootstrap FAKE_PROOF_NETWORK_INTERNAL=false ;;
        helper) run_provider_bootstrap FAKE_PROOF_HELPER_STATUS=7 ;;
        identity) run_provider_bootstrap FAKE_PROOF_FIXTURE_CHANGE=1 ;;
        volume) run_provider_bootstrap FAKE_FOREIGN_VOLUME_MODE=proof ;;
        volume-inspect) run_provider_bootstrap FAKE_FOREIGN_VOLUME_MODE=proof-inspect-fail ;;
        changed-volume) run_provider_bootstrap FAKE_FOREIGN_VOLUME_MODE=proof-after-start FAKE_PROOF_FIXTURE_CHANGE_AFTER_ROUTE=1 ;;
        foreign-container) run_provider_bootstrap FAKE_PROOF_FOREIGN_CONTAINER=1 FAKE_PROOF_FIXTURE_CHANGE=1 ;;
        duplicate-container) run_provider_bootstrap FAKE_PROOF_DUPLICATE_CONTAINER=1 FAKE_PROOF_FIXTURE_CHANGE=1 ;;
    esac
    [[ "$proof_status" != 0 ]] || fail "provider proof accepted $fault bootstrap failure"
    [[ "$(<"$docker_log")" == *'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture'* ]] ||
        fail "provider proof did not reach fixture bootstrap for $fault: $(<"$work/proof.stderr")"
    assert_file_contains "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture' \
        "provider proof did not start the fixture before $fault refusal"
    assert_file_excludes "$docker_log" 'up -d --no-recreate --no-build --pull never' \
        "provider proof started remaining services after $fault failure"
    if [[ "$fault" != network ]]; then
        assert_file_contains "$docker_log" 'network inspect' \
            "provider proof did not inspect its internal network before $fault refusal"
    fi
    case "$fault" in
        network) assert_file_contains "$work/proof.stderr" 'internal project receipt' 'proof network test did not reach receipt validation' ;;
        helper) assert_file_contains "$work/proof.stderr" 'fixture route could not be rendered' 'proof helper test did not reach route rendering' ;;
        identity) assert_file_contains "$work/proof.stderr" 'fixture identity or observed address changed' 'proof identity test did not reach the second observation' ;;
        volume) assert_file_contains "$work/proof.stderr" 'ownership does not match this deployment' 'proof volume test did not reach ownership validation' ;;
        volume-inspect) assert_file_contains "$work/proof.stderr" 'Docker could not confirm its ownership' 'proof volume test did not reach failed inspection' ;;
        changed-volume)
            assert_file_contains "$docker_log" 'up -d --wait --wait-timeout 120 --no-recreate --no-build --pull never api' \
                'changed proof volume was tested before route startup'
            assert_file_contains "$work/proof.stderr" 'ownership does not match this deployment' 'changed proof volume did not reach cleanup ownership validation'
            ;;
    esac
    if [[ "$fault" == volume || "$fault" == volume-inspect || "$fault" == changed-volume ]]; then
        assert_file_excludes "$docker_log" 'compose-route.yml down --timeout 0 --volumes --remove-orphans' \
            'proof cleanup used the route-bearing snapshot after refusing a foreign volume'
    fi
    if [[ "$fault" == foreign-container || "$fault" == duplicate-container ]]; then
        fixture_start_line=$(first_file_line "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture')
        if awk -v start="$fixture_start_line" 'NR > start && / (kill|down) / {found=1} END {exit !found}' "$docker_log"; then
            fail 'foreign proof container reached kill or down during cleanup'
        fi
        assert_file_contains "$work/proof.stderr" 'unconfirmed container ownership; preserving it and fixture' \
            "$fault did not retain its fixture"
    fi
    if [[ "$fault" == network || "$fault" == helper || "$fault" == identity ]]; then
        fixture_start_line=$(first_file_line "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture')
        if ! awk -v start="$fixture_start_line" 'NR > start && / down --timeout 0 --volumes --remove-orphans/ {found=1} END {exit !found}' "$docker_log"; then
            fail "owned proof fixture did not reach confirmed cleanup after $fault refusal"
        fi
    fi
done

run_provider_bootstrap FAKE_DOCKER_DOWN_STATUS=7
[[ "$proof_status" != 0 ]] || fail 'provider proof accepted uncertain project cleanup'
assert_file_contains "$work/proof.stderr" 'preserving private fixture' \
    'uncertain proof cleanup did not retain its fixture'

select_two_implementation_deployment
cp -- "$source_root/scripts/resolve-image-identity.sh" "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
revision=$(commit_fixture 'restore product after provider proof host fixtures')

# Dirty and remove selected worktree files after capturing the revision. The
# materialized context must still come exclusively from that Git snapshot.
write_fixture models/test_runner/runner/common.py $'DIRTY=1\n'
chmod 0755 "$fixture/models/test_runner/runner/common.py"
rm "$fixture/models/test_runner/runner/targets/cpu/requirements.lock"
mkdir "$work/context"
captured_cpu_id="$(
    "$fixture/scripts/image-build-inputs.sh" materialize runner "$revision" \
        linux/amd64 test_runner cpu "$work/context"
)"
[[ "$captured_cpu_id" == "$cpu_id" ]] ||
    fail 'runner ID and materialized context disagree'
printf '%s\n' \
    models/test_runner/magnet_runner_contracts/runner_test_runner/identity.py \
    models/test_runner/runner/Dockerfile.runner \
    models/test_runner/runner/build-requirements.lock \
    models/test_runner/runner/common.py \
    models/test_runner/runner/targets/cpu/requirements.lock \
    provider-core-native-install.lock \
    provider-core-release.json \
    scripts/provider-wheel-report.py \
    scripts/runner-wheel-report.py \
    scripts/stage-wheels.py \
    shared/protocol.py \
    wheelhouse-tool-release.json > "$work/expected-paths"
find "$work/context" -mindepth 1 ! -type d -printf '%P\n' | LC_ALL=C sort \
    > "$work/actual-paths"
diff -u "$work/expected-paths" "$work/actual-paths" ||
    fail 'runner context did not contain exactly the selected target inputs'
git -C "$fixture" cat-file blob \
    "$revision:models/test_runner/runner/common.py" > "$work/expected-common"
git -C "$fixture" cat-file blob \
    "$revision:models/test_runner/runner/targets/cpu/requirements.lock" \
    > "$work/expected-lock"
[[ "$(stat -c '%a' "$work/context/models/test_runner/runner/common.py")" == 644 ]] && \
    cmp --silent "$work/expected-common" \
        "$work/context/models/test_runner/runner/common.py" && \
    cmp --silent "$work/expected-lock" \
        "$work/context/models/test_runner/runner/targets/cpu/requirements.lock" ||
    fail 'runner context did not preserve the captured Git bytes and mode'
git -C "$fixture" restore -- \
    models/test_runner/runner/build-requirements.lock \
    models/test_runner/runner/common.py \
    models/test_runner/runner/targets/cpu/requirements.lock

write_fixture unrelated.txt $'two\n'
revision=$(commit_fixture unrelated)
provider_after_unrelated=$(input_id "$revision" provider)
cpu_after_unrelated=$(input_id "$revision" runner test_runner cpu)
[[ "$provider_after_unrelated" == "$two_provider_id" && \
    "$cpu_after_unrelated" == "$cpu_id" ]] || fail \
    'unrelated revision change altered a component input ID'

write_fixture models/e_01_jvae_nmrexp/provider/binding.py $'BINDING=2\n'
revision=$(commit_fixture selected-binding)
[[ "$(input_id "$revision" provider)" != "$two_provider_id" ]] ||
    fail 'a selected binding change did not alter provider inputs'
write_fixture models/e_01_jvae_nmrexp/provider/binding.py $'BINDING=1\n'
revision=$(commit_fixture restore-binding)
[[ "$(input_id "$revision" provider)" == "$two_provider_id" ]] ||
    fail 'restoring a selected binding did not restore provider inputs'

rm "$fixture/models/other/provider/image-inputs.txt"
revision=$(commit_fixture 'remove selected binding manifest')
if input_id "$revision" provider >/dev/null 2>&1; then
    fail 'provider inputs accepted a selected implementation without a manifest'
fi
write_fixture models/other/provider/image-inputs.txt \
    $'models/other/provider/binding.py\nmodels/other/pyproject.toml\n'
revision=$(commit_fixture 'restore selected binding manifest')

write_fixture shared/protocol.py $'PROTOCOL=2\n'
revision=$(commit_fixture shared)
changed_cpu_id=$(input_id "$revision" runner test_runner cpu)
changed_cuda_id=$(input_id "$revision" runner test_runner cuda)
[[ "$(input_id "$revision" provider)" != "$provider_id" && \
    "$changed_cpu_id" != "$cpu_id" && "$changed_cuda_id" != "$cuda_id" ]] ||
    fail 'shared input change did not alter every owning component ID'

write_fixture models/test_runner/runner/targets/cpu/requirements.lock $'cpu==2 \\\n    --hash=sha256:'"${core_digest%% *}"$'\n'
revision=$(commit_fixture cpu-lock)
cpu_after_lock_id=$(input_id "$revision" runner test_runner cpu)
[[ "$cpu_after_lock_id" != "$changed_cpu_id" && \
    "$(input_id "$revision" runner test_runner cuda)" == "$changed_cuda_id" ]] ||
    fail 'one target lock altered the wrong runner input identity'

chmod 0755 "$fixture/models/test_runner/runner/targets/cpu/requirements.lock"
revision=$(commit_fixture executable-target-lock)
if input_id "$revision" runner test_runner cpu >/dev/null 2>&1; then
    fail 'executable runner target lock was accepted'
fi
chmod 0644 "$fixture/models/test_runner/runner/targets/cpu/requirements.lock"
revision=$(commit_fixture regular-target-lock)
[[ "$(input_id "$revision" runner test_runner cpu)" == "$cpu_after_lock_id" ]] ||
    fail 'restoring the runner target lock mode did not restore its identity'

chmod 0755 "$fixture/models/test_runner/runner/common.py"
revision=$(commit_fixture executable-mode)
[[ "$(input_id "$revision" runner test_runner cpu)" != "$cpu_after_lock_id" ]] ||
    fail 'Git executable intent did not affect runner input identity'
mkdir "$work/executable-context"
"$fixture/scripts/image-build-inputs.sh" materialize runner "$revision" \
    linux/amd64 test_runner cpu "$work/executable-context" >/dev/null
[[ "$(stat -c '%a' "$work/executable-context/models/test_runner/runner/common.py")" == 755 ]] ||
    fail 'runner context did not preserve executable Git intent'
[[ "$(
    "$fixture/scripts/image-build-inputs.sh" id runner "$revision" \
        linux/arm64 test_runner cpu
)" != "$(input_id "$revision" runner test_runner cpu)" ]] ||
    fail 'platform did not affect runner input identity'

write_fixture models/test_runner/runner/image-inputs.txt \
    $'models/test_runner/runner/Dockerfile.runner\nmodels/test_runner/runner/build-requirements.lock\nmodels/test_runner/runner/common.py\nmodels/test_runner/runner/targets/\nshared/protocol.py\n'
revision=$(commit_fixture target-tree)
if input_id "$revision" runner test_runner cpu >/dev/null 2>&1; then
    fail 'runner common manifest admitted the target tree'
fi

write_fixture containers/provider/image-inputs.txt \
    $'containers/provider/Dockerfile\nprovider/\nprovider/process.py\nshared/protocol.py\n'
revision=$(commit_fixture overlapping-inputs)
if input_id "$revision" provider >/dev/null 2>&1; then
    fail 'provider manifest admitted a path already selected by a tree'
fi

rm "$fixture/containers/provider/image-inputs.txt"
ln -s provider/ "$fixture/containers/provider/image-inputs.txt"
revision=$(commit_fixture symlink-manifest)
if input_id "$revision" provider >/dev/null 2>&1; then
    fail 'symlinked image input manifest was accepted'
fi

printf '%s\n' \
    'image build input identities, contexts, and deployment preview are coherent'
product_id = "extra_fixture"\nimplementation_manifests = ["models/other/provider/deployment.toml"]\n'
write_fixture models/other_runner/runner/check-inputs.sh \
    
git -C "$fixture" config user.name 'Image Input Check'
git -C "$fixture" config user.email 'image-input-check@example.invalid'
git -C "$fixture" config core.filemode true

commit_fixture() {
    git -C "$fixture" add --all
    git -C "$fixture" commit --quiet -m "$1"
    git -C "$fixture" rev-parse --verify HEAD
}

input_id() {
    local revision=$1 role=$2
    shift 2
    "$fixture/scripts/image-build-inputs.sh" id "$role" "$revision" \
        linux/amd64 "$@"
}

revision=$(commit_fixture initial)
provider_id=$(input_id "$revision" provider)
cpu_id=$(input_id "$revision" runner test_runner cpu)
cuda_id=$(input_id "$revision" runner test_runner cuda)
mkdir "$work/provider-initial"
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 "$work/provider-initial" >/dev/null
assert_context_paths "$work/provider-initial" \
    'provider context did not contain exactly its selected product closure' \
    containers/provider/Dockerfile \
    models/e_01_jvae_nmrexp/provider/binding.py \
    models/e_01_jvae_nmrexp/provider/deployment.toml \
    models/e_01_jvae_nmrexp/pyproject.toml \
    products/default/provider-deployment.toml \
    products/default/provider/product.py \
    products/default/provider/pyproject.toml \
    provider-core-install.lock \
    provider-core-release.json \
    provider/process.py \
    pyproject.toml \
    requirements.lock \
    scripts/provider-wheel-report.py \
    scripts/stage-wheels.py \
    shared/protocol.py \
    wheelhouse-tool-release.json
cp "$work/actual-paths" "$work/provider-singleton-paths"
mkdir "$work/provider-stream"
"$fixture/scripts/image-build-inputs.sh" materialize-stream provider "$revision" \
    linux/amd64 default "$work/provider-stream" "$work/provider-sources.json" >/dev/null
printf 'changed after Git capture\n' > "$work/provider-stream/provider/process.py"
python3 -I - "$work/provider-sources.json" "$work/provider-stream/provider/process.py" <<'PY'
import hashlib, json, pathlib, sys
entries = json.loads(pathlib.Path(sys.argv[1]).read_text())
entry = next(item for item in entries if item['destination'] == 'source/provider/process.py')
assert entry['sha256'] == hashlib.sha256(b'PROVIDER=1\n').hexdigest()
assert entry['sha256'] != hashlib.sha256(pathlib.Path(sys.argv[2]).read_bytes()).hexdigest()
assert entry['executable'] is False
PY

# The second real product must change only its selected closure, not the
# default identity. Capture actual lightweight G01 declarations/packages;
# inference and artifact canaries must remain outside the builder context.
mkdir -p "$fixture/products/g01_local" "$fixture/models/g_01_nmr_forward/provider" \
    "$fixture/models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward"
cp -a -- "$source_root/products/g01_local/." "$fixture/products/g01_local/"
cp -a -- "$source_root/models/g_01_nmr_forward/magnet_runner_contracts" \
    "$fixture/models/g_01_nmr_forward/"
cp -a -- "$source_root/models/g_01_nmr_forward/provider/magnet_provider_bindings" \
    "$fixture/models/g_01_nmr_forward/provider/"
for file in deployment.toml image-inputs.txt; do
    cp -- "$source_root/models/g_01_nmr_forward/provider/$file" \
        "$fixture/models/g_01_nmr_forward/provider/$file"
done
cp -- "$source_root/models/g_01_nmr_forward/pyproject.toml" \
    "$fixture/models/g_01_nmr_forward/pyproject.toml"
cp -- "$source_root/models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/client_input.py" \
    "$fixture/models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/"
solvent_resource=magnet/datasets/nmrexp/jslots=8__maxbad=1000__trace=0__v1/20260205-195935/solvent_vocab.json
mkdir -p "$fixture/models/g_01_nmr_forward/${solvent_resource%/*}"
cp -- "$source_root/models/g_01_nmr_forward/$solvent_resource" \
    "$fixture/models/g_01_nmr_forward/$solvent_resource"
write_fixture models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/inference_canary.py $'NOT_PROVIDER_INPUT=1\n'
write_fixture models/g_01_nmr_forward/runner/release/checkpoint_canary.pt $'NOT_PROVIDER_INPUT\n'
revision=$(commit_fixture 'add independent G01 local product')
[[ "$(input_id "$revision" provider)" == "$provider_id" && \
    "$(input_id "$revision" provider default)" == "$provider_id" ]] ||
    fail 'adding or explicitly selecting G01 changed the default provider input identity'
g01_provider_id=$(input_id "$revision" provider g01_local)
[[ "$g01_provider_id" != "$provider_id" ]] || fail 'G01 selection reused the default provider identity'
mkdir "$work/provider-explicit-default" "$work/provider-g01"
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 default "$work/provider-explicit-default" >/dev/null
diff -qr "$work/provider-initial" "$work/provider-explicit-default" ||
    fail 'explicit default selection changed the captured files or bytes'
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 g01_local "$work/provider-g01" >/dev/null
assert_context_paths "$work/provider-g01" 'G01 provider context differs from its lightweight installed closure' \
    containers/provider/Dockerfile \
    models/g_01_nmr_forward/magnet/datasets/nmrexp/jslots=8__maxbad=1000__trace=0__v1/20260205-195935/solvent_vocab.json \
    models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/client_input.py \
    models/g_01_nmr_forward/magnet_runner_contracts/runner_g_01_nmr_forward/identity.py \
    models/g_01_nmr_forward/magnet_runner_contracts/runner_g_01_nmr_forward/session.py \
    models/g_01_nmr_forward/provider/deployment.toml \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/about/hello.md \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/analysis_failure_policy.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/analysis_failure_policy.toml \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/binding.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/binding_config_v2.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/identity.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/processor.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/prompts/interpreter.md \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/provider_input.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/runner.py \
    models/g_01_nmr_forward/pyproject.toml \
    products/g01_local/provider-deployment.toml \
    products/g01_local/provider/magnet_provider_products/g01_local/__init__.py \
    products/g01_local/provider/magnet_provider_products/g01_local/command.py \
    products/g01_local/provider/pyproject.toml \
    provider-core-install.lock \
    provider-core-release.json \
    provider/process.py \
    pyproject.toml \
    requirements.lock \
    scripts/provider-wheel-report.py \
    scripts/stage-wheels.py \
    shared/protocol.py \
    wheelhouse-tool-release.json
# Combined selection reuses the existing fixture E01 authority and adds only
# the real lightweight E02/G01 packages. It must not broaden sibling captures.
mkdir -p "$fixture/products/proart" "$fixture/models/e_02_ch_nmrexp/provider" \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp"
cp -a -- "$source_root/products/proart/." "$fixture/products/proart/"
cp -a -- "$source_root/models/e_02_ch_nmrexp/magnet_runner_contracts" \
    "$fixture/models/e_02_ch_nmrexp/"
cp -a -- "$source_root/models/e_02_ch_nmrexp/provider/magnet_provider_bindings" \
    "$fixture/models/e_02_ch_nmrexp/provider/"
cp -a -- "$source_root/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input" \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/"
for file in deployment.toml image-inputs.txt; do
    cp -- "$source_root/models/e_02_ch_nmrexp/provider/$file" \
        "$fixture/models/e_02_ch_nmrexp/provider/$file"
done
cp -- "$source_root/models/e_02_ch_nmrexp/pyproject.toml" \
    "$fixture/models/e_02_ch_nmrexp/pyproject.toml"
write_fixture models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/inference_canary.py $'NOT_PROVIDER_INPUT=1\n'
write_fixture models/e_02_ch_nmrexp/runner/release/checkpoint_canary.pt $'NOT_PROVIDER_INPUT\n'
revision=$(commit_fixture 'add combined ProArt selection')
proart_provider_id=$(input_id "$revision" provider proart)
[[ "$proart_provider_id" =~ ^sha256:[0-9a-f]{64}$ && \
    "$proart_provider_id" != "$provider_id" && "$proart_provider_id" != "$g01_provider_id" && \
    "$(input_id "$revision" provider)" == "$provider_id" && \
    "$(input_id "$revision" provider default)" == "$provider_id" && \
    "$(input_id "$revision" provider g01_local)" == "$g01_provider_id" ]] ||
    fail 'combined selection changed sibling input identities or reused one'
mkdir "$work/provider-proart"
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 proart "$work/provider-proart" >/dev/null
# Prior assertions established both sibling contexts. Reuse only their shared
# implementation/core leaves, excluding each sibling product package.
{
    sed '/^products\//d' "$work/provider-singleton-paths"
    sed '/^products\//d' "$work/actual-paths"
    printf '%s\n' \
        models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py \
        models/e_02_ch_nmrexp/magnet_runner_contracts/runner_e_02_ch_nmrexp/identity.py \
        models/e_02_ch_nmrexp/magnet_runner_contracts/runner_e_02_ch_nmrexp/session.py \
        models/e_02_ch_nmrexp/provider/deployment.toml \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/__init__.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/about/hello.md \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/analysis_failure_policy.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/analysis_failure_policy.toml \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/binding.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/binding_config_v2.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/binding_policy.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/generation_backend.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/identity.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/processor.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/prompts/interpreter.md \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/provider_input.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/runner.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/unix_runner_backend.py \
        models/e_02_ch_nmrexp/pyproject.toml \
        products/proart/provider-deployment.toml \
        products/proart/provider/magnet_provider_products/proart/__init__.py \
        products/proart/provider/magnet_provider_products/proart/command.py \
        products/proart/provider/pyproject.toml
} | LC_ALL=C sort -u > "$work/proart-expected-paths"
list_context_paths "$work/provider-proart" "$work/proart-actual-paths"
diff -u "$work/proart-expected-paths" "$work/proart-actual-paths" ||
    fail 'ProArt capture differs from the closed three-binding source set'
printf '\n# combined selected drift\n' >> \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py"
revision=$(commit_fixture 'change combined-only E02 input')
[[ "$(input_id "$revision" provider proart)" != "$proart_provider_id" && \
    "$(input_id "$revision" provider)" == "$provider_id" && \
    "$(input_id "$revision" provider g01_local)" == "$g01_provider_id" ]] ||
    fail 'selected E02 drift missed ProArt or altered a sibling identity'
cp -- "$source_root/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py" \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py"
revision=$(commit_fixture 'restore combined-only E02 input')
[[ "$(input_id "$revision" provider proart)" == "$proart_provider_id" ]] ||
    fail 'restoring selected E02 bytes did not restore ProArt identity'
for product in '' '../default' 'missing_product' 'bad__key'; do
    if input_id "$revision" provider "$product" > /dev/null 2> "$work/product-rejection"; then
        fail 'malformed or unavailable committed product declaration was accepted'
    fi
done
printf '\n# unselected fixture drift\n' >> \
    "$fixture/models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py"
revision=$(commit_fixture 'change unselected embedded fixture binding')
[[ "$(input_id "$revision" provider)" == "$provider_id" ]] ||
    fail 'the unselected embedded fixture altered default provider inputs'
cp -- "$source_root/models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py" \
    "$fixture/models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py"
revision=$(commit_fixture 'restore unselected embedded fixture binding')
provider_contract_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"}],"product_id":"default"}'
for identity in "$provider_id" "$cpu_id" "$cuda_id"; do
    [[ "$identity" =~ ^sha256:[0-9a-f]{64}$ ]] ||
        fail 'image input identity is malformed'
done
[[ "$cpu_id" != "$cuda_id" ]] || fail 'runner target did not affect image input ID'

provider_reference="$(
    "$fixture/scripts/local-image-reference.sh" provider "$provider_id"
)"
runner_reference="$(
    "$fixture/scripts/local-image-reference.sh" runner "$cpu_id" \
        test_runner cpu
)"
cuda_reference="$(
    "$fixture/scripts/local-image-reference.sh" runner "$cuda_id" \
        test_runner cuda
)"
readonly docker_log="$work/provider-build.docker.log"
readonly build_stdout="$work/provider-build.stdout"
readonly build_stderr="$work/provider-build.stderr"
readonly build_tmp="$work/provider-build-tmp"
readonly build_retire_log="$work/image-retirement-after-build"
interactive_build_choice=0
mkdir "$build_tmp"

run_provider_build() {
    : > "$docker_log"
    : > "$build_stdout"
    : > "$build_stderr"
    rm -f -- "$build_retire_log"
    local -a invocation=(setsid --wait "$fixture/scripts/provider-deployment.sh" provider-build)
    if (( interactive_build_choice == 1 )); then
        local interactive_command
        printf -v interactive_command '%q provider-build' "$fixture/scripts/provider-deployment.sh"
        invocation=(timeout --signal=TERM --kill-after=2s 15s script -qec "$interactive_command" /dev/null)
    fi
    set +e
    env \
        PATH="$test_tools:$PATH" \
        TMPDIR="$build_tmp" \
        IMAGE_PLATFORM=linux/amd64 \
        NETWORK_INTERFACE_INPUT_ORIGIN=undefined NETWORK_INTERFACE_INPUT='' \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_BUILD_RETIRE_LOG="$build_retire_log" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$provider_id" \
        FAKE_DOCKER_IMAGE_REVISION="$revision" \
        FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$provider_contract_inventory" \
        "$@" \
        "${invocation[@]}" \
        > "$build_stdout" 2> "$build_stderr"
    build_status=$?
    set -e
}

for product_input in \
    'PRODUCT_INPUT_ORIGIN=environment' \
    'PRODUCT_INPUT_ORIGIN=file' \
    'PRODUCT_INPUT=' \
    'PRODUCT_INPUT=../default' \
    'PRODUCT_INPUT=unknown'; do
    run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=default "$product_input"
    [[ "$build_status" == 2 && ! -s "$docker_log" && \
        -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] ||
        fail 'invalid PRODUCT selection reached source capture or Docker effects'
done
g01_inventory='{"implementations":[{"implementation_ref":"g01","runner_contract_id":"magnet.g01.runner.v1","runner_ref":"g_01_nmr_forward"}],"product_id":"g01_local"}'
for product_action in config down provider-interpreter-outage-check runner-build; do
    : > "$docker_log"
    if env PATH="$test_tools:$PATH" FAKE_DOCKER_LOG="$docker_log" \
        PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=g01_local \
        "$fixture/scripts/provider-deployment.sh" "$product_action" \
        > "$build_stdout" 2> "$build_stderr"; then
        fail 'PRODUCT reached an unrelated deployment, resilience or runner action'
    fi
    [[ ! -s "$docker_log" && "$(<"$build_stderr")" == *'Cannot use PRODUCT'* ]] ||
        fail 'wrong-action PRODUCT rejection missed its owner or reached Docker effects'
done
run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=g01_local \
    FAKE_DOCKER_IMAGE_INPUT_ID="$g01_provider_id" \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$g01_inventory"
[[ "$build_status" == 0 && ! -s "$build_stderr" && \
    "$(cat "$docker_log")" == *"PROVIDER_CONTRACT_INVENTORY=$g01_inventory"* && \
    "$(<"$build_stdout")" == *"inputs=$g01_provider_id" ]] ||
    fail "G01 product image build did not use its captured identity and declared inventory build argument: $(cat "$build_stderr")"
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'G01 stream capture was not removed'

proart_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},{"implementation_ref":"e02","runner_contract_id":"magnet.e02.runner.v3","runner_ref":"e_02_ch_nmrexp"},{"implementation_ref":"g01","runner_contract_id":"magnet.g01.runner.v1","runner_ref":"g_01_nmr_forward"}],"product_id":"proart"}'
run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=proart \
    FAKE_DOCKER_IMAGE_INPUT_ID="$proart_provider_id" \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$proart_inventory"
[[ "$build_status" == 0 && ! -s "$build_stderr" && \
    "$(cat "$docker_log")" == *"PROVIDER_CONTRACT_INVENTORY=$proart_inventory"* && \
    "$(<"$build_stdout")" == *"inputs=$proart_provider_id" ]] ||
    fail 'ProArt build did not use its selected identity and three-contract inventory'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'ProArt stream capture was not removed'

# Cache selection is explicit; missing or relative paths must fail before Docker.
for invalid_choice in \
    'WHEELHOUSE_INPUT_ORIGIN=environment' \
    'WHEELHOUSE_INPUT=' \
    'WHEELHOUSE_INPUT=relative' \
    'WHEELHOUSE_INPUT=/missing-wheel-cache'; do
    run_provider_build "$invalid_choice"
    [[ "$build_status" == 2 && ! -s "$docker_log" && \
        -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] ||
        fail 'invalid wheelhouse selection reached Docker or retained capture'
done
run_provider_build WHEELHOUSE_INPUT_ORIGIN=undefined WHEELHOUSE_INPUT=''
[[ "$build_status" == 2 && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'must be set on the make command line'* ]] ||
    fail 'an unattended provider build silently selected a cache'

run_provider_build NETWORK_INTERFACE_INPUT_ORIGIN='command line' NETWORK_INTERFACE_INPUT=system
[[ "$build_status" == 2 && ! -s "$docker_log" ]] ||
    fail 'offline provider build accepted a network-route input'

run_provider_build FAKE_MUTATE_PATH="$fixture/unrelated.txt"
[[ "$build_status" == 0 && ! -s "$build_stderr" ]] ||
    fail 'provider build did not accept its verified captured context'
mapfile -t build_commands < "$docker_log"
[[ ${#build_commands[@]} -eq 7 && \
    "${build_commands[0]}" == *'run --rm --cidfile '* && \
    "${build_commands[0]}" == *'--pull=missing --network=none'* && \
    "${build_commands[1]}" == *"build --pull=false --network none --platform linux/amd64"* && \
    "${build_commands[1]}" == *"--build-arg SOURCE_REVISION=$revision"* && \
    "${build_commands[1]}" == *"--build-arg IMAGE_INPUT_ID=$provider_id"* && \
    "${build_commands[1]}" == *"--build-arg PROVIDER_CONTRACT_INVENTORY=$provider_contract_inventory"* && \
    "${build_commands[1]}" == *'--file source/containers/provider/Dockerfile -'* && \
    "${build_commands[5]}" == "tag sha256:0000000000000000000000000000000000000000000000000000000000000001 $provider_reference" && \
    "$(<"$build_stdout")" == \
        "built and verified $provider_reference image=sha256:0000000000000000000000000000000000000000000000000000000000000001 revision=$revision inputs=$provider_id" ]] ||
    fail 'provider build did not publish and verify its exact captured identity'
[[ -f "$build_retire_log" ]] || fail 'provider build did not retire images after releasing its lock'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'provider stream capture was not removed'
git -C "$fixture" restore -- unrelated.txt

run_provider_build FAKE_IMAGE_RETIRE_STATUS=7
[[ "$build_status" == 0 && -f "$build_retire_log" && \
    "$(<"$build_stdout")" == *'built and verified'* && \
    "$(<"$build_stderr")" == *'image was prepared'* && \
    "$(<"$build_stderr")" == *'retirement did not complete'* ]] ||
    fail 'retirement failure changed the completed provider build outcome'

run_provider_build FAKE_PROVIDER_REPORT_STATUS=7
[[ "$build_status" == 7 && "$(cat "$build_stderr")" == *'retirement is unconfirmed'* && \
    -n "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] ||
    fail 'failed selection did not retain its possibly borrowed inputs'
rm -rf -- "$build_tmp"/*

run_provider_build FAKE_PROVIDER_STREAM_STATUS=7
[[ "$build_status" == 7 && "$(cat "$docker_log")" != *'tag sha256:'* ]] ||
    fail 'failed stream was admitted as a provider image'

run_provider_build FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY='{}'
mapfile -t build_commands < "$docker_log"
[[ "$build_status" == 2 && ! -s "$build_stdout" && \
    ${#build_commands[@]} -eq 4 && \
    "$(<"$build_stderr")" == *'product contract inventory does not match'* ]] ||
    fail 'provider build accepted an image with the wrong product contracts'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'failed provider capture was not removed'

run_provider_build FAKE_DOCKER_BUILD_STATUS=7
mapfile -t build_commands < "$docker_log"
[[ "$build_status" == 7 && ! -f "$build_retire_log" && ! -s "$build_stdout" && \
    ${#build_commands[@]} -eq 2 && \
    "$(<"$build_stderr")" == *'no new input tag was published'* ]] ||
    fail 'provider build failure did not preserve its unverified effect state'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'failed provider build capture was not removed'

run_provider_build FAKE_DOCKER_IMAGE_INPUT_ID="sha256:$(printf 'f%.0s' {1..64})"
mapfile -t build_commands < "$docker_log"
[[ "$build_status" == 2 && ! -s "$build_stdout" && \
    ${#build_commands[@]} -eq 3 && \
    "$(<"$build_stderr")" == *'built image did not yield its expected identity'* ]] ||
    fail 'provider build accepted an unverified content-selected tag'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'unverified provider capture was not removed'

write_fixture unrelated.txt $'dirty\n'
run_provider_build
[[ "$build_status" == 2 && ! -s "$build_stdout" && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'uncommitted or untracked changes'* ]] ||
    fail 'provider build admitted a dirty checkout to Docker'
git -C "$fixture" restore -- unrelated.txt

mkdir -p \
    "$fixture/models/e_01_jvae_nmrexp/build/lib" \
    "$fixture/models/e_01_jvae_nmrexp/dist"
run_provider_build
[[ "$build_status" == 2 && ! -s "$build_stdout" && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'host-side Python package output exists'* && \
    "$(<"$build_stderr")" == *'residue: models/e_01_jvae_nmrexp/build'* && \
    "$(<"$build_stderr")" == *'residue: models/e_01_jvae_nmrexp/dist'* ]] ||
    fail 'provider build admitted ignored host-side Python package output'
rm -rf -- \
    "$fixture/models/e_01_jvae_nmrexp/build" \
    "$fixture/models/e_01_jvae_nmrexp/dist"

run_provider_build RUNNER_INPUT_ORIGIN='command line'
[[ "$build_status" == 2 && ! -s "$build_stdout" && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'RUNNER is not an input'* ]] ||
    fail 'provider build admitted a runner selector'

readonly runner_check_log="$work/runner-build.check.log"
readonly runner_stdout="$work/runner-build.stdout"
readonly runner_stderr="$work/runner-build.stderr"

run_runner_build() {
    : > "$docker_log"
    : > "$runner_check_log"
    : > "$runner_stdout"
    : > "$runner_stderr"
    rm -f -- "$build_retire_log"
    set +e
    env \
        PATH="$test_tools:$PATH" \
        TMPDIR="$build_tmp" \
        IMAGE_PLATFORM=linux/amd64 \
        NETWORK_INTERFACE_INPUT_ORIGIN=undefined NETWORK_INTERFACE_INPUT='' \
        RUNNER_INPUT=test_runner \
        RUNNER_INPUT_ORIGIN='command line' \
        TARGET_INPUT=cpu \
        TARGET_INPUT_ORIGIN='command line' \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_BUILD_RETIRE_LOG="$build_retire_log" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$cpu_id" \
        FAKE_DOCKER_IMAGE_REVISION="$revision" \
        FAKE_DOCKER_RUNNER_REF=test_runner \
        FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.test-runner.v1 \
        FAKE_DOCKER_RUNNER_TARGET=cpu \
        FAKE_RUNNER_CHECK_LOG="$runner_check_log" \
        "$@" \
        "$fixture/scripts/provider-deployment.sh" runner-build \
        > "$runner_stdout" 2> "$runner_stderr"
    runner_build_status=$?
    set -e
}

run_runner_build
mapfile -t build_commands < "$docker_log"
[[ "$runner_build_status" == 0 && ! -s "$runner_stderr" && \
    "$(<"$runner_check_log")" == '--target cpu' && \
    ${#build_commands[@]} -eq 6 && \
    "${build_commands[0]}" == *'run --rm --cidfile '* && \
    "${build_commands[1]}" == *"build --pull=false --network none --platform linux/amd64"* && \
    "${build_commands[1]}" == *"--build-arg RUNNER_TARGET=cpu"* && \
    "${build_commands[1]}" == *"--build-arg RUNNER_REF=test_runner"* && \
    "${build_commands[1]}" == *"--build-arg RUNNER_CONTRACT_ID=fixture.test-runner.v1"* && \
    "${build_commands[1]}" == *"--build-arg SOURCE_REVISION=$revision"* && \
    "${build_commands[1]}" == *"--build-arg IMAGE_INPUT_ID=$cpu_id"* && \
    "${build_commands[1]}" == *'--file models/test_runner/runner/Dockerfile.runner -'* && \
    "${build_commands[4]}" == "tag sha256:0000000000000000000000000000000000000000000000000000000000000001 $runner_reference" && \
    "$(<"$runner_stdout")" == \
        "built and verified $runner_reference image=sha256:0000000000000000000000000000000000000000000000000000000000000001 revision=$revision inputs=$cpu_id" ]] ||
    { printf 'runner status: %s\n' "$runner_build_status" >&2; cat "$runner_stderr" "$docker_log" >&2; fail 'runner build did not publish and verify its exact selected target'; }
[[ -f "$build_retire_log" ]] || fail 'runner build did not retire images after releasing its lock'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'runner stream capture was not removed'

run_runner_build FAKE_IMAGE_RETIRE_STATUS=7
[[ "$runner_build_status" == 0 && -f "$build_retire_log" && \
    "$(<"$runner_stdout")" == *'built and verified'* && \
    "$(<"$runner_stderr")" == *'retirement did not complete'* ]] ||
    fail 'retirement failure changed the completed runner build outcome'

run_runner_build FAKE_RUNNER_CHECK_STATUS=7
[[ "$runner_build_status" == 7 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == \
        *'No runner image build or disposable runner service was started'* ]] ||
    fail 'runner build did not preserve its input-check failure'

run_runner_build FAKE_RUNNER_CHECK_STATUS=124
[[ "$runner_build_status" == 124 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == *'status 124'* && \
    "$(<"$runner_stderr")" == *'outer deadline 10m'* ]] ||
    fail 'runner build did not explain its bounded input-check failure'

run_runner_build \
    FAKE_RUNNER_CHECK_MUTATE_PATH="$fixture/unrelated.txt"
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == *'uncommitted or untracked changes'* ]] ||
    fail 'runner build admitted checkout drift after its input check'
git -C "$fixture" restore -- unrelated.txt

run_runner_build FAKE_DOCKER_BUILD_STATUS=124
mapfile -t build_commands < "$docker_log"
[[ "$runner_build_status" == 124 && ! -f "$build_retire_log" && ! -s "$runner_stdout" && \
    ${#build_commands[@]} -eq 2 && \
    "$(<"$runner_stderr")" == *'no new input tag was published'* && \
    "$(<"$runner_stderr")" == *'outer deadline 6h'* ]] ||
    fail 'runner build did not preserve its six-hour deadline failure'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'runner stream capture was not removed'

run_runner_build FAKE_DOCKER_RUNNER_TARGET=cuda
mapfile -t build_commands < "$docker_log"
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    ${#build_commands[@]} -eq 3 && \
    "$(<"$runner_stderr")" == *'requires target cpu'* ]] ||
    fail 'runner build accepted an image with the wrong target label'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'runner stream capture was not removed'

run_runner_build FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.other-contract.v1
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    "$(<"$runner_stderr")" == *'requires contract fixture.test-runner.v1'* ]] ||
    fail 'runner build accepted an image with the wrong contract label'

write_fixture models/test_runner/magnet_runner_contracts/runner_test_runner/identity.py \
    $'RUNNER_REF = "other_runner"\nRUNNER_CONTRACT_ID = "fixture.test-runner.v1"\nRUNNER_IMAGE_ENVIRONMENT = "E01_RUNNER_IMAGE_REF"\nRUNNER_GPU_DEVICE_ENVIRONMENT = "E01_GPU_DEVICE"\n'
commit_fixture 'mismatch runner identity' >/dev/null
run_runner_build
[[ "$runner_build_status" == 2 && ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == *'captured identity selects other_runner'* ]] ||
    fail 'runner build admitted a captured identity for another runner'
write_fixture models/test_runner/magnet_runner_contracts/runner_test_runner/identity.py \
    $'RUNNER_REF = "test_runner"\nRUNNER_CONTRACT_ID = "fixture.test-runner.v1"\nRUNNER_IMAGE_ENVIRONMENT = "E01_RUNNER_IMAGE_REF"\nRUNNER_GPU_DEVICE_ENVIRONMENT = "E01_GPU_DEVICE"\n'
revision=$(commit_fixture 'restore runner identity')

run_runner_build FAKE_RUNNER_CHECK_COMMIT_REPO="$fixture"
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == \
        *'revision changed while the selected runner inputs were checked'* ]] ||
    fail 'runner build admitted a different clean revision after its input check'

readonly config_stdout="$work/deployment-config.stdout"
readonly config_stderr="$work/deployment-config.stderr"
readonly e01_runner_image_env=E01_RUNNER_IMAGE_REF
readonly e01_gpu_env=E01_GPU_DEVICE
readonly e01_binding_env=E01_BINDING_CONFIG_PATH
readonly e01_secret_env=E01_SECRET_ROOT
readonly other_runner_image_env=OTHER_RUNNER_IMAGE_REF
readonly other_gpu_env=OTHER_GPU_DEVICE
readonly other_binding_env=OTHER_BINDING_CONFIG_PATH
readonly other_secret_env=OTHER_SECRET_ROOT
readonly embedded_binding_env=EMBEDDED_FIXTURE_BINDING_CONFIG_PATH
readonly embedded_secret_env=EMBEDDED_FIXTURE_SECRET_ROOT
readonly cpu_variables=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nE01_RUNNER_IMAGE_REF true\nIMAGE_PLATFORM true\n'
readonly cuda_variables=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nE01_GPU_DEVICE true\nE01_RUNNER_IMAGE_REF true\nIMAGE_PLATFORM true\n'
readonly two_implementation_variables=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nE01_RUNNER_IMAGE_REF true\nOTHER_GPU_DEVICE true\nOTHER_RUNNER_IMAGE_REF true\nIMAGE_PLATFORM true\n'
readonly provider_echo_names="PROVIDER_IMAGE_REF $e01_runner_image_env \
PROVIDER_DEPLOYMENT $e01_gpu_env \
PROVIDER_CONFIG_PATH $e01_binding_env PROVIDER_SIGNING_CREDENTIAL_PATH \
$e01_secret_env"
readonly two_implementation_echo_names="$e01_runner_image_env \
$other_runner_image_env $e01_gpu_env $other_gpu_env $e01_binding_env \
$other_binding_env $e01_secret_env $other_secret_env"
readonly mixed_implementation_echo_names="$e01_runner_image_env \
$e01_gpu_env $e01_binding_env $embedded_binding_env $e01_secret_env \
$embedded_secret_env"

run_named_deployment_action() {
    local action=$1 stdout=$2 stderr=$3
    shift 3
    set +e
    env \
        PATH="$test_tools:$PATH" IMAGE_PLATFORM=linux/amd64 \
        DEPLOYMENT_INPUT=test DEPLOYMENT_INPUT_ORIGIN='command line' \
        DOCKER_HOST="unix://$work/fake-docker.sock" \
        MAGNET_DOCKER_ENDPOINT="unix://$work/fake-docker.sock" \
        XDG_RUNTIME_DIR="$work/runtime" \
        RUNNER_INPUT_ORIGIN=undefined TARGET_INPUT_ORIGIN=undefined \
        GPU_DEVICE_INPUT_ORIGIN=undefined \
        PROVIDER_LOCALHOST=0 "$@" \
        "$fixture/scripts/provider-deployment.sh" "$action" \
        > "$stdout" 2> "$stderr"
    deployment_action_status=$?
    set -e
}

run_deployment_config() {
    local preview_revision preview_product preview_id
    preview_revision="$(git -C "$fixture" rev-parse HEAD)"
    preview_product="$(python3 -B -P "$fixture/scripts/toml-to-bash.py" string "$fixture/config/deployments/test/deployment.toml" product_id)" || preview_product=default
    preview_id="$(input_id "$preview_revision" provider "$preview_product" 2>/dev/null)" || preview_id=$provider_id
    : > "$docker_log"
    : > "$config_stdout"
    : > "$config_stderr"
    run_named_deployment_action config "$config_stdout" "$config_stderr" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$preview_id" FAKE_DOCKER_IMAGE_REVISION="$preview_revision" \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$provider_echo_names" \
        "$@"
    config_status=$deployment_action_status
}

# A preview resolves the provider image, freezes selected inputs and removes its private staging.
write_fixture unrelated.txt $'dirty preview\n'
run_deployment_config
mapfile -t config_commands < <(sed -n '/^compose .* config/p' "$docker_log")
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    ${#config_commands[@]} -eq 2 && \
    "${config_commands[0]}" == \
        *"-f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml config --variables"* && \
    "${config_commands[1]}" == \
        *"-p magnet-deploy-provider-test --project-directory $fixture -f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml -f $fixture/compose/provider.yml -f $fixture/models/e_01_jvae_nmrexp/provider/provider.compose.yml -f $fixture/compose/provider-deployment.yml -f "*"/config/delivery.compose.json config"* && \
    "$(<"$config_stdout")" == *"PROVIDER_IMAGE_REF=sha256:0000000000000000000000000000000000000000000000000000000000000001"* && \
    "$(<"$config_stdout")" == *"$e01_runner_image_env=$runner_reference"* && \
    "$(<"$config_stdout")" == *"PROVIDER_DEPLOYMENT=test"* && \
    "$(<"$config_stdout")" == *"PROVIDER_CONFIG_PATH=$fixture/secrets/deployments/test/bundles/generation-"*"/config/provider.toml"* && \
    "$(<"$config_stdout")" == *"$e01_binding_env=$fixture/secrets/deployments/test/bundles/generation-"*"/config/implementations/e01.toml"* && \
    "$(<"$config_stdout")" == *"PROVIDER_SIGNING_CREDENTIAL_PATH=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/provider.signing.private.json"* && \
    "$(<"$config_stdout")" == *"$e01_secret_env=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/implementations/e01"* ]] ||
    fail "deployment config did not atomically project its exact committed inputs: $(<"$config_stderr")"
[[ -z "$(find "$fixture/secrets/deployments/test/bundles" -mindepth 1 -print -quit)" ]] ||
    fail 'successful preview retained its private input staging'
run_deployment_config FAKE_DOCKER_IDENTITY_RUN_STATUS=23
[[ "$config_status" == 2 && ! -s "$config_stdout" && \
    "$(<"$config_stderr")" == *'creation of probe magnet-deploy-provider-test-input-identity may still be pending'* && \
    "$(<"$config_stderr")" == *'Rerun the same provider deployment operation to reconcile it.'* ]] ||
    fail "ambiguous identity-probe failure was not preserved (status=$config_status; stderr=$(<"$config_stderr"))"
run_deployment_config FAKE_IDENTITY_RETIREMENT_STATUS=2
[[ "$config_status" == 2 && ! -s "$config_stdout" && \
    "$(<"$config_stderr")" == *'host process did not retire'* && \
    "$(<"$config_stderr")" == *'No deployment inputs were staged'* ]] ||
    fail 'unconfirmed identity-probe process retirement allowed input staging'
run_deployment_config FAKE_DELIVERY_MUTATE_DEFINITION=1
[[ "$config_status" == 0 && "$(<"$fixture/secrets/deployments/test/api.toml")" == 'definition = "changed"' ]] ||
    fail 'preview did not freeze the captured definition across source mutation'
assert_file_contains "$docker_log" "dst=/grants$fixture/selected-credential.json,readonly" \
    'freeze did not receive the exact selected credential grant'
assert_file_contains "$docker_log" "dst=/grants$fixture/selected-ca.crt,readonly" \
    'freeze did not receive the exact selected CA grant'
assert_file_excludes "$docker_log" '/unselected/' 'helper received an unselected trust input'
printf '%s\n' 'definition = "captured"' > "$fixture/secrets/deployments/test/api.toml"
chmod 0600 "$fixture/secrets/deployments/test/api.toml"

git -C "$fixture" restore -- unrelated.txt

run_deployment_config \
    RUNNER_INPUT_ORIGIN='command line' RUNNER_INPUT=other_runner
[[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
    "$(<"$config_stderr")" == *"RUNNER is not an input to repository operation 'config'"* ]] ||
    fail 'deployment config accepted a product-owned runner selector'

cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets-cuda.toml" \
    "$fixture/config/deployments/test/deployment.toml"
run_deployment_config FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cuda_variables"
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    "$(<"$config_stdout")" == *"$e01_runner_image_env=$cuda_reference"* && \
    "$(<"$config_stdout")" == \
        *"$e01_gpu_env=GPU-11111111-2222-3333-4444-555555555555"* ]] ||
    fail 'deployment config did not project the target-declared GPU input'
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets.toml" \
    "$fixture/config/deployments/test/deployment.toml"

run_deployment_config TARGET_INPUT_ORIGIN='command line'
[[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
    "$(<"$config_stderr")" == *"TARGET is not an input"* ]] ||
    fail 'deployment config accepted command-line target authority'

run_deployment_config GPU_DEVICE_INPUT_ORIGIN='command line'
[[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
    "$(<"$config_stderr")" == *"GPU_DEVICE is not an input"* ]] ||
    fail 'deployment config accepted command-line GPU authority'

run_deployment_config FAKE_DOCKER_COMPOSE_CONFIG_STATUS=7
[[ "$config_status" == 7 && ! -s "$config_stdout" ]] ||
    fail 'failed deployment config published a partial preview'

run_deployment_config FAKE_DOCKER_COMPOSE_VARIABLES_STATUS=7
[[ "$config_status" == 7 && ! -s "$config_stdout" ]] ||
    fail 'runner-input inspection failure lost deployment-preview context'

select_two_implementation_deployment() {
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/provider-deployment-two-implementations.toml" \
        "$fixture/products/default/provider-deployment.toml"
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets-two-implementations.toml" \
        "$fixture/config/deployments/test/deployment.toml"
}

select_mixed_deployment() {
    cp -- "$source_root/repository_checks/fixtures/provider-products/mixed.toml" \
        "$fixture/products/default/provider-deployment.toml"
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets.toml" \
        "$fixture/config/deployments/test/deployment.toml"
}

select_runnerless_deployment() {
    # This fixture switches both the default and explicitly named product to
    # a runnerless declaration; unrelated products remain independent.
    cp -- "$source_root/repository_checks/fixtures/provider-products/runnerless.toml" \
        "$fixture/products/default/provider-deployment.toml"
    mkdir -p "$fixture/products/runnerless_fixture/provider"
    cp -- "$source_root/repository_checks/fixtures/provider-products/runnerless.toml" \
        "$fixture/products/runnerless_fixture/provider-deployment.toml"
    cp -- "$fixture/products/default/provider/product.py" \
        "$fixture/products/default/provider/pyproject.toml" \
        "$fixture/products/runnerless_fixture/provider/"
    write_fixture products/runnerless_fixture/provider/image-inputs.txt \
        $'products/runnerless_fixture/provider/product.py\nproducts/runnerless_fixture/provider/pyproject.toml\n'
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets-runnerless.toml" \
        "$fixture/config/deployments/test/deployment.toml"
}

select_two_implementation_deployment
duplicate_manifest_cases=(
    $'implementation_ref = "e01"\nrunner_ref = "other_runner"\n'
    'repeats implementation ref: e01'
    $'implementation_ref = "other"\nrunner_ref = "test_runner"\n'
    'repeats runner ref: test_runner'
)
for ((case_index = 0; case_index < ${#duplicate_manifest_cases[@]}; case_index += 2)); do
    write_fixture models/other/provider/deployment.toml \
        "${duplicate_manifest_cases[case_index]}"
    run_deployment_config
    [[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
        "$(<"$config_stderr")" == *"${duplicate_manifest_cases[case_index + 1]}"* ]] ||
        fail 'provider product accepted duplicate implementation authority'
done
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/implementation-deployment-other.toml" \
    "$fixture/models/other/provider/deployment.toml"

two_implementation_revision=$(commit_fixture 'select two fixture implementations')
two_provider_id=$(input_id "$two_implementation_revision" provider)
mkdir "$work/provider-two-implementations"
"$fixture/scripts/image-build-inputs.sh" materialize provider \
    "$two_implementation_revision" linux/amd64 \
    "$work/provider-two-implementations" >/dev/null
[[ "$two_provider_id" != "$provider_id" ]] ||
    fail 'selecting another implementation did not alter provider inputs'
list_context_paths "$work/provider-two-implementations" "$work/provider-two-paths"
comm -13 "$work/provider-singleton-paths" "$work/provider-two-paths" \
    > "$work/provider-added-paths"
comm -23 "$work/provider-singleton-paths" "$work/provider-two-paths" \
    > "$work/provider-removed-paths"
printf '%s\n' \
    models/other/provider/binding.py \
    models/other/provider/deployment.toml \
    models/other/pyproject.toml > "$work/expected-paths"
[[ ! -s "$work/provider-removed-paths" ]] && \
    diff -u "$work/expected-paths" "$work/provider-added-paths" ||
    fail 'provider context omitted a selected implementation closure'
two_e01_id=$(input_id "$two_implementation_revision" runner test_runner cpu)
two_e01_reference="$(
    "$fixture/scripts/local-image-reference.sh" \
        runner "$two_e01_id" test_runner cpu
)"
other_id=$(input_id "$two_implementation_revision" runner other_runner edge)
other_reference="$(
    "$fixture/scripts/local-image-reference.sh" \
        runner "$other_id" other_runner edge
)"

run_deployment_config \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$two_implementation_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$two_implementation_echo_names"
mapfile -t config_commands < <(sed -n '/^compose .* config/p' "$docker_log")
two_config_output="$(<"$config_stdout")"
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    ${#config_commands[@]} -eq 3 && \
    "${config_commands[0]}" == *"models/test_runner/runner/targets/cpu/serve.compose.yml config --variables"* && \
    "${config_commands[1]}" == *"models/other_runner/runner/targets/edge/serve.compose.yml config --variables"* && \
    "${config_commands[2]}" == \
        *"-f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml -f $fixture/models/other_runner/runner/serve.compose.yml -f $fixture/models/other_runner/runner/targets/edge/serve.compose.yml -f $fixture/compose/provider.yml -f $fixture/models/e_01_jvae_nmrexp/provider/provider.compose.yml -f $fixture/models/other/provider/provider.compose.yml -f $fixture/compose/provider-deployment.yml -f "*"/config/delivery.compose.json config"* && \
    "$two_config_output" == *"$e01_runner_image_env=$two_e01_reference"* && \
    "$two_config_output" == *"$other_runner_image_env=$other_reference"* && \
    "$two_config_output" == *"$e01_gpu_env="$'\n'* && \
    "$two_config_output" == *"$other_gpu_env=GPU-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"* && \
    "$two_config_output" == *"$other_binding_env=$fixture/secrets/deployments/test/bundles/generation-"*"/config/implementations/other.toml"* && \
    "$two_config_output" == *"$other_secret_env=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/implementations/other"* ]] ||
    fail 'deployment config did not render every implementation in product order'

select_mixed_deployment
mixed_revision=$(commit_fixture 'select mixed runner-backed and embedded fixture implementations')
mixed_provider_id=$(input_id "$mixed_revision" provider)
mkdir "$work/provider-mixed"
"$fixture/scripts/image-build-inputs.sh" materialize provider \
    "$mixed_revision" linux/amd64 "$work/provider-mixed" >/dev/null
list_context_paths "$work/provider-mixed" "$work/provider-mixed-paths"
comm -13 "$work/provider-singleton-paths" "$work/provider-mixed-paths" \
    > "$work/provider-added-paths"
comm -23 "$work/provider-singleton-paths" "$work/provider-mixed-paths" \
    > "$work/provider-removed-paths"
printf '%s\n' \
    models/embedded_fixture/provider/deployment.toml \
    models/embedded_fixture/provider/embedded_fixture.toml.example \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/about/hello.md \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/analysis_failure_policy.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/analysis_failure_policy.toml \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/binding.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/binding_config_v1.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/identity.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/runtime_owner.py \
    models/embedded_fixture/provider/provider.compose.yml \
    models/embedded_fixture/pyproject.toml > "$work/expected-paths"
[[ "$mixed_provider_id" != "$provider_id" && \
    ! -s "$work/provider-removed-paths" ]] && \
    diff -u "$work/expected-paths" "$work/provider-added-paths" ||
    fail 'provider context omitted the runnerless implementation closure'

run_deployment_config \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names"
mapfile -t config_commands < <(sed -n '/^compose .* config/p' "$docker_log")
mixed_config_output="$(<"$config_stdout")"
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    ${#config_commands[@]} -eq 2 && \
    "${config_commands[0]}" == *"models/test_runner/runner/targets/cpu/serve.compose.yml config --variables"* && \
    "${config_commands[1]}" == \
        *"-f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml -f $fixture/compose/provider.yml -f $fixture/models/e_01_jvae_nmrexp/provider/provider.compose.yml -f $fixture/models/embedded_fixture/provider/provider.compose.yml -f $fixture/compose/provider-deployment.yml -f "*"/config/delivery.compose.json config"* && \
    "$mixed_config_output" == *"$e01_runner_image_env=$two_e01_reference"* && \
    "$mixed_config_output" == *"$embedded_binding_env=$fixture/secrets/deployments/test/bundles/generation-"*"/config/implementations/embedded_fixture.toml"* && \
    "$mixed_config_output" == *"$embedded_secret_env=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/implementations/embedded_fixture"* && \
    "$mixed_config_output" != *'EMBEDDED_FIXTURE_RUNNER_IMAGE_REF'* && \
    "$mixed_config_output" != *'EMBEDDED_FIXTURE_GPU_DEVICE'* ]] ||
    fail 'mixed deployment did not render the runnerless provider contribution without runner inputs'

write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations.embedded_fixture]\ntarget = []\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'implementation without a runner requirement: embedded_fixture'* ]] ||
    fail 'deployment targets accepted a runnerless implementation'

write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations.foreign]\ntarget = []\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'foreign implementation: foreign'* ]] ||
    fail 'deployment targets interpreted a foreign implementation body'

write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations]\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'do not match the runner-backed provider implementations'* ]] ||
    fail 'deployment targets accepted a missing runner-backed implementation'

select_runnerless_deployment
commit_fixture 'capture runnerless preview product' >/dev/null
write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "runnerless_fixture"\n\n[implementations.""]\ntarget = "cpu"\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'keys cannot represent empty table keys'* ]] ||
    fail 'runnerless deployment targets accepted an empty implementation key'

cp -- "$source_root/repository_checks/fixtures/image-build-inputs/provider-deployment.toml" \
    "$fixture/products/default/provider-deployment.toml"
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets.toml" \
    "$fixture/config/deployments/test/deployment.toml"
commit_fixture 'restore singleton deployment fixture' >/dev/null

provider_image_id="sha256:$(printf '1%.0s' {1..64})"
runner_image_id="sha256:$(printf '2%.0s' {1..64})"
cp -- "$source_root/repository_checks/fixtures/fake-image-identity-resolver.sh" \
    "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
commit_fixture 'install deployment-up image fixture' >/dev/null
readonly up_stdout="$work/deployment-up.stdout"
readonly up_stderr="$work/deployment-up.stderr"
readonly runner_container_id="$(printf 'a%.0s' {1..64})"
readonly provider_container_id="$(printf 'b%.0s' {1..64})"
readonly retired_runner_container_id="$(printf 'd%.0s' {1..64})"
readonly singleton_runner_images="test_runner=$runner_image_id"
readonly singleton_running_containers=$'runner-e01='"$runner_container_id"$'\nprovider='"$provider_container_id"
readonly singleton_container_images="$runner_container_id=$runner_image_id
$provider_container_id=$provider_image_id"
readonly owned_retired_topology=$'provider\tFalse\t'"$provider_container_id"$'\t'"$fixture"$'\ttest\nrunner\tFalse\t'"$retired_runner_container_id"$'\t'"$fixture"$'\ttest'
readonly malformed_owned_topology=$'runner/[old]\tFalse\t'"$retired_runner_container_id"$'\t'"$fixture"$'\ttest'
run_deployment_up() {
    : > "$docker_log"
    run_named_deployment_action up "$up_stdout" "$up_stderr" \
        XDG_RUNTIME_DIR="$work/runtime" \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_ROUTE_CHECKOUT="$fixture" \
        FAKE_VOLUME_SELECTED_PATH="$work/route-project" \
        FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
        FAKE_RUNNER_IMAGE_IDS="$singleton_runner_images" \
        FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$provider_contract_inventory" \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$provider_echo_names" \
        FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\nrunner-e01\n' \
        FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\nrunner-session-e01\n' \
        FAKE_DOCKER_RUNNING_CONTAINERS="$singleton_running_containers" \
        FAKE_DOCKER_CONTAINER_IMAGES="$singleton_container_images" "$@"
    up_status=$deployment_action_status
}

run_deployment_up FAKE_INITIAL_NAMESPACE_STATUS=1
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'Cannot determine provider identity probe identities'* && \
    "$(<"$up_stderr")" == *'before the identity probe was created'* && \
    "$(<"$up_stderr")" == *'No deployment inputs were staged.'* ]] ||
    fail 'an unqualified map-reader namespace created or admitted a provider identity probe'
assert_file_excludes "$docker_log" 'run --detach' \
    'an unqualified map-reader namespace created an identity probe'

run_deployment_up FAKE_DELIVERY_FREEZE_STATUS=7
[[ "$up_status" == 7 && ! -s "$up_stdout" && \
    "$(<"$up_stderr")" == *'selected provider inputs could not be frozen'* ]] ||
    fail 'failed input freezing did not preserve its refusal before replacement'
assert_file_excludes "$docker_log" ' stop provider' \
    'failed input freezing stopped the incumbent provider'
assert_file_excludes "$docker_log" ' up -d ' \
    'failed input freezing started deployment services'
[[ -z "$(find "$fixture/secrets/deployments/test/bundles" -mindepth 1 -print -quit)" ]] ||
    fail 'a retired failed freezer left unpublished inputs'

for missing_shared_volume in fixture-proxy-socket fixture-outbox-socket; do
    run_deployment_up FAKE_SHARED_VOLUME_MISSING="$missing_shared_volume"
    [[ "$up_status" != 0 && "$(<"$up_stderr")" == *'selected shared volume is unavailable'* ]] ||
        fail 'a missing shared socket volume did not refuse provider replacement'
    assert_file_excludes "$docker_log" ' run --name ' \
        'a missing shared socket volume started a one-off validator'
    assert_file_excludes "$docker_log" ' stop --timeout -1 provider' \
        'a missing shared socket volume stopped the incumbent'
done

for missing_shared_volume in fixture-proxy-socket fixture-outbox-socket; do
    run_deployment_up FAKE_SHARED_VOLUME_DISAPPEARS="$missing_shared_volume"
    [[ "$up_status" != 0 && "$(<"$up_stderr")" == *'selected shared volume is unavailable'* ]] ||
        fail 'a shared socket volume lost after startup validation did not refuse the signed read'
    assert_file_contains "$docker_log" ' validate-startup ' 'the disappearing-volume witness did not reach startup validation'
    assert_file_excludes "$docker_log" ' check-api ' 'a missing shared socket volume reached the signed read'
    assert_file_excludes "$docker_log" 'stop --timeout -1 provider' 'a missing shared socket volume stopped the incumbent'
    assert_file_excludes "$docker_log" 'volume create' 'provider validation created a shared volume'
    find "$fixture/secrets/deployments/test/bundles" -mindepth 1 -maxdepth 1 -type d -name 'generation-*' \
        -exec chmod -R u+w {} \; -exec rm -rf {} \;
done

run_deployment_up \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\n'
[[ "$up_status" != 0 && \
    "$(<"$up_stderr")" == *'runner-session-e01 volume'* ]] ||
    fail 'Cannot prove incomplete-runner-topology rejection: the fixture did not return its owning diagnostic.' \
        "$(<"$up_stderr")"
assert_file_excludes "$docker_log" ' run --name ' \
    'topology rejection started the provider validator'
assert_file_excludes "$docker_log" ' stop provider' \
    'topology rejection stopped the incumbent provider'

run_deployment_up \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'runner-session-e01\n'
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'provider-lifetime volume'* ]] ||
    fail 'provider replacement accepted a topology without its shared supervisor lifetime volume'
assert_file_excludes "$docker_log" ' run --name ' \
    'missing lifetime volume reached provider startup validation'
assert_file_excludes "$docker_log" ' stop --timeout ' \
    'missing lifetime volume stopped the incumbent provider'

for lifetime_record in \
    $'magnet-deploy-provider-test_provider-lifetime\tforeign-project\tprovider-lifetime\ttest' \
    $'magnet-deploy-provider-test_provider-lifetime\tmagnet-deploy-provider-test\tforeign-volume\ttest' \
    $'magnet-deploy-provider-test_provider-lifetime\tmagnet-deploy-provider-test\tprovider-lifetime\tforeign-deployment'; do
    run_deployment_up FAKE_DOCKER_VOLUME_OUTPUT="$lifetime_record"
    [[ "$up_status" == 2 && \
        "$(<"$up_stderr")" == *'provider-lifetime is not owned by this deployment'* ]] ||
        fail 'provider replacement accepted a lifetime volume with foreign ownership facts'
    assert_file_excludes "$docker_log" ' run --name ' \
        'foreign lifetime-volume ownership reached provider startup validation'
    assert_file_excludes "$docker_log" ' stop --timeout ' \
        'foreign lifetime-volume ownership stopped the incumbent provider'
done

run_deployment_up FAKE_DOCKER_PS_OUTPUT="$malformed_owned_topology"
[[ "$up_status" != 0 && "$(<"$up_stderr")" == *'malformed'* ]] ||
    fail 'provider replacement accepted a malformed owned service identity'
assert_file_excludes "$docker_log" ' stop provider' \
    'malformed service ownership stopped the incumbent provider'

run_deployment_up \
    FAKE_DOCKER_VOLUME_OUTPUT=$'magnet-deploy-provider-test_provider-lifetime\tmagnet-deploy-provider-test\tprovider-lifetime\ttest' \
    FAKE_DOCKER_COMPOSE_RUN_STATUS=7 \
    FAKE_DOCKER_COMPOSE_RUN_MUTATE_PATH="$fixture/config/deployments/test/provider.toml"
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 7 ]] || fail \
    "provider startup-validation fixture returned $up_status: $(<"$up_stderr")" \
    "fixture status: $(git -C "$fixture" status --short)"
[[ ! -s "$up_stdout" ]] ||
    fail 'provider startup-validation failure wrote stdout'
[[ ${#input_bundles[@]} -eq 1 ]] ||
    fail 'provider replacement did not retain exactly one input generation'
readonly input_bundle=${input_bundles[0]}
assert_file_equals "$input_bundle/config/provider.toml" 'config = 1' \
    'frozen provider config changed after the live config was edited'
assert_file_equals "$input_bundle/secrets/provider.signing.private.json" \
    '{"fixture": true}' 'frozen signing credential changed'
assert_file_equals "$input_bundle/config/implementations/e01.toml" 'e01 = 1' \
    'frozen implementation binding document changed'
assert_file_equals "$input_bundle/config/server-a-ca.crt" 'fixture CA' \
    'frozen selected CA certificate changed'
[[ -f "$input_bundle/secrets/implementations/e01/openai-chat-completions.d/.keep" ]] ||
    fail 'frozen implementation input omitted a directory entry'
assert_file_contains "$input_bundle/compose.yml" "$input_bundle" \
    'frozen Compose does not mount the retained input generation'
assert_file_excludes "$input_bundle/compose.yml" \
    "$fixture/config/deployments/test" \
    'frozen Compose still mounts live provider configuration'
assert_file_excludes "$input_bundle/compose.yml" \
    "$fixture/selected-credential.json" \
    'frozen Compose still mounts the live selected credential'
assert_file_excludes "$input_bundle/compose.yml" \
    "$fixture/secrets/deployments/test/implementations/e01" \
    'frozen Compose still mounts the live implementation input'
assert_file_excludes "$input_bundle/compose.yml" "$fixture/selected-ca.crt" \
    'frozen Compose still mounts the live selected CA certificate'
assert_file_contains "$up_stderr" 'startup validation' \
    'provider validation failure lost its operation context'
assert_file_contains "$up_stderr" 'input bundle retained' \
    'provider validation failure did not report retained inputs'
[[ -z "$(find "$input_bundle/config/provider.toml" \
    "$input_bundle/config/implementations" "$input_bundle/config/server-a-ca.crt" \
    "$input_bundle/secrets" -type f -perm /u+w -print -quit)" && \
    -z "$(find "$input_bundle" -type d -perm /u+w -print -quit)" ]] ||
    fail 'published runtime inputs or directories remain owner-writable'
[[ "$(stat -Lc '%a' -- "$input_bundle/config/deployment.toml")" == 600 && \
    "$(stat -Lc '%a' -- "$input_bundle/compose.yml")" == 400 && \
    "$(stat -Lc '%a' -- "$input_bundle/validation-route.compose.yml")" == 400 ]] ||
    fail 'published host-only deployment snapshots have unexpected permissions'

readonly stale_stage="$fixture/secrets/deployments/test/bundles/.staging.stale"
readonly external_sentinel="$work/external-input-sentinel"
printf 'unchanged\n' > "$external_sentinel"
chmod 0400 "$external_sentinel"
ln -s "$external_sentinel" "$stale_stage"
run_deployment_up \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" ]] ||
    fail "provider replacement did not reach healthy readiness: $(<"$up_stderr")"
assert_file_contains "$docker_log" 'volume inspect --format {{.Name}} fixture-proxy-socket' \
    'provider replacement did not inspect the shared proxy volume'
assert_file_contains "$docker_log" 'volume inspect --format {{.Name}} fixture-outbox-socket' \
    'provider replacement did not inspect the shared outbox volume'
assert_file_excludes "$docker_log" 'up -d --wait --wait-timeout 120 --no-build --pull never api' \
    'provider replacement started a private API proxy'
assert_file_contains "$docker_log" 'validation-route.compose.yml' \
    'signed validation did not use its isolated frozen route snapshot'
validation_start_line=$(first_file_line "$docker_log" 'volume inspect --format {{.Name}} fixture-proxy-socket')
validation_read_line=$(first_file_line "$docker_log" 'check-api /run/config/magnet-provider/provider.toml')
validation_cleanup_line=$(awk -v start="$validation_read_line" 'NR > start && /validation-route[.]compose[.]yml down --volumes --remove-orphans/ {print NR; exit}' "$docker_log")
provider_stop_line=$(first_file_line "$docker_log" 'stop --timeout -1 provider')
[[ -n "$validation_cleanup_line" ]] && (( validation_start_line < validation_read_line && validation_read_line < validation_cleanup_line && validation_cleanup_line < provider_stop_line )) ||
    fail 'shared-volume inspection and validation cleanup did not surround the signed read before incumbent stop'
[[ ${#input_bundles[@]} -eq 1 && ! -e "$input_bundle" && \
    ! -e "$stale_stage" && "$(stat -Lc '%a' "$external_sentinel")" == 400 && \
    "$(<"$external_sentinel")" == unchanged ]] ||
    fail 'healthy provider replacement retained superseded input generations'
assert_file_contains "$up_stdout" "inputs=${input_bundles[0]}" \
    'provider readiness did not identify its retained input generation'
route_container_id=$(printf 'd%.0s' {1..64})
route_status_row=$'service=api\toneoff=False\tdeployment=test\tid='"$route_container_id"$'\timage=fixture\tinputs=\trevision=\ttarget=\tstate=running\tstatus=healthy\tcheckout='"$fixture"
status_old_bundle="$fixture/secrets/deployments/test/bundles/generation-status"
mkdir "$status_old_bundle"
printf 'retained historical API composition\n' > "$status_old_bundle/compose.yml"
route_receipt=$'magnet-deploy-provider-test\tproxy\tfixture\ttest\t'"$status_old_bundle/compose.yml"$'\t'"$provider_image_id"
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="$route_status_row" FAKE_ROUTE_INSPECTION="$route_receipt"
[[ "$deployment_action_status" == 0 && "$(<"$up_stdout")" == *'service=api'* ]] ||
    fail "provider status did not recognize the route in its retained frozen plan: $(<"$up_stderr")"
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="$route_status_row" \
    FAKE_ROUTE_INSPECTION="${route_receipt/$'\tfixture\t'/$'\tforeign\t'}"
[[ "$deployment_action_status" != 0 ]] ||
    fail 'provider status accepted a route container with a foreign binding receipt'
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="${route_status_row/service=api/service=unapproved-name}" \
    FAKE_ROUTE_INSPECTION="$route_receipt" FAKE_ROUTE_SERVICE_NAME=unapproved-name
[[ "$deployment_action_status" != 0 ]] ||
    fail 'provider status accepted a route outside the SDK stable service names'
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="$route_status_row" FAKE_ROUTE_INSPECTION="$route_receipt" \
    FAKE_ROUTE_BAD_DEPENDENCY=1
[[ "$deployment_action_status" != 0 ]] ||
    fail 'provider status accepted a historical API route without its completed initializer'
rm -rf "$status_old_bundle"
provider_stop_line=$(first_file_line "$docker_log" 'stop --timeout -1 provider')
runner_reconciliation_line=$(first_file_line "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-e01')
(( provider_stop_line < runner_reconciliation_line )) ||
    fail 'obsolete owned services were not retired after the provider stopped'

readonly retired_api_bundle="$fixture/secrets/deployments/test/bundles/generation-retire"
readonly retired_api_volume=magnet-deploy-provider-test-route-old
readonly retired_api_receipt="$work/retired-api-volume"
mkdir "$retired_api_bundle"
printf 'retained old composition\n' > "$retired_api_bundle/compose.yml"
run_deployment_up \
    FAKE_OLD_API_VOLUME="$retired_api_volume" \
    FAKE_OLD_API_REMOVED="$retired_api_receipt" \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
[[ "$up_status" == 0 && -f "$retired_api_receipt" && ! -e "$retired_api_bundle" ]] ||
    fail 'provider replacement did not retire the unused old API volume before pruning its frozen inputs'
assert_file_excludes "$docker_log" 'volume rm fixture-proxy-socket' \
    'old API retirement attempted to remove the shared proxy socket'
assert_file_excludes "$docker_log" 'volume rm fixture-outbox-socket' \
    'old API retirement attempted to remove the shared outbox socket'

rm -f "$retired_api_receipt"
mkdir "$retired_api_bundle"
printf 'retained old composition\n' > "$retired_api_bundle/compose.yml"
run_deployment_up \
    FAKE_OLD_API_VOLUME=magnet-deploy-provider-test-route-fixture \
    FAKE_CURRENT_EXTERNAL_VOLUME=magnet-deploy-provider-test-route-fixture \
    FAKE_OLD_API_REMOVED="$retired_api_receipt" \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
[[ "$up_status" == 0 && ! -e "$retired_api_receipt" && ! -e "$retired_api_bundle" ]] ||
    fail 'provider replacement removed an API volume still used by the selected plan'

for retirement_failure in borrower foreign inspect replaced remove remove-after interrupt; do
    rm -f "$retired_api_receipt"
    mkdir "$retired_api_bundle"
    printf 'retained old composition\n' > "$retired_api_bundle/compose.yml"
    retirement_settings=()
    case "$retirement_failure" in
        borrower) retirement_settings+=(FAKE_OLD_API_BORROWER=1) ;;
        foreign) retirement_settings+=(FAKE_OLD_API_OWNER=foreign-project) ;;
        inspect) retirement_settings+=(FAKE_OLD_API_INSPECT_STATUS=7) ;;
        replaced)
            rm -f "$work/old-api-inspected"
            retirement_settings+=(FAKE_OLD_API_SWAP=1 FAKE_OLD_API_INSPECTED="$work/old-api-inspected")
            ;;
        remove) retirement_settings+=(FAKE_DOCKER_VOLUME_RM_STATUS=7) ;;
        remove-after) retirement_settings+=(FAKE_DOCKER_VOLUME_RM_STATUS=7 FAKE_OLD_API_REMOVE_AFTER=1) ;;
        interrupt) retirement_settings+=(FAKE_DOCKER_VOLUME_RM_STATUS=130 FAKE_OLD_API_REMOVE_AFTER=1) ;;
    esac
    run_deployment_up \
        FAKE_OLD_API_VOLUME="$retired_api_volume" \
        FAKE_OLD_API_REMOVED="$retired_api_receipt" \
        FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
        FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
        "${retirement_settings[@]}"
    [[ "$up_status" != 0 && -d "$retired_api_bundle" && \
        "$(<"$up_stderr")" == *'new provider may already be serving'* ]] ||
        fail "old API retirement did not retain ownership evidence after $retirement_failure"
    if [[ "$retirement_failure" == remove-after || "$retirement_failure" == interrupt ]]; then
        [[ -f "$retired_api_receipt" && "$(<"$up_stderr")" == *'may have been removed'* ]] ||
            fail 'old API retirement lost the uncertain removal effect'
        if [[ "$retirement_failure" == interrupt && "$up_status" != 130 ]]; then
            fail 'old API retirement lost the interrupted exit status'
        fi
    else
        [[ ! -f "$retired_api_receipt" ]] ||
            fail "old API retirement removed a volume after $retirement_failure"
    fi
    assert_file_excludes "$docker_log" 'volume rm fixture-proxy-socket' \
        'old API retirement attempted to remove the shared proxy socket'
    assert_file_excludes "$docker_log" 'volume rm fixture-outbox-socket' \
        'old API retirement attempted to remove the shared outbox socket'
    if [[ "$retirement_failure" == replaced ]]; then
        assert_file_contains "$up_stderr" 'changed during inspection' \
            'old API replacement lost its ownership-change diagnosis'
    fi
    rm -rf "$retired_api_bundle"
done

mkdir "$retired_api_bundle"
run_deployment_up \
    FAKE_OLD_API_VOLUME="$retired_api_volume" \
    FAKE_OLD_API_REMOVED="$retired_api_receipt" \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
[[ "$up_status" != 0 && -d "$retired_api_bundle" && \
    "$(<"$up_stderr")" == *'retained deployment plan is missing'* ]] ||
    fail 'old API retirement discarded a generation with missing ownership evidence'
rmdir "$retired_api_bundle"

for stop_status in 124 130 143; do
    run_deployment_up \
        FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
        FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
        FAKE_DOCKER_STOP_STATUS="$stop_status"
    [[ "$up_status" == "$stop_status" ]] ||
        fail 'unconfirmed provider stop lost its timeout or interruption status'
    assert_file_contains "$docker_log" 'stop --timeout -1 provider' \
        'provider replacement requested a finite force-kill timeout'
    if grep -F "compose -p magnet-deploy-provider-test --project-directory $fixture " "$docker_log" | grep -F ' up -d ' >/dev/null; then
        fail 'unconfirmed provider stop allowed production replacement containers to start'
    fi
    assert_file_contains "$up_stderr" 'may still be draining' \
        'unconfirmed provider stop omitted its retained-drain uncertainty'
done

run_deployment_up FAKE_DOCKER_COMPOSE_UP_STATUS=7
[[ "$up_status" == 7 && "$(<"$up_stderr")" == *'runner reconciliation did not complete'* ]] ||
    fail 'failed runner reconciliation lost its stopped-provider diagnosis'
assert_file_contains "$docker_log" ' check-api ' 'runner reconciliation preceded the signed candidate read'
assert_file_excludes "$docker_log" '--force-recreate provider' 'failed runner reconciliation started the provider'

run_deployment_up FAKE_DOCKER_DOWN_STATUS=7
[[ "$up_status" != 0 ]] || fail 'unconfirmed validation route cleanup allowed provider replacement'
assert_file_excludes "$docker_log" 'stop --timeout -1 provider' 'unconfirmed validation route cleanup stopped the incumbent'
[[ -n "$(find "$fixture/secrets/deployments/test/bundles" -name validation-route.compose.yml -print -quit)" ]] ||
    fail 'unconfirmed route cleanup discarded its retained generation'

run_deployment_up FAKE_VALIDATION_FOREIGN=1
[[ "$up_status" != 0 ]] || fail 'foreign validation-project container was accepted for cleanup'
assert_file_excludes "$docker_log" ' down --volumes --remove-orphans' 'foreign validation-project container reached removal'
assert_file_excludes "$docker_log" 'stop --timeout -1 provider' 'foreign validation-project container stopped the incumbent'

readonly orphan_generation="$fixture/secrets/deployments/test/bundles/generation-orphan"
mkdir "$orphan_generation"
for orphan_case in borrower inspection; do
    if [[ "$orphan_case" == borrower ]]; then
        run_deployment_up FAKE_VALIDATION_ORPHAN=1
    else
        run_deployment_up FAKE_VALIDATION_INSPECTION_STATUS=7
    fi
    [[ "$up_status" != 0 && -d "$orphan_generation" ]] ||
        fail "missing validation snapshot with $orphan_case was not retained"
    assert_file_excludes "$docker_log" 'stop --timeout -1 provider' \
        "missing validation snapshot with $orphan_case stopped the incumbent"
done
rmdir "$orphan_generation"

for stopped_record in $'running\t0\tfalse' $'exited\t137\tfalse' $'exited\t0\ttrue'; do
    run_deployment_up \
        FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
        FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
        FAKE_DOCKER_STOPPED_STATE_OUTPUT="$stopped_record"
    [[ "$up_status" != 0 ]] || fail 'unproved provider drain allowed replacement'
    if grep -F "compose -p magnet-deploy-provider-test --project-directory $fixture " "$docker_log" | grep -F ' up -d ' >/dev/null; then
        fail 'unproved provider drain allowed production runner reconciliation or replacement'
    fi
done

run_deployment_up \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
    FAKE_IMAGE_RETIRE_STATUS=7
[[ "$up_status" == 0 ]] || fail 'image-retirement failure changed successful deployment status'
assert_file_contains "$up_stdout" 'Provider deployment ready:' 'retirement failure lost successful readiness evidence'
assert_file_contains "$up_stderr" 'Provider deployment is ready' 'retirement failure claimed the deployment failed'
assert_file_contains "$up_stderr" 'packages/images/retire' 'retirement failure omitted its separate recovery command'

select_two_implementation_deployment
commit_fixture 'exercise two-implementation replacement' >/dev/null
other_runner_image_id="sha256:$(printf '3%.0s' {1..64})"
other_container_id="$(printf 'c%.0s' {1..64})"
two_runner_images="test_runner=$runner_image_id
other_runner=$other_runner_image_id"
two_running_containers="runner-e01=$runner_container_id
runner-other=$other_container_id
provider=$provider_container_id"
two_container_images="$runner_container_id=$runner_image_id
$other_container_id=$other_runner_image_id
$provider_container_id=$provider_image_id"
two_provider_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},{"implementation_ref":"other","runner_contract_id":"fixture.other-runner.v1","runner_ref":"other_runner"}],"product_id":"default"}'
run_deployment_up \
    FAKE_RUNNER_IMAGE_IDS="$two_runner_images" \
    FAKE_DOCKER_RUNNING_CONTAINERS="$two_running_containers" \
    FAKE_DOCKER_CONTAINER_IMAGES="$two_container_images" \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$two_provider_inventory" \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$two_implementation_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$two_implementation_echo_names" \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\nrunner-e01\nrunner-other\n' \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\nrunner-session-e01\nrunner-session-other\n' \
    FAKE_DOCKER_COMPOSE_CONFIG_MUTATE_PATH="$fixture/config/deployments/test/deployment.toml"
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" && \
    "$(<"$up_stdout")" == *'runners=2'* && ${#input_bundles[@]} -eq 1 && \
    -f "${input_bundles[0]}/config/deployment.toml" && \
    -f "${input_bundles[0]}/config/implementations/other.toml" && \
    -f "${input_bundles[0]}/secrets/implementations/other/batch-credentials.d/.keep" ]] ||
    fail "two-implementation replacement did not retain its complete product inputs: $(<"$up_stderr")"
assert_file_contains "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-e01 runner-other' \
    "provider replacement did not reconcile runners in product order: $(<"$docker_log")"
assert_file_contains "${input_bundles[0]}/compose.yml" \
    "$e01_runner_image_env=$runner_image_id" \
    'frozen composition omitted the exact E01 runner image'
assert_file_contains "${input_bundles[0]}/compose.yml" \
    "$other_runner_image_env=$other_runner_image_id" \
    'frozen composition omitted the exact other runner image'
e01_ps_line=$(first_file_line "$docker_log" \
    'ps -q --no-trunc --status running runner-e01')
e01_inspect_line=$(first_file_line "$docker_log" \
    "inspect --format {{.Image}} $runner_container_id")
other_ps_line=$(first_file_line "$docker_log" \
    'ps -q --no-trunc --status running runner-other')
other_inspect_line=$(first_file_line "$docker_log" \
    "inspect --format {{.Image}} $other_container_id")
provider_up_line=$(first_file_line "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never --force-recreate provider')
(( e01_ps_line < e01_inspect_line && \
    e01_inspect_line < other_ps_line && \
    other_ps_line < other_inspect_line && \
    other_inspect_line < provider_up_line )) ||
    fail 'provider replacement did not verify every runner before provider startup'
retirement_line=$(first_file_line "$docker_log" image-retirement-after-up)
(( provider_up_line < retirement_line )) || fail 'image retirement ran before provider startup completed'
assert_file_excludes "${input_bundles[0]}/config/deployment.toml" \
    'concurrent composition drift' \
    'frozen target selection changed with the live deployment document'

select_mixed_deployment
embedded_record='{"implementation_ref":"embedded_fixture"}'
mixed_provider_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},'"$embedded_record"'],"product_id":"default"}'
mixed_runner_backed_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},{"implementation_ref":"embedded_fixture","runner_contract_id":"fixture.other-runner.v1","runner_ref":"other_runner"}],"product_id":"default"}'
write_fixture models/embedded_fixture/provider/deployment.toml \
    $'implementation_ref = "embedded_fixture"\nrunner_ref = "other_runner"\n'
commit_fixture 'make only the host embedded fixture runner-backed' >/dev/null
run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory"
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'contract inventory does not match'* ]] ||
    fail 'host-only runner requirement was not rejected by product inventory reconciliation'
assert_file_excludes "$docker_log" ' run --name ' \
    'contract-inventory mismatch reached provider startup validation'

cp -- "$source_root/models/embedded_fixture/provider/deployment.toml" \
    "$fixture/models/embedded_fixture/provider/deployment.toml"
commit_fixture 'make the host embedded fixture runnerless again' >/dev/null
run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_runner_backed_inventory"
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'contract inventory does not match'* ]] ||
    fail 'installed-product-only runner requirement was not rejected by host inventory reconciliation'

run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names" \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\nrunner-e01\nrunner-embedded_fixture\n'
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'invented runner-embedded_fixture service'* ]] ||
    fail 'mixed deployment accepted an invented runnerless service'
assert_file_excludes "$docker_log" ' run --name ' \
    'invented runnerless service reached provider startup validation'

run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names" \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\nrunner-session-e01\nrunner-session-embedded_fixture\n'
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'invented runner-session-embedded_fixture volume'* ]] ||
    fail 'mixed deployment accepted an invented runnerless volume'
assert_file_excludes "$docker_log" ' run --name ' \
    'invented runnerless volume reached provider startup validation'

run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" && \
    "$(<"$up_stdout")" == *'runners=1'* && ${#input_bundles[@]} -eq 1 && \
    -f "${input_bundles[0]}/config/implementations/embedded_fixture.toml" && \
    -d "${input_bundles[0]}/secrets/implementations/embedded_fixture" ]] ||
    fail "mixed replacement did not retain runnerless provider inputs: $(<"$up_stderr")"
assert_file_contains "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-e01' \
    'mixed replacement did not reconcile its one declared runner'
assert_file_excludes "$docker_log" \
    'runner-embedded_fixture' \
    'mixed replacement reconciled its runnerless implementation'
assert_file_excludes "${input_bundles[0]}/compose.yml" \
    'EMBEDDED_FIXTURE_RUNNER_IMAGE_REF' \
    'mixed frozen composition invented a runner image input'

select_runnerless_deployment
: > "$work/runnerless-runner-check.log"
FAKE_RUNNER_CHECK_LOG="$work/runnerless-runner-check.log" \
    "$fixture/scripts/check-product-runner-inputs.sh" --product runnerless_fixture
[[ ! -s "$work/runnerless-runner-check.log" ]] ||
    fail 'product runner-input check invoked a runner for a runnerless implementation'
commit_fixture 'exercise provider-only replacement' >/dev/null
# A newly declared product is admitted by its manifest, not a code-maintained
# list of products. Deliberately withhold the wheelhouse after admission so the
# check can prove no source capture or Docker effect began.
run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=runnerless_fixture \
    WHEELHOUSE_INPUT_ORIGIN=undefined WHEELHOUSE_INPUT=''
[[ "$build_status" == 2 && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'WHEELHOUSE must be set on the make command line'* ]] ||
    fail 'declared runnerless product was rejected before ordinary build input admission'
runnerless_provider_inventory='{"implementations":['"$embedded_record"'],"product_id":"runnerless_fixture"}'
run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$runnerless_provider_inventory" \
    FAKE_RUNNER_IMAGE_IDS='' \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nIMAGE_PLATFORM true\n' \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$embedded_binding_env $embedded_secret_env" \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\n' \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\n' \
    FAKE_DOCKER_RUNNING_CONTAINERS="provider=$provider_container_id" \
    FAKE_DOCKER_CONTAINER_IMAGES="$provider_container_id=$provider_image_id" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" && \
    "$(<"$up_stdout")" == *'runners=0'* && ${#input_bundles[@]} -eq 1 && \
    -f "${input_bundles[0]}/config/implementations/embedded_fixture.toml" && \
    -d "${input_bundles[0]}/secrets/implementations/embedded_fixture" ]] ||
    fail "provider-only replacement did not reach healthy startup: $(<"$up_stderr")"
assert_file_excludes "$docker_log" 'models/test_runner/runner' \
    'provider-only replacement inspected runner Compose inputs'
assert_file_excludes "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-' \
    'provider-only replacement attempted runner reconciliation'
assert_file_contains "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never --force-recreate provider' \
    'provider-only replacement did not reach provider startup'
select_two_implementation_deployment
cp -- "$source_root/scripts/resolve-image-identity.sh" \
    "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
commit_fixture 'restore two-implementation deployment and image identity resolver' >/dev/null

readonly runner_runtime_stdout="$work/runner-runtime.stdout"
readonly runner_runtime_stderr="$work/runner-runtime.stderr"

run_runner_runtime() {
    local proof_action=runner-check
    if [[ "${1:-}" == runner-memory-check ]]; then
        proof_action=$1
        shift
    fi
    : > "$docker_log"
    : > "$runner_check_log"
    : > "$runner_runtime_stdout"
    : > "$runner_runtime_stderr"
    set +e
    env \
        PATH="$test_tools:$PATH" \
        XDG_RUNTIME_DIR="$work/runtime" \
        IMAGE_PLATFORM=linux/amd64 \
        RUNNER_INPUT=test_runner \
        RUNNER_INPUT_ORIGIN='command line' \
        TARGET_INPUT=cpu \
        TARGET_INPUT_ORIGIN='command line' \
        GPU_DEVICE_INPUT_ORIGIN=undefined \
        DEPLOYMENT_INPUT_ORIGIN=undefined \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_BUILD_RETIRE_LOG="$build_retire_log" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$cpu_id" \
        FAKE_DOCKER_IMAGE_REVISION="$revision" \
        FAKE_DOCKER_RUNNER_REF=test_runner \
        FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.test-runner.v1 \
        FAKE_DOCKER_RUNNER_TARGET=cpu \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_OUTPUT=$'services:\n  runner: {}\n' \
        FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider-check\nrunner\n' \
        FAKE_RUNNER_CHECK_LOG="$runner_check_log" \
        "$@" \
        "$fixture/scripts/provider-deployment.sh" "$proof_action" \
        > "$runner_runtime_stdout" 2> "$runner_runtime_stderr"
    runner_runtime_status=$?
    set -e
}

for outcome in success lost-volume lost-probe probe-failed; do
    rm -f "$work/runner-proof-state.json"
    lost=0
    [[ "$outcome" != lost-volume ]] || lost=1
    lost_probe=0
    [[ "$outcome" != lost-probe ]] || lost_probe=1
    failed_probe=0
    [[ "$outcome" != probe-failed ]] || failed_probe=1
    run_runner_runtime \
        FAKE_RUNNER_PROOF_MODE=1 \
        FAKE_RUNNER_PROOF_ENGINE="$source_root/repository_checks/fixtures/runner-proof-engine.py" \
        FAKE_RUNNER_PROOF_STATE="$work/runner-proof-state.json" \
        FAKE_RUNNER_PROOF_LOST_VOLUME="$lost" \
        FAKE_RUNNER_PROOF_LOST_PROBE="$lost_probe" \
        FAKE_RUNNER_PROOF_FAILED_PROBE="$failed_probe"
    if [[ "$outcome" == success ]]; then
        [[ "$runner_runtime_status" == 0 ]] || { cat "$runner_runtime_stderr" >&2; fail 'runner proof replacement did not complete'; }
        assert_file_contains "$runner_runtime_stdout" 'Runner composition proved:' 'runner proof replacement lost its result'
        assert_file_contains "$docker_log" 'volume rm ' 'runner proof did not remove its exact volume'
        assert_file_excludes "$docker_log" 'down --volumes' 'runner proof used broad Compose cleanup'
    elif [[ "$outcome" == probe-failed ]]; then
        [[ "$runner_runtime_status" == 17 ]] || fail 'runner proof lost the probe exit status'
        assert_file_contains "$runner_runtime_stderr" 'probe exited with status 17' 'runner proof hid the probe failure'
        assert_file_excludes "$docker_log" 'rm --force ' 'failed probe evidence was removed'
        assert_file_excludes "$docker_log" 'volume rm ' 'failed probe volume was removed'
        python3 - "$work/runner-proof-state.json" <<'PY'
import json, sys
state = json.load(open(sys.argv[1]))
assert state.get('volume') and set(state['containers']) == {'a' * 64, 'b' * 64}
PY
    else
        [[ "$runner_runtime_status" != 0 ]] || fail 'runner proof accepted a lost volume creation reply'
        assert_file_contains "$runner_runtime_stderr" 'creation outcome is uncertain' 'lost creation reply was not reported'
        assert_file_excludes "$docker_log" 'volume rm ' 'lost creation reply led to volume removal'
        assert_file_excludes "$docker_log" 'rm --force ' 'lost creation reply led to container removal'
        python3 - "$work/runner-proof-state.json" "$outcome" <<'PY'
import json, sys
state = json.load(open(sys.argv[1]))
assert state.get('volume'), 'uncertain volume was not retained'
if sys.argv[2] == 'lost-probe':
    assert set(state['containers']) == {'a' * 64, 'b' * 64}, 'uncertain probe or runner was not retained'
    assert state['containers']['a' * 64]['labels']['com.docker.compose.service'] == 'runner'
    assert state['containers']['b' * 64]['labels']['com.docker.compose.service'] == 'provider-check'
PY
    fi
done

rm -f "$work/runner-proof-state.json" "$work/runner-proof-held"
: > "$docker_log"
env PATH="$test_tools:$PATH" XDG_RUNTIME_DIR="$work/runtime" IMAGE_PLATFORM=linux/amd64 \
    RUNNER_INPUT=test_runner RUNNER_INPUT_ORIGIN='command line' \
    TARGET_INPUT=cpu TARGET_INPUT_ORIGIN='command line' GPU_DEVICE_INPUT_ORIGIN=undefined \
    DEPLOYMENT_INPUT_ORIGIN=undefined FAKE_DOCKER_LOG="$docker_log" \
    FAKE_DOCKER_IMAGE_INPUT_ID="$cpu_id" FAKE_DOCKER_IMAGE_REVISION="$revision" \
    FAKE_DOCKER_RUNNER_REF=test_runner FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.test-runner.v1 \
    FAKE_DOCKER_RUNNER_TARGET=cpu FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_OUTPUT=$'services:\n  runner: {}\n' \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider-check\nrunner\n' \
    FAKE_RUNNER_CHECK_LOG="$runner_check_log" FAKE_RUNNER_PROOF_MODE=1 \
    FAKE_RUNNER_PROOF_ENGINE="$source_root/repository_checks/fixtures/runner-proof-engine.py" \
    FAKE_RUNNER_PROOF_STATE="$work/runner-proof-state.json" \
    FAKE_RUNNER_PROOF_HOLD_VOLUME="$work/runner-proof-held" \
    "$fixture/scripts/provider-deployment.sh" runner-check > "$runner_runtime_stdout" 2> "$runner_runtime_stderr" &
proof_pid=$!
for ((attempt=0; attempt<200; attempt++)); do
    [[ ! -e "$work/runner-proof-held" ]] || break
    sleep 0.05
done
if [[ ! -e "$work/runner-proof-held" ]]; then
    kill "$proof_pid" 2>/dev/null || :
    wait "$proof_pid" 2>/dev/null || :
    fail 'runner proof cancellation fixture did not reach volume creation'
fi
kill -TERM "$proof_pid"
status=0
wait "$proof_pid" || status=$?
[[ "$status" == 143 ]] || fail 'runner proof did not preserve the termination status'
grep -Fq 'its Docker effect remains uncertain' "$runner_runtime_stderr" || {
    cat "$runner_runtime_stderr" >&2
    fail 'runner proof cancellation hid client uncertainty'
}
if kill -0 "$(<"$work/runner-proof-held")" 2>/dev/null; then
    fail 'runner proof cancellation returned while its client still ran'
fi
assert_file_contains "$docker_log" 'volume create' 'runner proof cancellation did not reach volume creation'
assert_file_excludes "$docker_log" 'volume rm ' 'runner proof cancellation removed an uncertain volume'
python3 - "$work/runner-proof-state.json" <<'PY'
import json, sys
assert json.load(open(sys.argv[1])).get('volume'), 'cancelled volume was not retained'
PY

# Bootstrap proof exercises host orchestration with an authored engine and
# fixtures. Actual CONNECT, TLS and child behavior are qualified elsewhere.
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/provider-deployment.toml" \
    "$fixture/products/default/provider-deployment.toml"
cp -- "$source_root/repository_checks/fixtures/fake-image-identity-resolver.sh" \
    "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
write_fixture products/default/deployment.toml.example \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations.e01]\ntarget = "cpu"\n'
write_fixture compose/provider-check.yml $'services:\n  fixture: {}\n'
write_fixture products/default/provider/proof/provider-check.compose.yml $'services: {}\n'
commit_fixture 'add provider proof host fixtures' >/dev/null

run_provider_bootstrap() {
    : > "$docker_log"
    rm -f "$work/proof-count" "$work/proof-project" "$work/route-project" "$work/proof-route-started" "$work/proof-fixture-started"
    run_named_deployment_action provider-check "$work/proof.stdout" "$work/proof.stderr" \
        DEPLOYMENT_INPUT_ORIGIN=undefined DEPLOYMENT_INPUT='' \
        RUNNER_INPUT_ORIGIN=undefined TARGET_INPUT_ORIGIN=undefined \
        FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
        FAKE_ROUTE_CHECKOUT="$fixture" \
        FAKE_RUNNER_IMAGE_IDS="$singleton_runner_images" \
        FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$provider_contract_inventory" \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$provider_echo_names" \
        FAKE_DOCKER_RUNNING_CONTAINERS="$singleton_running_containers" \
        FAKE_DOCKER_CONTAINER_IMAGES="$singleton_container_images" \
        FAKE_PROOF_MODE=1 FAKE_PROOF_COUNT_PATH="$work/proof-count" \
        FAKE_PROOF_PROJECT_PATH="$work/proof-project" FAKE_VOLUME_SELECTED_PATH="$work/route-project" \
        FAKE_PROOF_ROUTE_STARTED_PATH="$work/proof-route-started" \
        FAKE_PROOF_FIXTURE_STARTED_PATH="$work/proof-fixture-started" \
        FAKE_RUNNER_CHECK_LOG="$runner_check_log" "$@"
    proof_status=$deployment_action_status
}

run_provider_bootstrap FAKE_ACL_SET_STATUS=23
[[ "$proof_status" != 0 ]] || fail 'provider proof accepted an ACL setup failure'
assert_file_contains "$work/proof.stderr" 'default ACLs could not be removed' \
    'provider proof lost the ACL setup failure'
assert_file_excludes "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture' \
    'provider proof started the fixture after ACL setup failed'

for fault in network helper identity volume volume-inspect changed-volume foreign-container duplicate-container; do
    case "$fault" in
        network) run_provider_bootstrap FAKE_PROOF_NETWORK_INTERNAL=false ;;
        helper) run_provider_bootstrap FAKE_PROOF_HELPER_STATUS=7 ;;
        identity) run_provider_bootstrap FAKE_PROOF_FIXTURE_CHANGE=1 ;;
        volume) run_provider_bootstrap FAKE_FOREIGN_VOLUME_MODE=proof ;;
        volume-inspect) run_provider_bootstrap FAKE_FOREIGN_VOLUME_MODE=proof-inspect-fail ;;
        changed-volume) run_provider_bootstrap FAKE_FOREIGN_VOLUME_MODE=proof-after-start FAKE_PROOF_FIXTURE_CHANGE_AFTER_ROUTE=1 ;;
        foreign-container) run_provider_bootstrap FAKE_PROOF_FOREIGN_CONTAINER=1 FAKE_PROOF_FIXTURE_CHANGE=1 ;;
        duplicate-container) run_provider_bootstrap FAKE_PROOF_DUPLICATE_CONTAINER=1 FAKE_PROOF_FIXTURE_CHANGE=1 ;;
    esac
    [[ "$proof_status" != 0 ]] || fail "provider proof accepted $fault bootstrap failure"
    [[ "$(<"$docker_log")" == *'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture'* ]] ||
        fail "provider proof did not reach fixture bootstrap for $fault: $(<"$work/proof.stderr")"
    assert_file_contains "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture' \
        "provider proof did not start the fixture before $fault refusal"
    assert_file_excludes "$docker_log" 'up -d --no-recreate --no-build --pull never' \
        "provider proof started remaining services after $fault failure"
    if [[ "$fault" != network ]]; then
        assert_file_contains "$docker_log" 'network inspect' \
            "provider proof did not inspect its internal network before $fault refusal"
    fi
    case "$fault" in
        network) assert_file_contains "$work/proof.stderr" 'internal project receipt' 'proof network test did not reach receipt validation' ;;
        helper) assert_file_contains "$work/proof.stderr" 'fixture route could not be rendered' 'proof helper test did not reach route rendering' ;;
        identity) assert_file_contains "$work/proof.stderr" 'fixture identity or observed address changed' 'proof identity test did not reach the second observation' ;;
        volume) assert_file_contains "$work/proof.stderr" 'ownership does not match this deployment' 'proof volume test did not reach ownership validation' ;;
        volume-inspect) assert_file_contains "$work/proof.stderr" 'Docker could not confirm its ownership' 'proof volume test did not reach failed inspection' ;;
        changed-volume)
            assert_file_contains "$docker_log" 'up -d --wait --wait-timeout 120 --no-recreate --no-build --pull never api' \
                'changed proof volume was tested before route startup'
            assert_file_contains "$work/proof.stderr" 'ownership does not match this deployment' 'changed proof volume did not reach cleanup ownership validation'
            ;;
    esac
    if [[ "$fault" == volume || "$fault" == volume-inspect || "$fault" == changed-volume ]]; then
        assert_file_excludes "$docker_log" 'compose-route.yml down --timeout 0 --volumes --remove-orphans' \
            'proof cleanup used the route-bearing snapshot after refusing a foreign volume'
    fi
    if [[ "$fault" == foreign-container || "$fault" == duplicate-container ]]; then
        fixture_start_line=$(first_file_line "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture')
        if awk -v start="$fixture_start_line" 'NR > start && / (kill|down) / {found=1} END {exit !found}' "$docker_log"; then
            fail 'foreign proof container reached kill or down during cleanup'
        fi
        assert_file_contains "$work/proof.stderr" 'unconfirmed container ownership; preserving it and fixture' \
            "$fault did not retain its fixture"
    fi
    if [[ "$fault" == network || "$fault" == helper || "$fault" == identity ]]; then
        fixture_start_line=$(first_file_line "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture')
        if ! awk -v start="$fixture_start_line" 'NR > start && / down --timeout 0 --volumes --remove-orphans/ {found=1} END {exit !found}' "$docker_log"; then
            fail "owned proof fixture did not reach confirmed cleanup after $fault refusal"
        fi
    fi
done

run_provider_bootstrap FAKE_DOCKER_DOWN_STATUS=7
[[ "$proof_status" != 0 ]] || fail 'provider proof accepted uncertain project cleanup'
assert_file_contains "$work/proof.stderr" 'preserving private fixture' \
    'uncertain proof cleanup did not retain its fixture'

select_two_implementation_deployment
cp -- "$source_root/scripts/resolve-image-identity.sh" "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
revision=$(commit_fixture 'restore product after provider proof host fixtures')

# Dirty and remove selected worktree files after capturing the revision. The
# materialized context must still come exclusively from that Git snapshot.
write_fixture models/test_runner/runner/common.py $'DIRTY=1\n'
chmod 0755 "$fixture/models/test_runner/runner/common.py"
rm "$fixture/models/test_runner/runner/targets/cpu/requirements.lock"
mkdir "$work/context"
captured_cpu_id="$(
    "$fixture/scripts/image-build-inputs.sh" materialize runner "$revision" \
        linux/amd64 test_runner cpu "$work/context"
)"
[[ "$captured_cpu_id" == "$cpu_id" ]] ||
    fail 'runner ID and materialized context disagree'
printf '%s\n' \
    models/test_runner/magnet_runner_contracts/runner_test_runner/identity.py \
    models/test_runner/runner/Dockerfile.runner \
    models/test_runner/runner/build-requirements.lock \
    models/test_runner/runner/common.py \
    models/test_runner/runner/targets/cpu/requirements.lock \
    provider-core-native-install.lock \
    provider-core-release.json \
    scripts/provider-wheel-report.py \
    scripts/runner-wheel-report.py \
    scripts/stage-wheels.py \
    shared/protocol.py \
    wheelhouse-tool-release.json > "$work/expected-paths"
find "$work/context" -mindepth 1 ! -type d -printf '%P\n' | LC_ALL=C sort \
    > "$work/actual-paths"
diff -u "$work/expected-paths" "$work/actual-paths" ||
    fail 'runner context did not contain exactly the selected target inputs'
git -C "$fixture" cat-file blob \
    "$revision:models/test_runner/runner/common.py" > "$work/expected-common"
git -C "$fixture" cat-file blob \
    "$revision:models/test_runner/runner/targets/cpu/requirements.lock" \
    > "$work/expected-lock"
[[ "$(stat -c '%a' "$work/context/models/test_runner/runner/common.py")" == 644 ]] && \
    cmp --silent "$work/expected-common" \
        "$work/context/models/test_runner/runner/common.py" && \
    cmp --silent "$work/expected-lock" \
        "$work/context/models/test_runner/runner/targets/cpu/requirements.lock" ||
    fail 'runner context did not preserve the captured Git bytes and mode'
git -C "$fixture" restore -- \
    models/test_runner/runner/build-requirements.lock \
    models/test_runner/runner/common.py \
    models/test_runner/runner/targets/cpu/requirements.lock

write_fixture unrelated.txt $'two\n'
revision=$(commit_fixture unrelated)
provider_after_unrelated=$(input_id "$revision" provider)
cpu_after_unrelated=$(input_id "$revision" runner test_runner cpu)
[[ "$provider_after_unrelated" == "$two_provider_id" && \
    "$cpu_after_unrelated" == "$cpu_id" ]] || fail \
    'unrelated revision change altered a component input ID'

write_fixture models/e_01_jvae_nmrexp/provider/binding.py $'BINDING=2\n'
revision=$(commit_fixture selected-binding)
[[ "$(input_id "$revision" provider)" != "$two_provider_id" ]] ||
    fail 'a selected binding change did not alter provider inputs'
write_fixture models/e_01_jvae_nmrexp/provider/binding.py $'BINDING=1\n'
revision=$(commit_fixture restore-binding)
[[ "$(input_id "$revision" provider)" == "$two_provider_id" ]] ||
    fail 'restoring a selected binding did not restore provider inputs'

rm "$fixture/models/other/provider/image-inputs.txt"
revision=$(commit_fixture 'remove selected binding manifest')
if input_id "$revision" provider >/dev/null 2>&1; then
    fail 'provider inputs accepted a selected implementation without a manifest'
fi
write_fixture models/other/provider/image-inputs.txt \
    $'models/other/provider/binding.py\nmodels/other/pyproject.toml\n'
revision=$(commit_fixture 'restore selected binding manifest')

write_fixture shared/protocol.py $'PROTOCOL=2\n'
revision=$(commit_fixture shared)
changed_cpu_id=$(input_id "$revision" runner test_runner cpu)
changed_cuda_id=$(input_id "$revision" runner test_runner cuda)
[[ "$(input_id "$revision" provider)" != "$provider_id" && \
    "$changed_cpu_id" != "$cpu_id" && "$changed_cuda_id" != "$cuda_id" ]] ||
    fail 'shared input change did not alter every owning component ID'

write_fixture models/test_runner/runner/targets/cpu/requirements.lock $'cpu==2 \\\n    --hash=sha256:'"${core_digest%% *}"$'\n'
revision=$(commit_fixture cpu-lock)
cpu_after_lock_id=$(input_id "$revision" runner test_runner cpu)
[[ "$cpu_after_lock_id" != "$changed_cpu_id" && \
    "$(input_id "$revision" runner test_runner cuda)" == "$changed_cuda_id" ]] ||
    fail 'one target lock altered the wrong runner input identity'

chmod 0755 "$fixture/models/test_runner/runner/targets/cpu/requirements.lock"
revision=$(commit_fixture executable-target-lock)
if input_id "$revision" runner test_runner cpu >/dev/null 2>&1; then
    fail 'executable runner target lock was accepted'
fi
chmod 0644 "$fixture/models/test_runner/runner/targets/cpu/requirements.lock"
revision=$(commit_fixture regular-target-lock)
[[ "$(input_id "$revision" runner test_runner cpu)" == "$cpu_after_lock_id" ]] ||
    fail 'restoring the runner target lock mode did not restore its identity'

chmod 0755 "$fixture/models/test_runner/runner/common.py"
revision=$(commit_fixture executable-mode)
[[ "$(input_id "$revision" runner test_runner cpu)" != "$cpu_after_lock_id" ]] ||
    fail 'Git executable intent did not affect runner input identity'
mkdir "$work/executable-context"
"$fixture/scripts/image-build-inputs.sh" materialize runner "$revision" \
    linux/amd64 test_runner cpu "$work/executable-context" >/dev/null
[[ "$(stat -c '%a' "$work/executable-context/models/test_runner/runner/common.py")" == 755 ]] ||
    fail 'runner context did not preserve executable Git intent'
[[ "$(
    "$fixture/scripts/image-build-inputs.sh" id runner "$revision" \
        linux/arm64 test_runner cpu
)" != "$(input_id "$revision" runner test_runner cpu)" ]] ||
    fail 'platform did not affect runner input identity'

write_fixture models/test_runner/runner/image-inputs.txt \
    $'models/test_runner/runner/Dockerfile.runner\nmodels/test_runner/runner/build-requirements.lock\nmodels/test_runner/runner/common.py\nmodels/test_runner/runner/targets/\nshared/protocol.py\n'
revision=$(commit_fixture target-tree)
if input_id "$revision" runner test_runner cpu >/dev/null 2>&1; then
    fail 'runner common manifest admitted the target tree'
fi

write_fixture containers/provider/image-inputs.txt \
    $'containers/provider/Dockerfile\nprovider/\nprovider/process.py\nshared/protocol.py\n'
revision=$(commit_fixture overlapping-inputs)
if input_id "$revision" provider >/dev/null 2>&1; then
    fail 'provider manifest admitted a path already selected by a tree'
fi

rm "$fixture/containers/provider/image-inputs.txt"
ln -s provider/ "$fixture/containers/provider/image-inputs.txt"
revision=$(commit_fixture symlink-manifest)
if input_id "$revision" provider >/dev/null 2>&1; then
    fail 'symlinked image input manifest was accepted'
fi

printf '%s\n' \
    'image build input identities, contexts, and deployment preview are coherent'
#!/bin/sh\nprintf "other_runner\\n" >> "${FAKE_RUNNER_CHECK_LOG:?}"\n'
chmod 0755 "$fixture/models/other_runner/runner/check-inputs.sh"
: > "$product_checks"
FAKE_RUNNER_CHECK_LOG="$product_checks" "$fixture/scripts/check-product-runner-inputs.sh"
mapfile -t called_runners < "$product_checks"
[[ ${#called_runners[@]} -eq 2 && -z ${called_runners[0]} && ${called_runners[1]} == other_runner ]] ||
    fail 'the full product inventory skipped a runner or checked a shared runner twice'
: > "$product_checks"
FAKE_RUNNER_CHECK_LOG="$product_checks" \
    "$fixture/scripts/check-product-runner-inputs.sh" --product extra_fixture
[[ "$(<"$product_checks")" == other_runner ]] ||
    fail 'the selected product inspected unrelated runner inputs'
: > "$product_checks"
if FAKE_RUNNER_CHECK_LOG="$product_checks" \
    "$fixture/scripts/check-product-runner-inputs.sh" --product absent_product \
    > /dev/null 2> "$work/product-selection.stderr"; then
    fail 'undeclared product was admitted for runner input checks'
fi
[[ ! -s "$product_checks" ]] ||
    fail 'undeclared product caused runner input checks before admission'
write_fixture products/extra_fixture/provider-deployment.toml \
    
git -C "$fixture" config user.name 'Image Input Check'
git -C "$fixture" config user.email 'image-input-check@example.invalid'
git -C "$fixture" config core.filemode true

commit_fixture() {
    git -C "$fixture" add --all
    git -C "$fixture" commit --quiet -m "$1"
    git -C "$fixture" rev-parse --verify HEAD
}

input_id() {
    local revision=$1 role=$2
    shift 2
    "$fixture/scripts/image-build-inputs.sh" id "$role" "$revision" \
        linux/amd64 "$@"
}

revision=$(commit_fixture initial)
provider_id=$(input_id "$revision" provider)
cpu_id=$(input_id "$revision" runner test_runner cpu)
cuda_id=$(input_id "$revision" runner test_runner cuda)
mkdir "$work/provider-initial"
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 "$work/provider-initial" >/dev/null
assert_context_paths "$work/provider-initial" \
    'provider context did not contain exactly its selected product closure' \
    containers/provider/Dockerfile \
    models/e_01_jvae_nmrexp/provider/binding.py \
    models/e_01_jvae_nmrexp/provider/deployment.toml \
    models/e_01_jvae_nmrexp/pyproject.toml \
    products/default/provider-deployment.toml \
    products/default/provider/product.py \
    products/default/provider/pyproject.toml \
    provider-core-install.lock \
    provider-core-release.json \
    provider/process.py \
    pyproject.toml \
    requirements.lock \
    scripts/provider-wheel-report.py \
    scripts/stage-wheels.py \
    shared/protocol.py \
    wheelhouse-tool-release.json
cp "$work/actual-paths" "$work/provider-singleton-paths"
mkdir "$work/provider-stream"
"$fixture/scripts/image-build-inputs.sh" materialize-stream provider "$revision" \
    linux/amd64 default "$work/provider-stream" "$work/provider-sources.json" >/dev/null
printf 'changed after Git capture\n' > "$work/provider-stream/provider/process.py"
python3 -I - "$work/provider-sources.json" "$work/provider-stream/provider/process.py" <<'PY'
import hashlib, json, pathlib, sys
entries = json.loads(pathlib.Path(sys.argv[1]).read_text())
entry = next(item for item in entries if item['destination'] == 'source/provider/process.py')
assert entry['sha256'] == hashlib.sha256(b'PROVIDER=1\n').hexdigest()
assert entry['sha256'] != hashlib.sha256(pathlib.Path(sys.argv[2]).read_bytes()).hexdigest()
assert entry['executable'] is False
PY

# The second real product must change only its selected closure, not the
# default identity. Capture actual lightweight G01 declarations/packages;
# inference and artifact canaries must remain outside the builder context.
mkdir -p "$fixture/products/g01_local" "$fixture/models/g_01_nmr_forward/provider" \
    "$fixture/models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward"
cp -a -- "$source_root/products/g01_local/." "$fixture/products/g01_local/"
cp -a -- "$source_root/models/g_01_nmr_forward/magnet_runner_contracts" \
    "$fixture/models/g_01_nmr_forward/"
cp -a -- "$source_root/models/g_01_nmr_forward/provider/magnet_provider_bindings" \
    "$fixture/models/g_01_nmr_forward/provider/"
for file in deployment.toml image-inputs.txt; do
    cp -- "$source_root/models/g_01_nmr_forward/provider/$file" \
        "$fixture/models/g_01_nmr_forward/provider/$file"
done
cp -- "$source_root/models/g_01_nmr_forward/pyproject.toml" \
    "$fixture/models/g_01_nmr_forward/pyproject.toml"
cp -- "$source_root/models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/client_input.py" \
    "$fixture/models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/"
solvent_resource=magnet/datasets/nmrexp/jslots=8__maxbad=1000__trace=0__v1/20260205-195935/solvent_vocab.json
mkdir -p "$fixture/models/g_01_nmr_forward/${solvent_resource%/*}"
cp -- "$source_root/models/g_01_nmr_forward/$solvent_resource" \
    "$fixture/models/g_01_nmr_forward/$solvent_resource"
write_fixture models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/inference_canary.py $'NOT_PROVIDER_INPUT=1\n'
write_fixture models/g_01_nmr_forward/runner/release/checkpoint_canary.pt $'NOT_PROVIDER_INPUT\n'
revision=$(commit_fixture 'add independent G01 local product')
[[ "$(input_id "$revision" provider)" == "$provider_id" && \
    "$(input_id "$revision" provider default)" == "$provider_id" ]] ||
    fail 'adding or explicitly selecting G01 changed the default provider input identity'
g01_provider_id=$(input_id "$revision" provider g01_local)
[[ "$g01_provider_id" != "$provider_id" ]] || fail 'G01 selection reused the default provider identity'
mkdir "$work/provider-explicit-default" "$work/provider-g01"
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 default "$work/provider-explicit-default" >/dev/null
diff -qr "$work/provider-initial" "$work/provider-explicit-default" ||
    fail 'explicit default selection changed the captured files or bytes'
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 g01_local "$work/provider-g01" >/dev/null
assert_context_paths "$work/provider-g01" 'G01 provider context differs from its lightweight installed closure' \
    containers/provider/Dockerfile \
    models/g_01_nmr_forward/magnet/datasets/nmrexp/jslots=8__maxbad=1000__trace=0__v1/20260205-195935/solvent_vocab.json \
    models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/client_input.py \
    models/g_01_nmr_forward/magnet_runner_contracts/runner_g_01_nmr_forward/identity.py \
    models/g_01_nmr_forward/magnet_runner_contracts/runner_g_01_nmr_forward/session.py \
    models/g_01_nmr_forward/provider/deployment.toml \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/about/hello.md \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/analysis_failure_policy.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/analysis_failure_policy.toml \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/binding.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/binding_config_v2.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/identity.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/processor.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/prompts/interpreter.md \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/provider_input.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/runner.py \
    models/g_01_nmr_forward/pyproject.toml \
    products/g01_local/provider-deployment.toml \
    products/g01_local/provider/magnet_provider_products/g01_local/__init__.py \
    products/g01_local/provider/magnet_provider_products/g01_local/command.py \
    products/g01_local/provider/pyproject.toml \
    provider-core-install.lock \
    provider-core-release.json \
    provider/process.py \
    pyproject.toml \
    requirements.lock \
    scripts/provider-wheel-report.py \
    scripts/stage-wheels.py \
    shared/protocol.py \
    wheelhouse-tool-release.json
# Combined selection reuses the existing fixture E01 authority and adds only
# the real lightweight E02/G01 packages. It must not broaden sibling captures.
mkdir -p "$fixture/products/proart" "$fixture/models/e_02_ch_nmrexp/provider" \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp"
cp -a -- "$source_root/products/proart/." "$fixture/products/proart/"
cp -a -- "$source_root/models/e_02_ch_nmrexp/magnet_runner_contracts" \
    "$fixture/models/e_02_ch_nmrexp/"
cp -a -- "$source_root/models/e_02_ch_nmrexp/provider/magnet_provider_bindings" \
    "$fixture/models/e_02_ch_nmrexp/provider/"
cp -a -- "$source_root/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input" \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/"
for file in deployment.toml image-inputs.txt; do
    cp -- "$source_root/models/e_02_ch_nmrexp/provider/$file" \
        "$fixture/models/e_02_ch_nmrexp/provider/$file"
done
cp -- "$source_root/models/e_02_ch_nmrexp/pyproject.toml" \
    "$fixture/models/e_02_ch_nmrexp/pyproject.toml"
write_fixture models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/inference_canary.py $'NOT_PROVIDER_INPUT=1\n'
write_fixture models/e_02_ch_nmrexp/runner/release/checkpoint_canary.pt $'NOT_PROVIDER_INPUT\n'
revision=$(commit_fixture 'add combined ProArt selection')
proart_provider_id=$(input_id "$revision" provider proart)
[[ "$proart_provider_id" =~ ^sha256:[0-9a-f]{64}$ && \
    "$proart_provider_id" != "$provider_id" && "$proart_provider_id" != "$g01_provider_id" && \
    "$(input_id "$revision" provider)" == "$provider_id" && \
    "$(input_id "$revision" provider default)" == "$provider_id" && \
    "$(input_id "$revision" provider g01_local)" == "$g01_provider_id" ]] ||
    fail 'combined selection changed sibling input identities or reused one'
mkdir "$work/provider-proart"
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 proart "$work/provider-proart" >/dev/null
# Prior assertions established both sibling contexts. Reuse only their shared
# implementation/core leaves, excluding each sibling product package.
{
    sed '/^products\//d' "$work/provider-singleton-paths"
    sed '/^products\//d' "$work/actual-paths"
    printf '%s\n' \
        models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py \
        models/e_02_ch_nmrexp/magnet_runner_contracts/runner_e_02_ch_nmrexp/identity.py \
        models/e_02_ch_nmrexp/magnet_runner_contracts/runner_e_02_ch_nmrexp/session.py \
        models/e_02_ch_nmrexp/provider/deployment.toml \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/__init__.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/about/hello.md \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/analysis_failure_policy.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/analysis_failure_policy.toml \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/binding.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/binding_config_v2.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/binding_policy.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/generation_backend.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/identity.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/processor.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/prompts/interpreter.md \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/provider_input.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/runner.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/unix_runner_backend.py \
        models/e_02_ch_nmrexp/pyproject.toml \
        products/proart/provider-deployment.toml \
        products/proart/provider/magnet_provider_products/proart/__init__.py \
        products/proart/provider/magnet_provider_products/proart/command.py \
        products/proart/provider/pyproject.toml
} | LC_ALL=C sort -u > "$work/proart-expected-paths"
list_context_paths "$work/provider-proart" "$work/proart-actual-paths"
diff -u "$work/proart-expected-paths" "$work/proart-actual-paths" ||
    fail 'ProArt capture differs from the closed three-binding source set'
printf '\n# combined selected drift\n' >> \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py"
revision=$(commit_fixture 'change combined-only E02 input')
[[ "$(input_id "$revision" provider proart)" != "$proart_provider_id" && \
    "$(input_id "$revision" provider)" == "$provider_id" && \
    "$(input_id "$revision" provider g01_local)" == "$g01_provider_id" ]] ||
    fail 'selected E02 drift missed ProArt or altered a sibling identity'
cp -- "$source_root/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py" \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py"
revision=$(commit_fixture 'restore combined-only E02 input')
[[ "$(input_id "$revision" provider proart)" == "$proart_provider_id" ]] ||
    fail 'restoring selected E02 bytes did not restore ProArt identity'
for product in '' '../default' 'missing_product' 'bad__key'; do
    if input_id "$revision" provider "$product" > /dev/null 2> "$work/product-rejection"; then
        fail 'malformed or unavailable committed product declaration was accepted'
    fi
done
printf '\n# unselected fixture drift\n' >> \
    "$fixture/models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py"
revision=$(commit_fixture 'change unselected embedded fixture binding')
[[ "$(input_id "$revision" provider)" == "$provider_id" ]] ||
    fail 'the unselected embedded fixture altered default provider inputs'
cp -- "$source_root/models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py" \
    "$fixture/models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py"
revision=$(commit_fixture 'restore unselected embedded fixture binding')
provider_contract_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"}],"product_id":"default"}'
for identity in "$provider_id" "$cpu_id" "$cuda_id"; do
    [[ "$identity" =~ ^sha256:[0-9a-f]{64}$ ]] ||
        fail 'image input identity is malformed'
done
[[ "$cpu_id" != "$cuda_id" ]] || fail 'runner target did not affect image input ID'

provider_reference="$(
    "$fixture/scripts/local-image-reference.sh" provider "$provider_id"
)"
runner_reference="$(
    "$fixture/scripts/local-image-reference.sh" runner "$cpu_id" \
        test_runner cpu
)"
cuda_reference="$(
    "$fixture/scripts/local-image-reference.sh" runner "$cuda_id" \
        test_runner cuda
)"
readonly docker_log="$work/provider-build.docker.log"
readonly build_stdout="$work/provider-build.stdout"
readonly build_stderr="$work/provider-build.stderr"
readonly build_tmp="$work/provider-build-tmp"
readonly build_retire_log="$work/image-retirement-after-build"
interactive_build_choice=0
mkdir "$build_tmp"

run_provider_build() {
    : > "$docker_log"
    : > "$build_stdout"
    : > "$build_stderr"
    rm -f -- "$build_retire_log"
    local -a invocation=(setsid --wait "$fixture/scripts/provider-deployment.sh" provider-build)
    if (( interactive_build_choice == 1 )); then
        local interactive_command
        printf -v interactive_command '%q provider-build' "$fixture/scripts/provider-deployment.sh"
        invocation=(timeout --signal=TERM --kill-after=2s 15s script -qec "$interactive_command" /dev/null)
    fi
    set +e
    env \
        PATH="$test_tools:$PATH" \
        TMPDIR="$build_tmp" \
        IMAGE_PLATFORM=linux/amd64 \
        NETWORK_INTERFACE_INPUT_ORIGIN=undefined NETWORK_INTERFACE_INPUT='' \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_BUILD_RETIRE_LOG="$build_retire_log" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$provider_id" \
        FAKE_DOCKER_IMAGE_REVISION="$revision" \
        FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$provider_contract_inventory" \
        "$@" \
        "${invocation[@]}" \
        > "$build_stdout" 2> "$build_stderr"
    build_status=$?
    set -e
}

for product_input in \
    'PRODUCT_INPUT_ORIGIN=environment' \
    'PRODUCT_INPUT_ORIGIN=file' \
    'PRODUCT_INPUT=' \
    'PRODUCT_INPUT=../default' \
    'PRODUCT_INPUT=unknown'; do
    run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=default "$product_input"
    [[ "$build_status" == 2 && ! -s "$docker_log" && \
        -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] ||
        fail 'invalid PRODUCT selection reached source capture or Docker effects'
done
g01_inventory='{"implementations":[{"implementation_ref":"g01","runner_contract_id":"magnet.g01.runner.v1","runner_ref":"g_01_nmr_forward"}],"product_id":"g01_local"}'
for product_action in config down provider-interpreter-outage-check runner-build; do
    : > "$docker_log"
    if env PATH="$test_tools:$PATH" FAKE_DOCKER_LOG="$docker_log" \
        PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=g01_local \
        "$fixture/scripts/provider-deployment.sh" "$product_action" \
        > "$build_stdout" 2> "$build_stderr"; then
        fail 'PRODUCT reached an unrelated deployment, resilience or runner action'
    fi
    [[ ! -s "$docker_log" && "$(<"$build_stderr")" == *'Cannot use PRODUCT'* ]] ||
        fail 'wrong-action PRODUCT rejection missed its owner or reached Docker effects'
done
run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=g01_local \
    FAKE_DOCKER_IMAGE_INPUT_ID="$g01_provider_id" \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$g01_inventory"
[[ "$build_status" == 0 && ! -s "$build_stderr" && \
    "$(cat "$docker_log")" == *"PROVIDER_CONTRACT_INVENTORY=$g01_inventory"* && \
    "$(<"$build_stdout")" == *"inputs=$g01_provider_id" ]] ||
    fail "G01 product image build did not use its captured identity and declared inventory build argument: $(cat "$build_stderr")"
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'G01 stream capture was not removed'

proart_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},{"implementation_ref":"e02","runner_contract_id":"magnet.e02.runner.v3","runner_ref":"e_02_ch_nmrexp"},{"implementation_ref":"g01","runner_contract_id":"magnet.g01.runner.v1","runner_ref":"g_01_nmr_forward"}],"product_id":"proart"}'
run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=proart \
    FAKE_DOCKER_IMAGE_INPUT_ID="$proart_provider_id" \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$proart_inventory"
[[ "$build_status" == 0 && ! -s "$build_stderr" && \
    "$(cat "$docker_log")" == *"PROVIDER_CONTRACT_INVENTORY=$proart_inventory"* && \
    "$(<"$build_stdout")" == *"inputs=$proart_provider_id" ]] ||
    fail 'ProArt build did not use its selected identity and three-contract inventory'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'ProArt stream capture was not removed'

# Cache selection is explicit; missing or relative paths must fail before Docker.
for invalid_choice in \
    'WHEELHOUSE_INPUT_ORIGIN=environment' \
    'WHEELHOUSE_INPUT=' \
    'WHEELHOUSE_INPUT=relative' \
    'WHEELHOUSE_INPUT=/missing-wheel-cache'; do
    run_provider_build "$invalid_choice"
    [[ "$build_status" == 2 && ! -s "$docker_log" && \
        -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] ||
        fail 'invalid wheelhouse selection reached Docker or retained capture'
done
run_provider_build WHEELHOUSE_INPUT_ORIGIN=undefined WHEELHOUSE_INPUT=''
[[ "$build_status" == 2 && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'must be set on the make command line'* ]] ||
    fail 'an unattended provider build silently selected a cache'

run_provider_build NETWORK_INTERFACE_INPUT_ORIGIN='command line' NETWORK_INTERFACE_INPUT=system
[[ "$build_status" == 2 && ! -s "$docker_log" ]] ||
    fail 'offline provider build accepted a network-route input'

run_provider_build FAKE_MUTATE_PATH="$fixture/unrelated.txt"
[[ "$build_status" == 0 && ! -s "$build_stderr" ]] ||
    fail 'provider build did not accept its verified captured context'
mapfile -t build_commands < "$docker_log"
[[ ${#build_commands[@]} -eq 7 && \
    "${build_commands[0]}" == *'run --rm --cidfile '* && \
    "${build_commands[0]}" == *'--pull=missing --network=none'* && \
    "${build_commands[1]}" == *"build --pull=false --network none --platform linux/amd64"* && \
    "${build_commands[1]}" == *"--build-arg SOURCE_REVISION=$revision"* && \
    "${build_commands[1]}" == *"--build-arg IMAGE_INPUT_ID=$provider_id"* && \
    "${build_commands[1]}" == *"--build-arg PROVIDER_CONTRACT_INVENTORY=$provider_contract_inventory"* && \
    "${build_commands[1]}" == *'--file source/containers/provider/Dockerfile -'* && \
    "${build_commands[5]}" == "tag sha256:0000000000000000000000000000000000000000000000000000000000000001 $provider_reference" && \
    "$(<"$build_stdout")" == \
        "built and verified $provider_reference image=sha256:0000000000000000000000000000000000000000000000000000000000000001 revision=$revision inputs=$provider_id" ]] ||
    fail 'provider build did not publish and verify its exact captured identity'
[[ -f "$build_retire_log" ]] || fail 'provider build did not retire images after releasing its lock'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'provider stream capture was not removed'
git -C "$fixture" restore -- unrelated.txt

run_provider_build FAKE_IMAGE_RETIRE_STATUS=7
[[ "$build_status" == 0 && -f "$build_retire_log" && \
    "$(<"$build_stdout")" == *'built and verified'* && \
    "$(<"$build_stderr")" == *'image was prepared'* && \
    "$(<"$build_stderr")" == *'retirement did not complete'* ]] ||
    fail 'retirement failure changed the completed provider build outcome'

run_provider_build FAKE_PROVIDER_REPORT_STATUS=7
[[ "$build_status" == 7 && "$(cat "$build_stderr")" == *'retirement is unconfirmed'* && \
    -n "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] ||
    fail 'failed selection did not retain its possibly borrowed inputs'
rm -rf -- "$build_tmp"/*

run_provider_build FAKE_PROVIDER_STREAM_STATUS=7
[[ "$build_status" == 7 && "$(cat "$docker_log")" != *'tag sha256:'* ]] ||
    fail 'failed stream was admitted as a provider image'

run_provider_build FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY='{}'
mapfile -t build_commands < "$docker_log"
[[ "$build_status" == 2 && ! -s "$build_stdout" && \
    ${#build_commands[@]} -eq 4 && \
    "$(<"$build_stderr")" == *'product contract inventory does not match'* ]] ||
    fail 'provider build accepted an image with the wrong product contracts'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'failed provider capture was not removed'

run_provider_build FAKE_DOCKER_BUILD_STATUS=7
mapfile -t build_commands < "$docker_log"
[[ "$build_status" == 7 && ! -f "$build_retire_log" && ! -s "$build_stdout" && \
    ${#build_commands[@]} -eq 2 && \
    "$(<"$build_stderr")" == *'no new input tag was published'* ]] ||
    fail 'provider build failure did not preserve its unverified effect state'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'failed provider build capture was not removed'

run_provider_build FAKE_DOCKER_IMAGE_INPUT_ID="sha256:$(printf 'f%.0s' {1..64})"
mapfile -t build_commands < "$docker_log"
[[ "$build_status" == 2 && ! -s "$build_stdout" && \
    ${#build_commands[@]} -eq 3 && \
    "$(<"$build_stderr")" == *'built image did not yield its expected identity'* ]] ||
    fail 'provider build accepted an unverified content-selected tag'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'unverified provider capture was not removed'

write_fixture unrelated.txt $'dirty\n'
run_provider_build
[[ "$build_status" == 2 && ! -s "$build_stdout" && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'uncommitted or untracked changes'* ]] ||
    fail 'provider build admitted a dirty checkout to Docker'
git -C "$fixture" restore -- unrelated.txt

mkdir -p \
    "$fixture/models/e_01_jvae_nmrexp/build/lib" \
    "$fixture/models/e_01_jvae_nmrexp/dist"
run_provider_build
[[ "$build_status" == 2 && ! -s "$build_stdout" && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'host-side Python package output exists'* && \
    "$(<"$build_stderr")" == *'residue: models/e_01_jvae_nmrexp/build'* && \
    "$(<"$build_stderr")" == *'residue: models/e_01_jvae_nmrexp/dist'* ]] ||
    fail 'provider build admitted ignored host-side Python package output'
rm -rf -- \
    "$fixture/models/e_01_jvae_nmrexp/build" \
    "$fixture/models/e_01_jvae_nmrexp/dist"

run_provider_build RUNNER_INPUT_ORIGIN='command line'
[[ "$build_status" == 2 && ! -s "$build_stdout" && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'RUNNER is not an input'* ]] ||
    fail 'provider build admitted a runner selector'

readonly runner_check_log="$work/runner-build.check.log"
readonly runner_stdout="$work/runner-build.stdout"
readonly runner_stderr="$work/runner-build.stderr"

run_runner_build() {
    : > "$docker_log"
    : > "$runner_check_log"
    : > "$runner_stdout"
    : > "$runner_stderr"
    rm -f -- "$build_retire_log"
    set +e
    env \
        PATH="$test_tools:$PATH" \
        TMPDIR="$build_tmp" \
        IMAGE_PLATFORM=linux/amd64 \
        NETWORK_INTERFACE_INPUT_ORIGIN=undefined NETWORK_INTERFACE_INPUT='' \
        RUNNER_INPUT=test_runner \
        RUNNER_INPUT_ORIGIN='command line' \
        TARGET_INPUT=cpu \
        TARGET_INPUT_ORIGIN='command line' \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_BUILD_RETIRE_LOG="$build_retire_log" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$cpu_id" \
        FAKE_DOCKER_IMAGE_REVISION="$revision" \
        FAKE_DOCKER_RUNNER_REF=test_runner \
        FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.test-runner.v1 \
        FAKE_DOCKER_RUNNER_TARGET=cpu \
        FAKE_RUNNER_CHECK_LOG="$runner_check_log" \
        "$@" \
        "$fixture/scripts/provider-deployment.sh" runner-build \
        > "$runner_stdout" 2> "$runner_stderr"
    runner_build_status=$?
    set -e
}

run_runner_build
mapfile -t build_commands < "$docker_log"
[[ "$runner_build_status" == 0 && ! -s "$runner_stderr" && \
    "$(<"$runner_check_log")" == '--target cpu' && \
    ${#build_commands[@]} -eq 6 && \
    "${build_commands[0]}" == *'run --rm --cidfile '* && \
    "${build_commands[1]}" == *"build --pull=false --network none --platform linux/amd64"* && \
    "${build_commands[1]}" == *"--build-arg RUNNER_TARGET=cpu"* && \
    "${build_commands[1]}" == *"--build-arg RUNNER_REF=test_runner"* && \
    "${build_commands[1]}" == *"--build-arg RUNNER_CONTRACT_ID=fixture.test-runner.v1"* && \
    "${build_commands[1]}" == *"--build-arg SOURCE_REVISION=$revision"* && \
    "${build_commands[1]}" == *"--build-arg IMAGE_INPUT_ID=$cpu_id"* && \
    "${build_commands[1]}" == *'--file models/test_runner/runner/Dockerfile.runner -'* && \
    "${build_commands[4]}" == "tag sha256:0000000000000000000000000000000000000000000000000000000000000001 $runner_reference" && \
    "$(<"$runner_stdout")" == \
        "built and verified $runner_reference image=sha256:0000000000000000000000000000000000000000000000000000000000000001 revision=$revision inputs=$cpu_id" ]] ||
    { printf 'runner status: %s\n' "$runner_build_status" >&2; cat "$runner_stderr" "$docker_log" >&2; fail 'runner build did not publish and verify its exact selected target'; }
[[ -f "$build_retire_log" ]] || fail 'runner build did not retire images after releasing its lock'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'runner stream capture was not removed'

run_runner_build FAKE_IMAGE_RETIRE_STATUS=7
[[ "$runner_build_status" == 0 && -f "$build_retire_log" && \
    "$(<"$runner_stdout")" == *'built and verified'* && \
    "$(<"$runner_stderr")" == *'retirement did not complete'* ]] ||
    fail 'retirement failure changed the completed runner build outcome'

run_runner_build FAKE_RUNNER_CHECK_STATUS=7
[[ "$runner_build_status" == 7 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == \
        *'No runner image build or disposable runner service was started'* ]] ||
    fail 'runner build did not preserve its input-check failure'

run_runner_build FAKE_RUNNER_CHECK_STATUS=124
[[ "$runner_build_status" == 124 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == *'status 124'* && \
    "$(<"$runner_stderr")" == *'outer deadline 10m'* ]] ||
    fail 'runner build did not explain its bounded input-check failure'

run_runner_build \
    FAKE_RUNNER_CHECK_MUTATE_PATH="$fixture/unrelated.txt"
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == *'uncommitted or untracked changes'* ]] ||
    fail 'runner build admitted checkout drift after its input check'
git -C "$fixture" restore -- unrelated.txt

run_runner_build FAKE_DOCKER_BUILD_STATUS=124
mapfile -t build_commands < "$docker_log"
[[ "$runner_build_status" == 124 && ! -f "$build_retire_log" && ! -s "$runner_stdout" && \
    ${#build_commands[@]} -eq 2 && \
    "$(<"$runner_stderr")" == *'no new input tag was published'* && \
    "$(<"$runner_stderr")" == *'outer deadline 6h'* ]] ||
    fail 'runner build did not preserve its six-hour deadline failure'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'runner stream capture was not removed'

run_runner_build FAKE_DOCKER_RUNNER_TARGET=cuda
mapfile -t build_commands < "$docker_log"
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    ${#build_commands[@]} -eq 3 && \
    "$(<"$runner_stderr")" == *'requires target cpu'* ]] ||
    fail 'runner build accepted an image with the wrong target label'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'runner stream capture was not removed'

run_runner_build FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.other-contract.v1
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    "$(<"$runner_stderr")" == *'requires contract fixture.test-runner.v1'* ]] ||
    fail 'runner build accepted an image with the wrong contract label'

write_fixture models/test_runner/magnet_runner_contracts/runner_test_runner/identity.py \
    $'RUNNER_REF = "other_runner"\nRUNNER_CONTRACT_ID = "fixture.test-runner.v1"\nRUNNER_IMAGE_ENVIRONMENT = "E01_RUNNER_IMAGE_REF"\nRUNNER_GPU_DEVICE_ENVIRONMENT = "E01_GPU_DEVICE"\n'
commit_fixture 'mismatch runner identity' >/dev/null
run_runner_build
[[ "$runner_build_status" == 2 && ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == *'captured identity selects other_runner'* ]] ||
    fail 'runner build admitted a captured identity for another runner'
write_fixture models/test_runner/magnet_runner_contracts/runner_test_runner/identity.py \
    $'RUNNER_REF = "test_runner"\nRUNNER_CONTRACT_ID = "fixture.test-runner.v1"\nRUNNER_IMAGE_ENVIRONMENT = "E01_RUNNER_IMAGE_REF"\nRUNNER_GPU_DEVICE_ENVIRONMENT = "E01_GPU_DEVICE"\n'
revision=$(commit_fixture 'restore runner identity')

run_runner_build FAKE_RUNNER_CHECK_COMMIT_REPO="$fixture"
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == \
        *'revision changed while the selected runner inputs were checked'* ]] ||
    fail 'runner build admitted a different clean revision after its input check'

readonly config_stdout="$work/deployment-config.stdout"
readonly config_stderr="$work/deployment-config.stderr"
readonly e01_runner_image_env=E01_RUNNER_IMAGE_REF
readonly e01_gpu_env=E01_GPU_DEVICE
readonly e01_binding_env=E01_BINDING_CONFIG_PATH
readonly e01_secret_env=E01_SECRET_ROOT
readonly other_runner_image_env=OTHER_RUNNER_IMAGE_REF
readonly other_gpu_env=OTHER_GPU_DEVICE
readonly other_binding_env=OTHER_BINDING_CONFIG_PATH
readonly other_secret_env=OTHER_SECRET_ROOT
readonly embedded_binding_env=EMBEDDED_FIXTURE_BINDING_CONFIG_PATH
readonly embedded_secret_env=EMBEDDED_FIXTURE_SECRET_ROOT
readonly cpu_variables=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nE01_RUNNER_IMAGE_REF true\nIMAGE_PLATFORM true\n'
readonly cuda_variables=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nE01_GPU_DEVICE true\nE01_RUNNER_IMAGE_REF true\nIMAGE_PLATFORM true\n'
readonly two_implementation_variables=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nE01_RUNNER_IMAGE_REF true\nOTHER_GPU_DEVICE true\nOTHER_RUNNER_IMAGE_REF true\nIMAGE_PLATFORM true\n'
readonly provider_echo_names="PROVIDER_IMAGE_REF $e01_runner_image_env \
PROVIDER_DEPLOYMENT $e01_gpu_env \
PROVIDER_CONFIG_PATH $e01_binding_env PROVIDER_SIGNING_CREDENTIAL_PATH \
$e01_secret_env"
readonly two_implementation_echo_names="$e01_runner_image_env \
$other_runner_image_env $e01_gpu_env $other_gpu_env $e01_binding_env \
$other_binding_env $e01_secret_env $other_secret_env"
readonly mixed_implementation_echo_names="$e01_runner_image_env \
$e01_gpu_env $e01_binding_env $embedded_binding_env $e01_secret_env \
$embedded_secret_env"

run_named_deployment_action() {
    local action=$1 stdout=$2 stderr=$3
    shift 3
    set +e
    env \
        PATH="$test_tools:$PATH" IMAGE_PLATFORM=linux/amd64 \
        DEPLOYMENT_INPUT=test DEPLOYMENT_INPUT_ORIGIN='command line' \
        DOCKER_HOST="unix://$work/fake-docker.sock" \
        MAGNET_DOCKER_ENDPOINT="unix://$work/fake-docker.sock" \
        XDG_RUNTIME_DIR="$work/runtime" \
        RUNNER_INPUT_ORIGIN=undefined TARGET_INPUT_ORIGIN=undefined \
        GPU_DEVICE_INPUT_ORIGIN=undefined \
        PROVIDER_LOCALHOST=0 "$@" \
        "$fixture/scripts/provider-deployment.sh" "$action" \
        > "$stdout" 2> "$stderr"
    deployment_action_status=$?
    set -e
}

run_deployment_config() {
    local preview_revision preview_product preview_id
    preview_revision="$(git -C "$fixture" rev-parse HEAD)"
    preview_product="$(python3 -B -P "$fixture/scripts/toml-to-bash.py" string "$fixture/config/deployments/test/deployment.toml" product_id)" || preview_product=default
    preview_id="$(input_id "$preview_revision" provider "$preview_product" 2>/dev/null)" || preview_id=$provider_id
    : > "$docker_log"
    : > "$config_stdout"
    : > "$config_stderr"
    run_named_deployment_action config "$config_stdout" "$config_stderr" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$preview_id" FAKE_DOCKER_IMAGE_REVISION="$preview_revision" \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$provider_echo_names" \
        "$@"
    config_status=$deployment_action_status
}

# A preview resolves the provider image, freezes selected inputs and removes its private staging.
write_fixture unrelated.txt $'dirty preview\n'
run_deployment_config
mapfile -t config_commands < <(sed -n '/^compose .* config/p' "$docker_log")
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    ${#config_commands[@]} -eq 2 && \
    "${config_commands[0]}" == \
        *"-f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml config --variables"* && \
    "${config_commands[1]}" == \
        *"-p magnet-deploy-provider-test --project-directory $fixture -f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml -f $fixture/compose/provider.yml -f $fixture/models/e_01_jvae_nmrexp/provider/provider.compose.yml -f $fixture/compose/provider-deployment.yml -f "*"/config/delivery.compose.json config"* && \
    "$(<"$config_stdout")" == *"PROVIDER_IMAGE_REF=sha256:0000000000000000000000000000000000000000000000000000000000000001"* && \
    "$(<"$config_stdout")" == *"$e01_runner_image_env=$runner_reference"* && \
    "$(<"$config_stdout")" == *"PROVIDER_DEPLOYMENT=test"* && \
    "$(<"$config_stdout")" == *"PROVIDER_CONFIG_PATH=$fixture/secrets/deployments/test/bundles/generation-"*"/config/provider.toml"* && \
    "$(<"$config_stdout")" == *"$e01_binding_env=$fixture/secrets/deployments/test/bundles/generation-"*"/config/implementations/e01.toml"* && \
    "$(<"$config_stdout")" == *"PROVIDER_SIGNING_CREDENTIAL_PATH=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/provider.signing.private.json"* && \
    "$(<"$config_stdout")" == *"$e01_secret_env=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/implementations/e01"* ]] ||
    fail "deployment config did not atomically project its exact committed inputs: $(<"$config_stderr")"
[[ -z "$(find "$fixture/secrets/deployments/test/bundles" -mindepth 1 -print -quit)" ]] ||
    fail 'successful preview retained its private input staging'
run_deployment_config FAKE_DOCKER_IDENTITY_RUN_STATUS=23
[[ "$config_status" == 2 && ! -s "$config_stdout" && \
    "$(<"$config_stderr")" == *'creation of probe magnet-deploy-provider-test-input-identity may still be pending'* && \
    "$(<"$config_stderr")" == *'Rerun the same provider deployment operation to reconcile it.'* ]] ||
    fail "ambiguous identity-probe failure was not preserved (status=$config_status; stderr=$(<"$config_stderr"))"
run_deployment_config FAKE_IDENTITY_RETIREMENT_STATUS=2
[[ "$config_status" == 2 && ! -s "$config_stdout" && \
    "$(<"$config_stderr")" == *'host process did not retire'* && \
    "$(<"$config_stderr")" == *'No deployment inputs were staged'* ]] ||
    fail 'unconfirmed identity-probe process retirement allowed input staging'
run_deployment_config FAKE_DELIVERY_MUTATE_DEFINITION=1
[[ "$config_status" == 0 && "$(<"$fixture/secrets/deployments/test/api.toml")" == 'definition = "changed"' ]] ||
    fail 'preview did not freeze the captured definition across source mutation'
assert_file_contains "$docker_log" "dst=/grants$fixture/selected-credential.json,readonly" \
    'freeze did not receive the exact selected credential grant'
assert_file_contains "$docker_log" "dst=/grants$fixture/selected-ca.crt,readonly" \
    'freeze did not receive the exact selected CA grant'
assert_file_excludes "$docker_log" '/unselected/' 'helper received an unselected trust input'
printf '%s\n' 'definition = "captured"' > "$fixture/secrets/deployments/test/api.toml"
chmod 0600 "$fixture/secrets/deployments/test/api.toml"

git -C "$fixture" restore -- unrelated.txt

run_deployment_config \
    RUNNER_INPUT_ORIGIN='command line' RUNNER_INPUT=other_runner
[[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
    "$(<"$config_stderr")" == *"RUNNER is not an input to repository operation 'config'"* ]] ||
    fail 'deployment config accepted a product-owned runner selector'

cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets-cuda.toml" \
    "$fixture/config/deployments/test/deployment.toml"
run_deployment_config FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cuda_variables"
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    "$(<"$config_stdout")" == *"$e01_runner_image_env=$cuda_reference"* && \
    "$(<"$config_stdout")" == \
        *"$e01_gpu_env=GPU-11111111-2222-3333-4444-555555555555"* ]] ||
    fail 'deployment config did not project the target-declared GPU input'
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets.toml" \
    "$fixture/config/deployments/test/deployment.toml"

run_deployment_config TARGET_INPUT_ORIGIN='command line'
[[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
    "$(<"$config_stderr")" == *"TARGET is not an input"* ]] ||
    fail 'deployment config accepted command-line target authority'

run_deployment_config GPU_DEVICE_INPUT_ORIGIN='command line'
[[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
    "$(<"$config_stderr")" == *"GPU_DEVICE is not an input"* ]] ||
    fail 'deployment config accepted command-line GPU authority'

run_deployment_config FAKE_DOCKER_COMPOSE_CONFIG_STATUS=7
[[ "$config_status" == 7 && ! -s "$config_stdout" ]] ||
    fail 'failed deployment config published a partial preview'

run_deployment_config FAKE_DOCKER_COMPOSE_VARIABLES_STATUS=7
[[ "$config_status" == 7 && ! -s "$config_stdout" ]] ||
    fail 'runner-input inspection failure lost deployment-preview context'

select_two_implementation_deployment() {
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/provider-deployment-two-implementations.toml" \
        "$fixture/products/default/provider-deployment.toml"
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets-two-implementations.toml" \
        "$fixture/config/deployments/test/deployment.toml"
}

select_mixed_deployment() {
    cp -- "$source_root/repository_checks/fixtures/provider-products/mixed.toml" \
        "$fixture/products/default/provider-deployment.toml"
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets.toml" \
        "$fixture/config/deployments/test/deployment.toml"
}

select_runnerless_deployment() {
    # This fixture switches both the default and explicitly named product to
    # a runnerless declaration; unrelated products remain independent.
    cp -- "$source_root/repository_checks/fixtures/provider-products/runnerless.toml" \
        "$fixture/products/default/provider-deployment.toml"
    mkdir -p "$fixture/products/runnerless_fixture/provider"
    cp -- "$source_root/repository_checks/fixtures/provider-products/runnerless.toml" \
        "$fixture/products/runnerless_fixture/provider-deployment.toml"
    cp -- "$fixture/products/default/provider/product.py" \
        "$fixture/products/default/provider/pyproject.toml" \
        "$fixture/products/runnerless_fixture/provider/"
    write_fixture products/runnerless_fixture/provider/image-inputs.txt \
        $'products/runnerless_fixture/provider/product.py\nproducts/runnerless_fixture/provider/pyproject.toml\n'
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets-runnerless.toml" \
        "$fixture/config/deployments/test/deployment.toml"
}

select_two_implementation_deployment
duplicate_manifest_cases=(
    $'implementation_ref = "e01"\nrunner_ref = "other_runner"\n'
    'repeats implementation ref: e01'
    $'implementation_ref = "other"\nrunner_ref = "test_runner"\n'
    'repeats runner ref: test_runner'
)
for ((case_index = 0; case_index < ${#duplicate_manifest_cases[@]}; case_index += 2)); do
    write_fixture models/other/provider/deployment.toml \
        "${duplicate_manifest_cases[case_index]}"
    run_deployment_config
    [[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
        "$(<"$config_stderr")" == *"${duplicate_manifest_cases[case_index + 1]}"* ]] ||
        fail 'provider product accepted duplicate implementation authority'
done
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/implementation-deployment-other.toml" \
    "$fixture/models/other/provider/deployment.toml"

two_implementation_revision=$(commit_fixture 'select two fixture implementations')
two_provider_id=$(input_id "$two_implementation_revision" provider)
mkdir "$work/provider-two-implementations"
"$fixture/scripts/image-build-inputs.sh" materialize provider \
    "$two_implementation_revision" linux/amd64 \
    "$work/provider-two-implementations" >/dev/null
[[ "$two_provider_id" != "$provider_id" ]] ||
    fail 'selecting another implementation did not alter provider inputs'
list_context_paths "$work/provider-two-implementations" "$work/provider-two-paths"
comm -13 "$work/provider-singleton-paths" "$work/provider-two-paths" \
    > "$work/provider-added-paths"
comm -23 "$work/provider-singleton-paths" "$work/provider-two-paths" \
    > "$work/provider-removed-paths"
printf '%s\n' \
    models/other/provider/binding.py \
    models/other/provider/deployment.toml \
    models/other/pyproject.toml > "$work/expected-paths"
[[ ! -s "$work/provider-removed-paths" ]] && \
    diff -u "$work/expected-paths" "$work/provider-added-paths" ||
    fail 'provider context omitted a selected implementation closure'
two_e01_id=$(input_id "$two_implementation_revision" runner test_runner cpu)
two_e01_reference="$(
    "$fixture/scripts/local-image-reference.sh" \
        runner "$two_e01_id" test_runner cpu
)"
other_id=$(input_id "$two_implementation_revision" runner other_runner edge)
other_reference="$(
    "$fixture/scripts/local-image-reference.sh" \
        runner "$other_id" other_runner edge
)"

run_deployment_config \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$two_implementation_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$two_implementation_echo_names"
mapfile -t config_commands < <(sed -n '/^compose .* config/p' "$docker_log")
two_config_output="$(<"$config_stdout")"
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    ${#config_commands[@]} -eq 3 && \
    "${config_commands[0]}" == *"models/test_runner/runner/targets/cpu/serve.compose.yml config --variables"* && \
    "${config_commands[1]}" == *"models/other_runner/runner/targets/edge/serve.compose.yml config --variables"* && \
    "${config_commands[2]}" == \
        *"-f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml -f $fixture/models/other_runner/runner/serve.compose.yml -f $fixture/models/other_runner/runner/targets/edge/serve.compose.yml -f $fixture/compose/provider.yml -f $fixture/models/e_01_jvae_nmrexp/provider/provider.compose.yml -f $fixture/models/other/provider/provider.compose.yml -f $fixture/compose/provider-deployment.yml -f "*"/config/delivery.compose.json config"* && \
    "$two_config_output" == *"$e01_runner_image_env=$two_e01_reference"* && \
    "$two_config_output" == *"$other_runner_image_env=$other_reference"* && \
    "$two_config_output" == *"$e01_gpu_env="$'\n'* && \
    "$two_config_output" == *"$other_gpu_env=GPU-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"* && \
    "$two_config_output" == *"$other_binding_env=$fixture/secrets/deployments/test/bundles/generation-"*"/config/implementations/other.toml"* && \
    "$two_config_output" == *"$other_secret_env=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/implementations/other"* ]] ||
    fail 'deployment config did not render every implementation in product order'

select_mixed_deployment
mixed_revision=$(commit_fixture 'select mixed runner-backed and embedded fixture implementations')
mixed_provider_id=$(input_id "$mixed_revision" provider)
mkdir "$work/provider-mixed"
"$fixture/scripts/image-build-inputs.sh" materialize provider \
    "$mixed_revision" linux/amd64 "$work/provider-mixed" >/dev/null
list_context_paths "$work/provider-mixed" "$work/provider-mixed-paths"
comm -13 "$work/provider-singleton-paths" "$work/provider-mixed-paths" \
    > "$work/provider-added-paths"
comm -23 "$work/provider-singleton-paths" "$work/provider-mixed-paths" \
    > "$work/provider-removed-paths"
printf '%s\n' \
    models/embedded_fixture/provider/deployment.toml \
    models/embedded_fixture/provider/embedded_fixture.toml.example \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/about/hello.md \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/analysis_failure_policy.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/analysis_failure_policy.toml \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/binding.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/binding_config_v1.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/identity.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/runtime_owner.py \
    models/embedded_fixture/provider/provider.compose.yml \
    models/embedded_fixture/pyproject.toml > "$work/expected-paths"
[[ "$mixed_provider_id" != "$provider_id" && \
    ! -s "$work/provider-removed-paths" ]] && \
    diff -u "$work/expected-paths" "$work/provider-added-paths" ||
    fail 'provider context omitted the runnerless implementation closure'

run_deployment_config \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names"
mapfile -t config_commands < <(sed -n '/^compose .* config/p' "$docker_log")
mixed_config_output="$(<"$config_stdout")"
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    ${#config_commands[@]} -eq 2 && \
    "${config_commands[0]}" == *"models/test_runner/runner/targets/cpu/serve.compose.yml config --variables"* && \
    "${config_commands[1]}" == \
        *"-f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml -f $fixture/compose/provider.yml -f $fixture/models/e_01_jvae_nmrexp/provider/provider.compose.yml -f $fixture/models/embedded_fixture/provider/provider.compose.yml -f $fixture/compose/provider-deployment.yml -f "*"/config/delivery.compose.json config"* && \
    "$mixed_config_output" == *"$e01_runner_image_env=$two_e01_reference"* && \
    "$mixed_config_output" == *"$embedded_binding_env=$fixture/secrets/deployments/test/bundles/generation-"*"/config/implementations/embedded_fixture.toml"* && \
    "$mixed_config_output" == *"$embedded_secret_env=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/implementations/embedded_fixture"* && \
    "$mixed_config_output" != *'EMBEDDED_FIXTURE_RUNNER_IMAGE_REF'* && \
    "$mixed_config_output" != *'EMBEDDED_FIXTURE_GPU_DEVICE'* ]] ||
    fail 'mixed deployment did not render the runnerless provider contribution without runner inputs'

write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations.embedded_fixture]\ntarget = []\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'implementation without a runner requirement: embedded_fixture'* ]] ||
    fail 'deployment targets accepted a runnerless implementation'

write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations.foreign]\ntarget = []\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'foreign implementation: foreign'* ]] ||
    fail 'deployment targets interpreted a foreign implementation body'

write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations]\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'do not match the runner-backed provider implementations'* ]] ||
    fail 'deployment targets accepted a missing runner-backed implementation'

select_runnerless_deployment
commit_fixture 'capture runnerless preview product' >/dev/null
write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "runnerless_fixture"\n\n[implementations.""]\ntarget = "cpu"\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'keys cannot represent empty table keys'* ]] ||
    fail 'runnerless deployment targets accepted an empty implementation key'

cp -- "$source_root/repository_checks/fixtures/image-build-inputs/provider-deployment.toml" \
    "$fixture/products/default/provider-deployment.toml"
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets.toml" \
    "$fixture/config/deployments/test/deployment.toml"
commit_fixture 'restore singleton deployment fixture' >/dev/null

provider_image_id="sha256:$(printf '1%.0s' {1..64})"
runner_image_id="sha256:$(printf '2%.0s' {1..64})"
cp -- "$source_root/repository_checks/fixtures/fake-image-identity-resolver.sh" \
    "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
commit_fixture 'install deployment-up image fixture' >/dev/null
readonly up_stdout="$work/deployment-up.stdout"
readonly up_stderr="$work/deployment-up.stderr"
readonly runner_container_id="$(printf 'a%.0s' {1..64})"
readonly provider_container_id="$(printf 'b%.0s' {1..64})"
readonly retired_runner_container_id="$(printf 'd%.0s' {1..64})"
readonly singleton_runner_images="test_runner=$runner_image_id"
readonly singleton_running_containers=$'runner-e01='"$runner_container_id"$'\nprovider='"$provider_container_id"
readonly singleton_container_images="$runner_container_id=$runner_image_id
$provider_container_id=$provider_image_id"
readonly owned_retired_topology=$'provider\tFalse\t'"$provider_container_id"$'\t'"$fixture"$'\ttest\nrunner\tFalse\t'"$retired_runner_container_id"$'\t'"$fixture"$'\ttest'
readonly malformed_owned_topology=$'runner/[old]\tFalse\t'"$retired_runner_container_id"$'\t'"$fixture"$'\ttest'
run_deployment_up() {
    : > "$docker_log"
    run_named_deployment_action up "$up_stdout" "$up_stderr" \
        XDG_RUNTIME_DIR="$work/runtime" \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_ROUTE_CHECKOUT="$fixture" \
        FAKE_VOLUME_SELECTED_PATH="$work/route-project" \
        FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
        FAKE_RUNNER_IMAGE_IDS="$singleton_runner_images" \
        FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$provider_contract_inventory" \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$provider_echo_names" \
        FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\nrunner-e01\n' \
        FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\nrunner-session-e01\n' \
        FAKE_DOCKER_RUNNING_CONTAINERS="$singleton_running_containers" \
        FAKE_DOCKER_CONTAINER_IMAGES="$singleton_container_images" "$@"
    up_status=$deployment_action_status
}

run_deployment_up FAKE_INITIAL_NAMESPACE_STATUS=1
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'Cannot determine provider identity probe identities'* && \
    "$(<"$up_stderr")" == *'before the identity probe was created'* && \
    "$(<"$up_stderr")" == *'No deployment inputs were staged.'* ]] ||
    fail 'an unqualified map-reader namespace created or admitted a provider identity probe'
assert_file_excludes "$docker_log" 'run --detach' \
    'an unqualified map-reader namespace created an identity probe'

run_deployment_up FAKE_DELIVERY_FREEZE_STATUS=7
[[ "$up_status" == 7 && ! -s "$up_stdout" && \
    "$(<"$up_stderr")" == *'selected provider inputs could not be frozen'* ]] ||
    fail 'failed input freezing did not preserve its refusal before replacement'
assert_file_excludes "$docker_log" ' stop provider' \
    'failed input freezing stopped the incumbent provider'
assert_file_excludes "$docker_log" ' up -d ' \
    'failed input freezing started deployment services'
[[ -z "$(find "$fixture/secrets/deployments/test/bundles" -mindepth 1 -print -quit)" ]] ||
    fail 'a retired failed freezer left unpublished inputs'

for missing_shared_volume in fixture-proxy-socket fixture-outbox-socket; do
    run_deployment_up FAKE_SHARED_VOLUME_MISSING="$missing_shared_volume"
    [[ "$up_status" != 0 && "$(<"$up_stderr")" == *'selected shared volume is unavailable'* ]] ||
        fail 'a missing shared socket volume did not refuse provider replacement'
    assert_file_excludes "$docker_log" ' run --name ' \
        'a missing shared socket volume started a one-off validator'
    assert_file_excludes "$docker_log" ' stop --timeout -1 provider' \
        'a missing shared socket volume stopped the incumbent'
done

for missing_shared_volume in fixture-proxy-socket fixture-outbox-socket; do
    run_deployment_up FAKE_SHARED_VOLUME_DISAPPEARS="$missing_shared_volume"
    [[ "$up_status" != 0 && "$(<"$up_stderr")" == *'selected shared volume is unavailable'* ]] ||
        fail 'a shared socket volume lost after startup validation did not refuse the signed read'
    assert_file_contains "$docker_log" ' validate-startup ' 'the disappearing-volume witness did not reach startup validation'
    assert_file_excludes "$docker_log" ' check-api ' 'a missing shared socket volume reached the signed read'
    assert_file_excludes "$docker_log" 'stop --timeout -1 provider' 'a missing shared socket volume stopped the incumbent'
    assert_file_excludes "$docker_log" 'volume create' 'provider validation created a shared volume'
    find "$fixture/secrets/deployments/test/bundles" -mindepth 1 -maxdepth 1 -type d -name 'generation-*' \
        -exec chmod -R u+w {} \; -exec rm -rf {} \;
done

run_deployment_up \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\n'
[[ "$up_status" != 0 && \
    "$(<"$up_stderr")" == *'runner-session-e01 volume'* ]] ||
    fail 'Cannot prove incomplete-runner-topology rejection: the fixture did not return its owning diagnostic.' \
        "$(<"$up_stderr")"
assert_file_excludes "$docker_log" ' run --name ' \
    'topology rejection started the provider validator'
assert_file_excludes "$docker_log" ' stop provider' \
    'topology rejection stopped the incumbent provider'

run_deployment_up \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'runner-session-e01\n'
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'provider-lifetime volume'* ]] ||
    fail 'provider replacement accepted a topology without its shared supervisor lifetime volume'
assert_file_excludes "$docker_log" ' run --name ' \
    'missing lifetime volume reached provider startup validation'
assert_file_excludes "$docker_log" ' stop --timeout ' \
    'missing lifetime volume stopped the incumbent provider'

for lifetime_record in \
    $'magnet-deploy-provider-test_provider-lifetime\tforeign-project\tprovider-lifetime\ttest' \
    $'magnet-deploy-provider-test_provider-lifetime\tmagnet-deploy-provider-test\tforeign-volume\ttest' \
    $'magnet-deploy-provider-test_provider-lifetime\tmagnet-deploy-provider-test\tprovider-lifetime\tforeign-deployment'; do
    run_deployment_up FAKE_DOCKER_VOLUME_OUTPUT="$lifetime_record"
    [[ "$up_status" == 2 && \
        "$(<"$up_stderr")" == *'provider-lifetime is not owned by this deployment'* ]] ||
        fail 'provider replacement accepted a lifetime volume with foreign ownership facts'
    assert_file_excludes "$docker_log" ' run --name ' \
        'foreign lifetime-volume ownership reached provider startup validation'
    assert_file_excludes "$docker_log" ' stop --timeout ' \
        'foreign lifetime-volume ownership stopped the incumbent provider'
done

run_deployment_up FAKE_DOCKER_PS_OUTPUT="$malformed_owned_topology"
[[ "$up_status" != 0 && "$(<"$up_stderr")" == *'malformed'* ]] ||
    fail 'provider replacement accepted a malformed owned service identity'
assert_file_excludes "$docker_log" ' stop provider' \
    'malformed service ownership stopped the incumbent provider'

run_deployment_up \
    FAKE_DOCKER_VOLUME_OUTPUT=$'magnet-deploy-provider-test_provider-lifetime\tmagnet-deploy-provider-test\tprovider-lifetime\ttest' \
    FAKE_DOCKER_COMPOSE_RUN_STATUS=7 \
    FAKE_DOCKER_COMPOSE_RUN_MUTATE_PATH="$fixture/config/deployments/test/provider.toml"
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 7 ]] || fail \
    "provider startup-validation fixture returned $up_status: $(<"$up_stderr")" \
    "fixture status: $(git -C "$fixture" status --short)"
[[ ! -s "$up_stdout" ]] ||
    fail 'provider startup-validation failure wrote stdout'
[[ ${#input_bundles[@]} -eq 1 ]] ||
    fail 'provider replacement did not retain exactly one input generation'
readonly input_bundle=${input_bundles[0]}
assert_file_equals "$input_bundle/config/provider.toml" 'config = 1' \
    'frozen provider config changed after the live config was edited'
assert_file_equals "$input_bundle/secrets/provider.signing.private.json" \
    '{"fixture": true}' 'frozen signing credential changed'
assert_file_equals "$input_bundle/config/implementations/e01.toml" 'e01 = 1' \
    'frozen implementation binding document changed'
assert_file_equals "$input_bundle/config/server-a-ca.crt" 'fixture CA' \
    'frozen selected CA certificate changed'
[[ -f "$input_bundle/secrets/implementations/e01/openai-chat-completions.d/.keep" ]] ||
    fail 'frozen implementation input omitted a directory entry'
assert_file_contains "$input_bundle/compose.yml" "$input_bundle" \
    'frozen Compose does not mount the retained input generation'
assert_file_excludes "$input_bundle/compose.yml" \
    "$fixture/config/deployments/test" \
    'frozen Compose still mounts live provider configuration'
assert_file_excludes "$input_bundle/compose.yml" \
    "$fixture/selected-credential.json" \
    'frozen Compose still mounts the live selected credential'
assert_file_excludes "$input_bundle/compose.yml" \
    "$fixture/secrets/deployments/test/implementations/e01" \
    'frozen Compose still mounts the live implementation input'
assert_file_excludes "$input_bundle/compose.yml" "$fixture/selected-ca.crt" \
    'frozen Compose still mounts the live selected CA certificate'
assert_file_contains "$up_stderr" 'startup validation' \
    'provider validation failure lost its operation context'
assert_file_contains "$up_stderr" 'input bundle retained' \
    'provider validation failure did not report retained inputs'
[[ -z "$(find "$input_bundle/config/provider.toml" \
    "$input_bundle/config/implementations" "$input_bundle/config/server-a-ca.crt" \
    "$input_bundle/secrets" -type f -perm /u+w -print -quit)" && \
    -z "$(find "$input_bundle" -type d -perm /u+w -print -quit)" ]] ||
    fail 'published runtime inputs or directories remain owner-writable'
[[ "$(stat -Lc '%a' -- "$input_bundle/config/deployment.toml")" == 600 && \
    "$(stat -Lc '%a' -- "$input_bundle/compose.yml")" == 400 && \
    "$(stat -Lc '%a' -- "$input_bundle/validation-route.compose.yml")" == 400 ]] ||
    fail 'published host-only deployment snapshots have unexpected permissions'

readonly stale_stage="$fixture/secrets/deployments/test/bundles/.staging.stale"
readonly external_sentinel="$work/external-input-sentinel"
printf 'unchanged\n' > "$external_sentinel"
chmod 0400 "$external_sentinel"
ln -s "$external_sentinel" "$stale_stage"
run_deployment_up \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" ]] ||
    fail "provider replacement did not reach healthy readiness: $(<"$up_stderr")"
assert_file_contains "$docker_log" 'volume inspect --format {{.Name}} fixture-proxy-socket' \
    'provider replacement did not inspect the shared proxy volume'
assert_file_contains "$docker_log" 'volume inspect --format {{.Name}} fixture-outbox-socket' \
    'provider replacement did not inspect the shared outbox volume'
assert_file_excludes "$docker_log" 'up -d --wait --wait-timeout 120 --no-build --pull never api' \
    'provider replacement started a private API proxy'
assert_file_contains "$docker_log" 'validation-route.compose.yml' \
    'signed validation did not use its isolated frozen route snapshot'
validation_start_line=$(first_file_line "$docker_log" 'volume inspect --format {{.Name}} fixture-proxy-socket')
validation_read_line=$(first_file_line "$docker_log" 'check-api /run/config/magnet-provider/provider.toml')
validation_cleanup_line=$(awk -v start="$validation_read_line" 'NR > start && /validation-route[.]compose[.]yml down --volumes --remove-orphans/ {print NR; exit}' "$docker_log")
provider_stop_line=$(first_file_line "$docker_log" 'stop --timeout -1 provider')
[[ -n "$validation_cleanup_line" ]] && (( validation_start_line < validation_read_line && validation_read_line < validation_cleanup_line && validation_cleanup_line < provider_stop_line )) ||
    fail 'shared-volume inspection and validation cleanup did not surround the signed read before incumbent stop'
[[ ${#input_bundles[@]} -eq 1 && ! -e "$input_bundle" && \
    ! -e "$stale_stage" && "$(stat -Lc '%a' "$external_sentinel")" == 400 && \
    "$(<"$external_sentinel")" == unchanged ]] ||
    fail 'healthy provider replacement retained superseded input generations'
assert_file_contains "$up_stdout" "inputs=${input_bundles[0]}" \
    'provider readiness did not identify its retained input generation'
route_container_id=$(printf 'd%.0s' {1..64})
route_status_row=$'service=api\toneoff=False\tdeployment=test\tid='"$route_container_id"$'\timage=fixture\tinputs=\trevision=\ttarget=\tstate=running\tstatus=healthy\tcheckout='"$fixture"
status_old_bundle="$fixture/secrets/deployments/test/bundles/generation-status"
mkdir "$status_old_bundle"
printf 'retained historical API composition\n' > "$status_old_bundle/compose.yml"
route_receipt=$'magnet-deploy-provider-test\tproxy\tfixture\ttest\t'"$status_old_bundle/compose.yml"$'\t'"$provider_image_id"
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="$route_status_row" FAKE_ROUTE_INSPECTION="$route_receipt"
[[ "$deployment_action_status" == 0 && "$(<"$up_stdout")" == *'service=api'* ]] ||
    fail "provider status did not recognize the route in its retained frozen plan: $(<"$up_stderr")"
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="$route_status_row" \
    FAKE_ROUTE_INSPECTION="${route_receipt/$'\tfixture\t'/$'\tforeign\t'}"
[[ "$deployment_action_status" != 0 ]] ||
    fail 'provider status accepted a route container with a foreign binding receipt'
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="${route_status_row/service=api/service=unapproved-name}" \
    FAKE_ROUTE_INSPECTION="$route_receipt" FAKE_ROUTE_SERVICE_NAME=unapproved-name
[[ "$deployment_action_status" != 0 ]] ||
    fail 'provider status accepted a route outside the SDK stable service names'
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="$route_status_row" FAKE_ROUTE_INSPECTION="$route_receipt" \
    FAKE_ROUTE_BAD_DEPENDENCY=1
[[ "$deployment_action_status" != 0 ]] ||
    fail 'provider status accepted a historical API route without its completed initializer'
rm -rf "$status_old_bundle"
provider_stop_line=$(first_file_line "$docker_log" 'stop --timeout -1 provider')
runner_reconciliation_line=$(first_file_line "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-e01')
(( provider_stop_line < runner_reconciliation_line )) ||
    fail 'obsolete owned services were not retired after the provider stopped'

readonly retired_api_bundle="$fixture/secrets/deployments/test/bundles/generation-retire"
readonly retired_api_volume=magnet-deploy-provider-test-route-old
readonly retired_api_receipt="$work/retired-api-volume"
mkdir "$retired_api_bundle"
printf 'retained old composition\n' > "$retired_api_bundle/compose.yml"
run_deployment_up \
    FAKE_OLD_API_VOLUME="$retired_api_volume" \
    FAKE_OLD_API_REMOVED="$retired_api_receipt" \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
[[ "$up_status" == 0 && -f "$retired_api_receipt" && ! -e "$retired_api_bundle" ]] ||
    fail 'provider replacement did not retire the unused old API volume before pruning its frozen inputs'
assert_file_excludes "$docker_log" 'volume rm fixture-proxy-socket' \
    'old API retirement attempted to remove the shared proxy socket'
assert_file_excludes "$docker_log" 'volume rm fixture-outbox-socket' \
    'old API retirement attempted to remove the shared outbox socket'

rm -f "$retired_api_receipt"
mkdir "$retired_api_bundle"
printf 'retained old composition\n' > "$retired_api_bundle/compose.yml"
run_deployment_up \
    FAKE_OLD_API_VOLUME=magnet-deploy-provider-test-route-fixture \
    FAKE_CURRENT_EXTERNAL_VOLUME=magnet-deploy-provider-test-route-fixture \
    FAKE_OLD_API_REMOVED="$retired_api_receipt" \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
[[ "$up_status" == 0 && ! -e "$retired_api_receipt" && ! -e "$retired_api_bundle" ]] ||
    fail 'provider replacement removed an API volume still used by the selected plan'

for retirement_failure in borrower foreign inspect replaced remove remove-after interrupt; do
    rm -f "$retired_api_receipt"
    mkdir "$retired_api_bundle"
    printf 'retained old composition\n' > "$retired_api_bundle/compose.yml"
    retirement_settings=()
    case "$retirement_failure" in
        borrower) retirement_settings+=(FAKE_OLD_API_BORROWER=1) ;;
        foreign) retirement_settings+=(FAKE_OLD_API_OWNER=foreign-project) ;;
        inspect) retirement_settings+=(FAKE_OLD_API_INSPECT_STATUS=7) ;;
        replaced)
            rm -f "$work/old-api-inspected"
            retirement_settings+=(FAKE_OLD_API_SWAP=1 FAKE_OLD_API_INSPECTED="$work/old-api-inspected")
            ;;
        remove) retirement_settings+=(FAKE_DOCKER_VOLUME_RM_STATUS=7) ;;
        remove-after) retirement_settings+=(FAKE_DOCKER_VOLUME_RM_STATUS=7 FAKE_OLD_API_REMOVE_AFTER=1) ;;
        interrupt) retirement_settings+=(FAKE_DOCKER_VOLUME_RM_STATUS=130 FAKE_OLD_API_REMOVE_AFTER=1) ;;
    esac
    run_deployment_up \
        FAKE_OLD_API_VOLUME="$retired_api_volume" \
        FAKE_OLD_API_REMOVED="$retired_api_receipt" \
        FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
        FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
        "${retirement_settings[@]}"
    [[ "$up_status" != 0 && -d "$retired_api_bundle" && \
        "$(<"$up_stderr")" == *'new provider may already be serving'* ]] ||
        fail "old API retirement did not retain ownership evidence after $retirement_failure"
    if [[ "$retirement_failure" == remove-after || "$retirement_failure" == interrupt ]]; then
        [[ -f "$retired_api_receipt" && "$(<"$up_stderr")" == *'may have been removed'* ]] ||
            fail 'old API retirement lost the uncertain removal effect'
        if [[ "$retirement_failure" == interrupt && "$up_status" != 130 ]]; then
            fail 'old API retirement lost the interrupted exit status'
        fi
    else
        [[ ! -f "$retired_api_receipt" ]] ||
            fail "old API retirement removed a volume after $retirement_failure"
    fi
    assert_file_excludes "$docker_log" 'volume rm fixture-proxy-socket' \
        'old API retirement attempted to remove the shared proxy socket'
    assert_file_excludes "$docker_log" 'volume rm fixture-outbox-socket' \
        'old API retirement attempted to remove the shared outbox socket'
    if [[ "$retirement_failure" == replaced ]]; then
        assert_file_contains "$up_stderr" 'changed during inspection' \
            'old API replacement lost its ownership-change diagnosis'
    fi
    rm -rf "$retired_api_bundle"
done

mkdir "$retired_api_bundle"
run_deployment_up \
    FAKE_OLD_API_VOLUME="$retired_api_volume" \
    FAKE_OLD_API_REMOVED="$retired_api_receipt" \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
[[ "$up_status" != 0 && -d "$retired_api_bundle" && \
    "$(<"$up_stderr")" == *'retained deployment plan is missing'* ]] ||
    fail 'old API retirement discarded a generation with missing ownership evidence'
rmdir "$retired_api_bundle"

for stop_status in 124 130 143; do
    run_deployment_up \
        FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
        FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
        FAKE_DOCKER_STOP_STATUS="$stop_status"
    [[ "$up_status" == "$stop_status" ]] ||
        fail 'unconfirmed provider stop lost its timeout or interruption status'
    assert_file_contains "$docker_log" 'stop --timeout -1 provider' \
        'provider replacement requested a finite force-kill timeout'
    if grep -F "compose -p magnet-deploy-provider-test --project-directory $fixture " "$docker_log" | grep -F ' up -d ' >/dev/null; then
        fail 'unconfirmed provider stop allowed production replacement containers to start'
    fi
    assert_file_contains "$up_stderr" 'may still be draining' \
        'unconfirmed provider stop omitted its retained-drain uncertainty'
done

run_deployment_up FAKE_DOCKER_COMPOSE_UP_STATUS=7
[[ "$up_status" == 7 && "$(<"$up_stderr")" == *'runner reconciliation did not complete'* ]] ||
    fail 'failed runner reconciliation lost its stopped-provider diagnosis'
assert_file_contains "$docker_log" ' check-api ' 'runner reconciliation preceded the signed candidate read'
assert_file_excludes "$docker_log" '--force-recreate provider' 'failed runner reconciliation started the provider'

run_deployment_up FAKE_DOCKER_DOWN_STATUS=7
[[ "$up_status" != 0 ]] || fail 'unconfirmed validation route cleanup allowed provider replacement'
assert_file_excludes "$docker_log" 'stop --timeout -1 provider' 'unconfirmed validation route cleanup stopped the incumbent'
[[ -n "$(find "$fixture/secrets/deployments/test/bundles" -name validation-route.compose.yml -print -quit)" ]] ||
    fail 'unconfirmed route cleanup discarded its retained generation'

run_deployment_up FAKE_VALIDATION_FOREIGN=1
[[ "$up_status" != 0 ]] || fail 'foreign validation-project container was accepted for cleanup'
assert_file_excludes "$docker_log" ' down --volumes --remove-orphans' 'foreign validation-project container reached removal'
assert_file_excludes "$docker_log" 'stop --timeout -1 provider' 'foreign validation-project container stopped the incumbent'

readonly orphan_generation="$fixture/secrets/deployments/test/bundles/generation-orphan"
mkdir "$orphan_generation"
for orphan_case in borrower inspection; do
    if [[ "$orphan_case" == borrower ]]; then
        run_deployment_up FAKE_VALIDATION_ORPHAN=1
    else
        run_deployment_up FAKE_VALIDATION_INSPECTION_STATUS=7
    fi
    [[ "$up_status" != 0 && -d "$orphan_generation" ]] ||
        fail "missing validation snapshot with $orphan_case was not retained"
    assert_file_excludes "$docker_log" 'stop --timeout -1 provider' \
        "missing validation snapshot with $orphan_case stopped the incumbent"
done
rmdir "$orphan_generation"

for stopped_record in $'running\t0\tfalse' $'exited\t137\tfalse' $'exited\t0\ttrue'; do
    run_deployment_up \
        FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
        FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
        FAKE_DOCKER_STOPPED_STATE_OUTPUT="$stopped_record"
    [[ "$up_status" != 0 ]] || fail 'unproved provider drain allowed replacement'
    if grep -F "compose -p magnet-deploy-provider-test --project-directory $fixture " "$docker_log" | grep -F ' up -d ' >/dev/null; then
        fail 'unproved provider drain allowed production runner reconciliation or replacement'
    fi
done

run_deployment_up \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
    FAKE_IMAGE_RETIRE_STATUS=7
[[ "$up_status" == 0 ]] || fail 'image-retirement failure changed successful deployment status'
assert_file_contains "$up_stdout" 'Provider deployment ready:' 'retirement failure lost successful readiness evidence'
assert_file_contains "$up_stderr" 'Provider deployment is ready' 'retirement failure claimed the deployment failed'
assert_file_contains "$up_stderr" 'packages/images/retire' 'retirement failure omitted its separate recovery command'

select_two_implementation_deployment
commit_fixture 'exercise two-implementation replacement' >/dev/null
other_runner_image_id="sha256:$(printf '3%.0s' {1..64})"
other_container_id="$(printf 'c%.0s' {1..64})"
two_runner_images="test_runner=$runner_image_id
other_runner=$other_runner_image_id"
two_running_containers="runner-e01=$runner_container_id
runner-other=$other_container_id
provider=$provider_container_id"
two_container_images="$runner_container_id=$runner_image_id
$other_container_id=$other_runner_image_id
$provider_container_id=$provider_image_id"
two_provider_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},{"implementation_ref":"other","runner_contract_id":"fixture.other-runner.v1","runner_ref":"other_runner"}],"product_id":"default"}'
run_deployment_up \
    FAKE_RUNNER_IMAGE_IDS="$two_runner_images" \
    FAKE_DOCKER_RUNNING_CONTAINERS="$two_running_containers" \
    FAKE_DOCKER_CONTAINER_IMAGES="$two_container_images" \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$two_provider_inventory" \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$two_implementation_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$two_implementation_echo_names" \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\nrunner-e01\nrunner-other\n' \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\nrunner-session-e01\nrunner-session-other\n' \
    FAKE_DOCKER_COMPOSE_CONFIG_MUTATE_PATH="$fixture/config/deployments/test/deployment.toml"
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" && \
    "$(<"$up_stdout")" == *'runners=2'* && ${#input_bundles[@]} -eq 1 && \
    -f "${input_bundles[0]}/config/deployment.toml" && \
    -f "${input_bundles[0]}/config/implementations/other.toml" && \
    -f "${input_bundles[0]}/secrets/implementations/other/batch-credentials.d/.keep" ]] ||
    fail "two-implementation replacement did not retain its complete product inputs: $(<"$up_stderr")"
assert_file_contains "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-e01 runner-other' \
    "provider replacement did not reconcile runners in product order: $(<"$docker_log")"
assert_file_contains "${input_bundles[0]}/compose.yml" \
    "$e01_runner_image_env=$runner_image_id" \
    'frozen composition omitted the exact E01 runner image'
assert_file_contains "${input_bundles[0]}/compose.yml" \
    "$other_runner_image_env=$other_runner_image_id" \
    'frozen composition omitted the exact other runner image'
e01_ps_line=$(first_file_line "$docker_log" \
    'ps -q --no-trunc --status running runner-e01')
e01_inspect_line=$(first_file_line "$docker_log" \
    "inspect --format {{.Image}} $runner_container_id")
other_ps_line=$(first_file_line "$docker_log" \
    'ps -q --no-trunc --status running runner-other')
other_inspect_line=$(first_file_line "$docker_log" \
    "inspect --format {{.Image}} $other_container_id")
provider_up_line=$(first_file_line "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never --force-recreate provider')
(( e01_ps_line < e01_inspect_line && \
    e01_inspect_line < other_ps_line && \
    other_ps_line < other_inspect_line && \
    other_inspect_line < provider_up_line )) ||
    fail 'provider replacement did not verify every runner before provider startup'
retirement_line=$(first_file_line "$docker_log" image-retirement-after-up)
(( provider_up_line < retirement_line )) || fail 'image retirement ran before provider startup completed'
assert_file_excludes "${input_bundles[0]}/config/deployment.toml" \
    'concurrent composition drift' \
    'frozen target selection changed with the live deployment document'

select_mixed_deployment
embedded_record='{"implementation_ref":"embedded_fixture"}'
mixed_provider_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},'"$embedded_record"'],"product_id":"default"}'
mixed_runner_backed_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},{"implementation_ref":"embedded_fixture","runner_contract_id":"fixture.other-runner.v1","runner_ref":"other_runner"}],"product_id":"default"}'
write_fixture models/embedded_fixture/provider/deployment.toml \
    $'implementation_ref = "embedded_fixture"\nrunner_ref = "other_runner"\n'
commit_fixture 'make only the host embedded fixture runner-backed' >/dev/null
run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory"
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'contract inventory does not match'* ]] ||
    fail 'host-only runner requirement was not rejected by product inventory reconciliation'
assert_file_excludes "$docker_log" ' run --name ' \
    'contract-inventory mismatch reached provider startup validation'

cp -- "$source_root/models/embedded_fixture/provider/deployment.toml" \
    "$fixture/models/embedded_fixture/provider/deployment.toml"
commit_fixture 'make the host embedded fixture runnerless again' >/dev/null
run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_runner_backed_inventory"
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'contract inventory does not match'* ]] ||
    fail 'installed-product-only runner requirement was not rejected by host inventory reconciliation'

run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names" \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\nrunner-e01\nrunner-embedded_fixture\n'
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'invented runner-embedded_fixture service'* ]] ||
    fail 'mixed deployment accepted an invented runnerless service'
assert_file_excludes "$docker_log" ' run --name ' \
    'invented runnerless service reached provider startup validation'

run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names" \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\nrunner-session-e01\nrunner-session-embedded_fixture\n'
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'invented runner-session-embedded_fixture volume'* ]] ||
    fail 'mixed deployment accepted an invented runnerless volume'
assert_file_excludes "$docker_log" ' run --name ' \
    'invented runnerless volume reached provider startup validation'

run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" && \
    "$(<"$up_stdout")" == *'runners=1'* && ${#input_bundles[@]} -eq 1 && \
    -f "${input_bundles[0]}/config/implementations/embedded_fixture.toml" && \
    -d "${input_bundles[0]}/secrets/implementations/embedded_fixture" ]] ||
    fail "mixed replacement did not retain runnerless provider inputs: $(<"$up_stderr")"
assert_file_contains "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-e01' \
    'mixed replacement did not reconcile its one declared runner'
assert_file_excludes "$docker_log" \
    'runner-embedded_fixture' \
    'mixed replacement reconciled its runnerless implementation'
assert_file_excludes "${input_bundles[0]}/compose.yml" \
    'EMBEDDED_FIXTURE_RUNNER_IMAGE_REF' \
    'mixed frozen composition invented a runner image input'

select_runnerless_deployment
: > "$work/runnerless-runner-check.log"
FAKE_RUNNER_CHECK_LOG="$work/runnerless-runner-check.log" \
    "$fixture/scripts/check-product-runner-inputs.sh" --product runnerless_fixture
[[ ! -s "$work/runnerless-runner-check.log" ]] ||
    fail 'product runner-input check invoked a runner for a runnerless implementation'
commit_fixture 'exercise provider-only replacement' >/dev/null
# A newly declared product is admitted by its manifest, not a code-maintained
# list of products. Deliberately withhold the wheelhouse after admission so the
# check can prove no source capture or Docker effect began.
run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=runnerless_fixture \
    WHEELHOUSE_INPUT_ORIGIN=undefined WHEELHOUSE_INPUT=''
[[ "$build_status" == 2 && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'WHEELHOUSE must be set on the make command line'* ]] ||
    fail 'declared runnerless product was rejected before ordinary build input admission'
runnerless_provider_inventory='{"implementations":['"$embedded_record"'],"product_id":"runnerless_fixture"}'
run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$runnerless_provider_inventory" \
    FAKE_RUNNER_IMAGE_IDS='' \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nIMAGE_PLATFORM true\n' \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$embedded_binding_env $embedded_secret_env" \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\n' \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\n' \
    FAKE_DOCKER_RUNNING_CONTAINERS="provider=$provider_container_id" \
    FAKE_DOCKER_CONTAINER_IMAGES="$provider_container_id=$provider_image_id" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" && \
    "$(<"$up_stdout")" == *'runners=0'* && ${#input_bundles[@]} -eq 1 && \
    -f "${input_bundles[0]}/config/implementations/embedded_fixture.toml" && \
    -d "${input_bundles[0]}/secrets/implementations/embedded_fixture" ]] ||
    fail "provider-only replacement did not reach healthy startup: $(<"$up_stderr")"
assert_file_excludes "$docker_log" 'models/test_runner/runner' \
    'provider-only replacement inspected runner Compose inputs'
assert_file_excludes "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-' \
    'provider-only replacement attempted runner reconciliation'
assert_file_contains "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never --force-recreate provider' \
    'provider-only replacement did not reach provider startup'
select_two_implementation_deployment
cp -- "$source_root/scripts/resolve-image-identity.sh" \
    "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
commit_fixture 'restore two-implementation deployment and image identity resolver' >/dev/null

readonly runner_runtime_stdout="$work/runner-runtime.stdout"
readonly runner_runtime_stderr="$work/runner-runtime.stderr"

run_runner_runtime() {
    local proof_action=runner-check
    if [[ "${1:-}" == runner-memory-check ]]; then
        proof_action=$1
        shift
    fi
    : > "$docker_log"
    : > "$runner_check_log"
    : > "$runner_runtime_stdout"
    : > "$runner_runtime_stderr"
    set +e
    env \
        PATH="$test_tools:$PATH" \
        XDG_RUNTIME_DIR="$work/runtime" \
        IMAGE_PLATFORM=linux/amd64 \
        RUNNER_INPUT=test_runner \
        RUNNER_INPUT_ORIGIN='command line' \
        TARGET_INPUT=cpu \
        TARGET_INPUT_ORIGIN='command line' \
        GPU_DEVICE_INPUT_ORIGIN=undefined \
        DEPLOYMENT_INPUT_ORIGIN=undefined \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_BUILD_RETIRE_LOG="$build_retire_log" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$cpu_id" \
        FAKE_DOCKER_IMAGE_REVISION="$revision" \
        FAKE_DOCKER_RUNNER_REF=test_runner \
        FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.test-runner.v1 \
        FAKE_DOCKER_RUNNER_TARGET=cpu \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_OUTPUT=$'services:\n  runner: {}\n' \
        FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider-check\nrunner\n' \
        FAKE_RUNNER_CHECK_LOG="$runner_check_log" \
        "$@" \
        "$fixture/scripts/provider-deployment.sh" "$proof_action" \
        > "$runner_runtime_stdout" 2> "$runner_runtime_stderr"
    runner_runtime_status=$?
    set -e
}

for outcome in success lost-volume lost-probe probe-failed; do
    rm -f "$work/runner-proof-state.json"
    lost=0
    [[ "$outcome" != lost-volume ]] || lost=1
    lost_probe=0
    [[ "$outcome" != lost-probe ]] || lost_probe=1
    failed_probe=0
    [[ "$outcome" != probe-failed ]] || failed_probe=1
    run_runner_runtime \
        FAKE_RUNNER_PROOF_MODE=1 \
        FAKE_RUNNER_PROOF_ENGINE="$source_root/repository_checks/fixtures/runner-proof-engine.py" \
        FAKE_RUNNER_PROOF_STATE="$work/runner-proof-state.json" \
        FAKE_RUNNER_PROOF_LOST_VOLUME="$lost" \
        FAKE_RUNNER_PROOF_LOST_PROBE="$lost_probe" \
        FAKE_RUNNER_PROOF_FAILED_PROBE="$failed_probe"
    if [[ "$outcome" == success ]]; then
        [[ "$runner_runtime_status" == 0 ]] || { cat "$runner_runtime_stderr" >&2; fail 'runner proof replacement did not complete'; }
        assert_file_contains "$runner_runtime_stdout" 'Runner composition proved:' 'runner proof replacement lost its result'
        assert_file_contains "$docker_log" 'volume rm ' 'runner proof did not remove its exact volume'
        assert_file_excludes "$docker_log" 'down --volumes' 'runner proof used broad Compose cleanup'
    elif [[ "$outcome" == probe-failed ]]; then
        [[ "$runner_runtime_status" == 17 ]] || fail 'runner proof lost the probe exit status'
        assert_file_contains "$runner_runtime_stderr" 'probe exited with status 17' 'runner proof hid the probe failure'
        assert_file_excludes "$docker_log" 'rm --force ' 'failed probe evidence was removed'
        assert_file_excludes "$docker_log" 'volume rm ' 'failed probe volume was removed'
        python3 - "$work/runner-proof-state.json" <<'PY'
import json, sys
state = json.load(open(sys.argv[1]))
assert state.get('volume') and set(state['containers']) == {'a' * 64, 'b' * 64}
PY
    else
        [[ "$runner_runtime_status" != 0 ]] || fail 'runner proof accepted a lost volume creation reply'
        assert_file_contains "$runner_runtime_stderr" 'creation outcome is uncertain' 'lost creation reply was not reported'
        assert_file_excludes "$docker_log" 'volume rm ' 'lost creation reply led to volume removal'
        assert_file_excludes "$docker_log" 'rm --force ' 'lost creation reply led to container removal'
        python3 - "$work/runner-proof-state.json" "$outcome" <<'PY'
import json, sys
state = json.load(open(sys.argv[1]))
assert state.get('volume'), 'uncertain volume was not retained'
if sys.argv[2] == 'lost-probe':
    assert set(state['containers']) == {'a' * 64, 'b' * 64}, 'uncertain probe or runner was not retained'
    assert state['containers']['a' * 64]['labels']['com.docker.compose.service'] == 'runner'
    assert state['containers']['b' * 64]['labels']['com.docker.compose.service'] == 'provider-check'
PY
    fi
done

rm -f "$work/runner-proof-state.json" "$work/runner-proof-held"
: > "$docker_log"
env PATH="$test_tools:$PATH" XDG_RUNTIME_DIR="$work/runtime" IMAGE_PLATFORM=linux/amd64 \
    RUNNER_INPUT=test_runner RUNNER_INPUT_ORIGIN='command line' \
    TARGET_INPUT=cpu TARGET_INPUT_ORIGIN='command line' GPU_DEVICE_INPUT_ORIGIN=undefined \
    DEPLOYMENT_INPUT_ORIGIN=undefined FAKE_DOCKER_LOG="$docker_log" \
    FAKE_DOCKER_IMAGE_INPUT_ID="$cpu_id" FAKE_DOCKER_IMAGE_REVISION="$revision" \
    FAKE_DOCKER_RUNNER_REF=test_runner FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.test-runner.v1 \
    FAKE_DOCKER_RUNNER_TARGET=cpu FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_OUTPUT=$'services:\n  runner: {}\n' \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider-check\nrunner\n' \
    FAKE_RUNNER_CHECK_LOG="$runner_check_log" FAKE_RUNNER_PROOF_MODE=1 \
    FAKE_RUNNER_PROOF_ENGINE="$source_root/repository_checks/fixtures/runner-proof-engine.py" \
    FAKE_RUNNER_PROOF_STATE="$work/runner-proof-state.json" \
    FAKE_RUNNER_PROOF_HOLD_VOLUME="$work/runner-proof-held" \
    "$fixture/scripts/provider-deployment.sh" runner-check > "$runner_runtime_stdout" 2> "$runner_runtime_stderr" &
proof_pid=$!
for ((attempt=0; attempt<200; attempt++)); do
    [[ ! -e "$work/runner-proof-held" ]] || break
    sleep 0.05
done
if [[ ! -e "$work/runner-proof-held" ]]; then
    kill "$proof_pid" 2>/dev/null || :
    wait "$proof_pid" 2>/dev/null || :
    fail 'runner proof cancellation fixture did not reach volume creation'
fi
kill -TERM "$proof_pid"
status=0
wait "$proof_pid" || status=$?
[[ "$status" == 143 ]] || fail 'runner proof did not preserve the termination status'
grep -Fq 'its Docker effect remains uncertain' "$runner_runtime_stderr" || {
    cat "$runner_runtime_stderr" >&2
    fail 'runner proof cancellation hid client uncertainty'
}
if kill -0 "$(<"$work/runner-proof-held")" 2>/dev/null; then
    fail 'runner proof cancellation returned while its client still ran'
fi
assert_file_contains "$docker_log" 'volume create' 'runner proof cancellation did not reach volume creation'
assert_file_excludes "$docker_log" 'volume rm ' 'runner proof cancellation removed an uncertain volume'
python3 - "$work/runner-proof-state.json" <<'PY'
import json, sys
assert json.load(open(sys.argv[1])).get('volume'), 'cancelled volume was not retained'
PY

# Bootstrap proof exercises host orchestration with an authored engine and
# fixtures. Actual CONNECT, TLS and child behavior are qualified elsewhere.
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/provider-deployment.toml" \
    "$fixture/products/default/provider-deployment.toml"
cp -- "$source_root/repository_checks/fixtures/fake-image-identity-resolver.sh" \
    "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
write_fixture products/default/deployment.toml.example \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations.e01]\ntarget = "cpu"\n'
write_fixture compose/provider-check.yml $'services:\n  fixture: {}\n'
write_fixture products/default/provider/proof/provider-check.compose.yml $'services: {}\n'
commit_fixture 'add provider proof host fixtures' >/dev/null

run_provider_bootstrap() {
    : > "$docker_log"
    rm -f "$work/proof-count" "$work/proof-project" "$work/route-project" "$work/proof-route-started" "$work/proof-fixture-started"
    run_named_deployment_action provider-check "$work/proof.stdout" "$work/proof.stderr" \
        DEPLOYMENT_INPUT_ORIGIN=undefined DEPLOYMENT_INPUT='' \
        RUNNER_INPUT_ORIGIN=undefined TARGET_INPUT_ORIGIN=undefined \
        FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
        FAKE_ROUTE_CHECKOUT="$fixture" \
        FAKE_RUNNER_IMAGE_IDS="$singleton_runner_images" \
        FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$provider_contract_inventory" \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$provider_echo_names" \
        FAKE_DOCKER_RUNNING_CONTAINERS="$singleton_running_containers" \
        FAKE_DOCKER_CONTAINER_IMAGES="$singleton_container_images" \
        FAKE_PROOF_MODE=1 FAKE_PROOF_COUNT_PATH="$work/proof-count" \
        FAKE_PROOF_PROJECT_PATH="$work/proof-project" FAKE_VOLUME_SELECTED_PATH="$work/route-project" \
        FAKE_PROOF_ROUTE_STARTED_PATH="$work/proof-route-started" \
        FAKE_PROOF_FIXTURE_STARTED_PATH="$work/proof-fixture-started" \
        FAKE_RUNNER_CHECK_LOG="$runner_check_log" "$@"
    proof_status=$deployment_action_status
}

run_provider_bootstrap FAKE_ACL_SET_STATUS=23
[[ "$proof_status" != 0 ]] || fail 'provider proof accepted an ACL setup failure'
assert_file_contains "$work/proof.stderr" 'default ACLs could not be removed' \
    'provider proof lost the ACL setup failure'
assert_file_excludes "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture' \
    'provider proof started the fixture after ACL setup failed'

for fault in network helper identity volume volume-inspect changed-volume foreign-container duplicate-container; do
    case "$fault" in
        network) run_provider_bootstrap FAKE_PROOF_NETWORK_INTERNAL=false ;;
        helper) run_provider_bootstrap FAKE_PROOF_HELPER_STATUS=7 ;;
        identity) run_provider_bootstrap FAKE_PROOF_FIXTURE_CHANGE=1 ;;
        volume) run_provider_bootstrap FAKE_FOREIGN_VOLUME_MODE=proof ;;
        volume-inspect) run_provider_bootstrap FAKE_FOREIGN_VOLUME_MODE=proof-inspect-fail ;;
        changed-volume) run_provider_bootstrap FAKE_FOREIGN_VOLUME_MODE=proof-after-start FAKE_PROOF_FIXTURE_CHANGE_AFTER_ROUTE=1 ;;
        foreign-container) run_provider_bootstrap FAKE_PROOF_FOREIGN_CONTAINER=1 FAKE_PROOF_FIXTURE_CHANGE=1 ;;
        duplicate-container) run_provider_bootstrap FAKE_PROOF_DUPLICATE_CONTAINER=1 FAKE_PROOF_FIXTURE_CHANGE=1 ;;
    esac
    [[ "$proof_status" != 0 ]] || fail "provider proof accepted $fault bootstrap failure"
    [[ "$(<"$docker_log")" == *'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture'* ]] ||
        fail "provider proof did not reach fixture bootstrap for $fault: $(<"$work/proof.stderr")"
    assert_file_contains "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture' \
        "provider proof did not start the fixture before $fault refusal"
    assert_file_excludes "$docker_log" 'up -d --no-recreate --no-build --pull never' \
        "provider proof started remaining services after $fault failure"
    if [[ "$fault" != network ]]; then
        assert_file_contains "$docker_log" 'network inspect' \
            "provider proof did not inspect its internal network before $fault refusal"
    fi
    case "$fault" in
        network) assert_file_contains "$work/proof.stderr" 'internal project receipt' 'proof network test did not reach receipt validation' ;;
        helper) assert_file_contains "$work/proof.stderr" 'fixture route could not be rendered' 'proof helper test did not reach route rendering' ;;
        identity) assert_file_contains "$work/proof.stderr" 'fixture identity or observed address changed' 'proof identity test did not reach the second observation' ;;
        volume) assert_file_contains "$work/proof.stderr" 'ownership does not match this deployment' 'proof volume test did not reach ownership validation' ;;
        volume-inspect) assert_file_contains "$work/proof.stderr" 'Docker could not confirm its ownership' 'proof volume test did not reach failed inspection' ;;
        changed-volume)
            assert_file_contains "$docker_log" 'up -d --wait --wait-timeout 120 --no-recreate --no-build --pull never api' \
                'changed proof volume was tested before route startup'
            assert_file_contains "$work/proof.stderr" 'ownership does not match this deployment' 'changed proof volume did not reach cleanup ownership validation'
            ;;
    esac
    if [[ "$fault" == volume || "$fault" == volume-inspect || "$fault" == changed-volume ]]; then
        assert_file_excludes "$docker_log" 'compose-route.yml down --timeout 0 --volumes --remove-orphans' \
            'proof cleanup used the route-bearing snapshot after refusing a foreign volume'
    fi
    if [[ "$fault" == foreign-container || "$fault" == duplicate-container ]]; then
        fixture_start_line=$(first_file_line "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture')
        if awk -v start="$fixture_start_line" 'NR > start && / (kill|down) / {found=1} END {exit !found}' "$docker_log"; then
            fail 'foreign proof container reached kill or down during cleanup'
        fi
        assert_file_contains "$work/proof.stderr" 'unconfirmed container ownership; preserving it and fixture' \
            "$fault did not retain its fixture"
    fi
    if [[ "$fault" == network || "$fault" == helper || "$fault" == identity ]]; then
        fixture_start_line=$(first_file_line "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture')
        if ! awk -v start="$fixture_start_line" 'NR > start && / down --timeout 0 --volumes --remove-orphans/ {found=1} END {exit !found}' "$docker_log"; then
            fail "owned proof fixture did not reach confirmed cleanup after $fault refusal"
        fi
    fi
done

run_provider_bootstrap FAKE_DOCKER_DOWN_STATUS=7
[[ "$proof_status" != 0 ]] || fail 'provider proof accepted uncertain project cleanup'
assert_file_contains "$work/proof.stderr" 'preserving private fixture' \
    'uncertain proof cleanup did not retain its fixture'

select_two_implementation_deployment
cp -- "$source_root/scripts/resolve-image-identity.sh" "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
revision=$(commit_fixture 'restore product after provider proof host fixtures')

# Dirty and remove selected worktree files after capturing the revision. The
# materialized context must still come exclusively from that Git snapshot.
write_fixture models/test_runner/runner/common.py $'DIRTY=1\n'
chmod 0755 "$fixture/models/test_runner/runner/common.py"
rm "$fixture/models/test_runner/runner/targets/cpu/requirements.lock"
mkdir "$work/context"
captured_cpu_id="$(
    "$fixture/scripts/image-build-inputs.sh" materialize runner "$revision" \
        linux/amd64 test_runner cpu "$work/context"
)"
[[ "$captured_cpu_id" == "$cpu_id" ]] ||
    fail 'runner ID and materialized context disagree'
printf '%s\n' \
    models/test_runner/magnet_runner_contracts/runner_test_runner/identity.py \
    models/test_runner/runner/Dockerfile.runner \
    models/test_runner/runner/build-requirements.lock \
    models/test_runner/runner/common.py \
    models/test_runner/runner/targets/cpu/requirements.lock \
    provider-core-native-install.lock \
    provider-core-release.json \
    scripts/provider-wheel-report.py \
    scripts/runner-wheel-report.py \
    scripts/stage-wheels.py \
    shared/protocol.py \
    wheelhouse-tool-release.json > "$work/expected-paths"
find "$work/context" -mindepth 1 ! -type d -printf '%P\n' | LC_ALL=C sort \
    > "$work/actual-paths"
diff -u "$work/expected-paths" "$work/actual-paths" ||
    fail 'runner context did not contain exactly the selected target inputs'
git -C "$fixture" cat-file blob \
    "$revision:models/test_runner/runner/common.py" > "$work/expected-common"
git -C "$fixture" cat-file blob \
    "$revision:models/test_runner/runner/targets/cpu/requirements.lock" \
    > "$work/expected-lock"
[[ "$(stat -c '%a' "$work/context/models/test_runner/runner/common.py")" == 644 ]] && \
    cmp --silent "$work/expected-common" \
        "$work/context/models/test_runner/runner/common.py" && \
    cmp --silent "$work/expected-lock" \
        "$work/context/models/test_runner/runner/targets/cpu/requirements.lock" ||
    fail 'runner context did not preserve the captured Git bytes and mode'
git -C "$fixture" restore -- \
    models/test_runner/runner/build-requirements.lock \
    models/test_runner/runner/common.py \
    models/test_runner/runner/targets/cpu/requirements.lock

write_fixture unrelated.txt $'two\n'
revision=$(commit_fixture unrelated)
provider_after_unrelated=$(input_id "$revision" provider)
cpu_after_unrelated=$(input_id "$revision" runner test_runner cpu)
[[ "$provider_after_unrelated" == "$two_provider_id" && \
    "$cpu_after_unrelated" == "$cpu_id" ]] || fail \
    'unrelated revision change altered a component input ID'

write_fixture models/e_01_jvae_nmrexp/provider/binding.py $'BINDING=2\n'
revision=$(commit_fixture selected-binding)
[[ "$(input_id "$revision" provider)" != "$two_provider_id" ]] ||
    fail 'a selected binding change did not alter provider inputs'
write_fixture models/e_01_jvae_nmrexp/provider/binding.py $'BINDING=1\n'
revision=$(commit_fixture restore-binding)
[[ "$(input_id "$revision" provider)" == "$two_provider_id" ]] ||
    fail 'restoring a selected binding did not restore provider inputs'

rm "$fixture/models/other/provider/image-inputs.txt"
revision=$(commit_fixture 'remove selected binding manifest')
if input_id "$revision" provider >/dev/null 2>&1; then
    fail 'provider inputs accepted a selected implementation without a manifest'
fi
write_fixture models/other/provider/image-inputs.txt \
    $'models/other/provider/binding.py\nmodels/other/pyproject.toml\n'
revision=$(commit_fixture 'restore selected binding manifest')

write_fixture shared/protocol.py $'PROTOCOL=2\n'
revision=$(commit_fixture shared)
changed_cpu_id=$(input_id "$revision" runner test_runner cpu)
changed_cuda_id=$(input_id "$revision" runner test_runner cuda)
[[ "$(input_id "$revision" provider)" != "$provider_id" && \
    "$changed_cpu_id" != "$cpu_id" && "$changed_cuda_id" != "$cuda_id" ]] ||
    fail 'shared input change did not alter every owning component ID'

write_fixture models/test_runner/runner/targets/cpu/requirements.lock $'cpu==2 \\\n    --hash=sha256:'"${core_digest%% *}"$'\n'
revision=$(commit_fixture cpu-lock)
cpu_after_lock_id=$(input_id "$revision" runner test_runner cpu)
[[ "$cpu_after_lock_id" != "$changed_cpu_id" && \
    "$(input_id "$revision" runner test_runner cuda)" == "$changed_cuda_id" ]] ||
    fail 'one target lock altered the wrong runner input identity'

chmod 0755 "$fixture/models/test_runner/runner/targets/cpu/requirements.lock"
revision=$(commit_fixture executable-target-lock)
if input_id "$revision" runner test_runner cpu >/dev/null 2>&1; then
    fail 'executable runner target lock was accepted'
fi
chmod 0644 "$fixture/models/test_runner/runner/targets/cpu/requirements.lock"
revision=$(commit_fixture regular-target-lock)
[[ "$(input_id "$revision" runner test_runner cpu)" == "$cpu_after_lock_id" ]] ||
    fail 'restoring the runner target lock mode did not restore its identity'

chmod 0755 "$fixture/models/test_runner/runner/common.py"
revision=$(commit_fixture executable-mode)
[[ "$(input_id "$revision" runner test_runner cpu)" != "$cpu_after_lock_id" ]] ||
    fail 'Git executable intent did not affect runner input identity'
mkdir "$work/executable-context"
"$fixture/scripts/image-build-inputs.sh" materialize runner "$revision" \
    linux/amd64 test_runner cpu "$work/executable-context" >/dev/null
[[ "$(stat -c '%a' "$work/executable-context/models/test_runner/runner/common.py")" == 755 ]] ||
    fail 'runner context did not preserve executable Git intent'
[[ "$(
    "$fixture/scripts/image-build-inputs.sh" id runner "$revision" \
        linux/arm64 test_runner cpu
)" != "$(input_id "$revision" runner test_runner cpu)" ]] ||
    fail 'platform did not affect runner input identity'

write_fixture models/test_runner/runner/image-inputs.txt \
    $'models/test_runner/runner/Dockerfile.runner\nmodels/test_runner/runner/build-requirements.lock\nmodels/test_runner/runner/common.py\nmodels/test_runner/runner/targets/\nshared/protocol.py\n'
revision=$(commit_fixture target-tree)
if input_id "$revision" runner test_runner cpu >/dev/null 2>&1; then
    fail 'runner common manifest admitted the target tree'
fi

write_fixture containers/provider/image-inputs.txt \
    $'containers/provider/Dockerfile\nprovider/\nprovider/process.py\nshared/protocol.py\n'
revision=$(commit_fixture overlapping-inputs)
if input_id "$revision" provider >/dev/null 2>&1; then
    fail 'provider manifest admitted a path already selected by a tree'
fi

rm "$fixture/containers/provider/image-inputs.txt"
ln -s provider/ "$fixture/containers/provider/image-inputs.txt"
revision=$(commit_fixture symlink-manifest)
if input_id "$revision" provider >/dev/null 2>&1; then
    fail 'symlinked image input manifest was accepted'
fi

printf '%s\n' \
    'image build input identities, contexts, and deployment preview are coherent'
product_id = "foreign"\nimplementation_manifests = ["models/other/provider/deployment.toml"]\n'
if FAKE_RUNNER_CHECK_LOG="$product_checks" \
    "$fixture/scripts/check-product-runner-inputs.sh" --product extra_fixture \
    > /dev/null 2> "$work/product-selection.stderr"; then
    fail 'product with a mismatched declaration ID was admitted'
fi
[[ ! -s "$product_checks" && \
    "$(<"$work/product-selection.stderr")" == *'different product_id'* ]] ||
    fail 'mismatched product admission was not rejected before runner checks'
rm -rf -- "$fixture/products/extra_fixture"
write_fixture models/other_runner/runner/check-inputs.sh 
git -C "$fixture" config user.name 'Image Input Check'
git -C "$fixture" config user.email 'image-input-check@example.invalid'
git -C "$fixture" config core.filemode true

commit_fixture() {
    git -C "$fixture" add --all
    git -C "$fixture" commit --quiet -m "$1"
    git -C "$fixture" rev-parse --verify HEAD
}

input_id() {
    local revision=$1 role=$2
    shift 2
    "$fixture/scripts/image-build-inputs.sh" id "$role" "$revision" \
        linux/amd64 "$@"
}

revision=$(commit_fixture initial)
provider_id=$(input_id "$revision" provider)
cpu_id=$(input_id "$revision" runner test_runner cpu)
cuda_id=$(input_id "$revision" runner test_runner cuda)
mkdir "$work/provider-initial"
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 "$work/provider-initial" >/dev/null
assert_context_paths "$work/provider-initial" \
    'provider context did not contain exactly its selected product closure' \
    containers/provider/Dockerfile \
    models/e_01_jvae_nmrexp/provider/binding.py \
    models/e_01_jvae_nmrexp/provider/deployment.toml \
    models/e_01_jvae_nmrexp/pyproject.toml \
    products/default/provider-deployment.toml \
    products/default/provider/product.py \
    products/default/provider/pyproject.toml \
    provider-core-install.lock \
    provider-core-release.json \
    provider/process.py \
    pyproject.toml \
    requirements.lock \
    scripts/provider-wheel-report.py \
    scripts/stage-wheels.py \
    shared/protocol.py \
    wheelhouse-tool-release.json
cp "$work/actual-paths" "$work/provider-singleton-paths"
mkdir "$work/provider-stream"
"$fixture/scripts/image-build-inputs.sh" materialize-stream provider "$revision" \
    linux/amd64 default "$work/provider-stream" "$work/provider-sources.json" >/dev/null
printf 'changed after Git capture\n' > "$work/provider-stream/provider/process.py"
python3 -I - "$work/provider-sources.json" "$work/provider-stream/provider/process.py" <<'PY'
import hashlib, json, pathlib, sys
entries = json.loads(pathlib.Path(sys.argv[1]).read_text())
entry = next(item for item in entries if item['destination'] == 'source/provider/process.py')
assert entry['sha256'] == hashlib.sha256(b'PROVIDER=1\n').hexdigest()
assert entry['sha256'] != hashlib.sha256(pathlib.Path(sys.argv[2]).read_bytes()).hexdigest()
assert entry['executable'] is False
PY

# The second real product must change only its selected closure, not the
# default identity. Capture actual lightweight G01 declarations/packages;
# inference and artifact canaries must remain outside the builder context.
mkdir -p "$fixture/products/g01_local" "$fixture/models/g_01_nmr_forward/provider" \
    "$fixture/models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward"
cp -a -- "$source_root/products/g01_local/." "$fixture/products/g01_local/"
cp -a -- "$source_root/models/g_01_nmr_forward/magnet_runner_contracts" \
    "$fixture/models/g_01_nmr_forward/"
cp -a -- "$source_root/models/g_01_nmr_forward/provider/magnet_provider_bindings" \
    "$fixture/models/g_01_nmr_forward/provider/"
for file in deployment.toml image-inputs.txt; do
    cp -- "$source_root/models/g_01_nmr_forward/provider/$file" \
        "$fixture/models/g_01_nmr_forward/provider/$file"
done
cp -- "$source_root/models/g_01_nmr_forward/pyproject.toml" \
    "$fixture/models/g_01_nmr_forward/pyproject.toml"
cp -- "$source_root/models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/client_input.py" \
    "$fixture/models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/"
solvent_resource=magnet/datasets/nmrexp/jslots=8__maxbad=1000__trace=0__v1/20260205-195935/solvent_vocab.json
mkdir -p "$fixture/models/g_01_nmr_forward/${solvent_resource%/*}"
cp -- "$source_root/models/g_01_nmr_forward/$solvent_resource" \
    "$fixture/models/g_01_nmr_forward/$solvent_resource"
write_fixture models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/inference_canary.py $'NOT_PROVIDER_INPUT=1\n'
write_fixture models/g_01_nmr_forward/runner/release/checkpoint_canary.pt $'NOT_PROVIDER_INPUT\n'
revision=$(commit_fixture 'add independent G01 local product')
[[ "$(input_id "$revision" provider)" == "$provider_id" && \
    "$(input_id "$revision" provider default)" == "$provider_id" ]] ||
    fail 'adding or explicitly selecting G01 changed the default provider input identity'
g01_provider_id=$(input_id "$revision" provider g01_local)
[[ "$g01_provider_id" != "$provider_id" ]] || fail 'G01 selection reused the default provider identity'
mkdir "$work/provider-explicit-default" "$work/provider-g01"
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 default "$work/provider-explicit-default" >/dev/null
diff -qr "$work/provider-initial" "$work/provider-explicit-default" ||
    fail 'explicit default selection changed the captured files or bytes'
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 g01_local "$work/provider-g01" >/dev/null
assert_context_paths "$work/provider-g01" 'G01 provider context differs from its lightweight installed closure' \
    containers/provider/Dockerfile \
    models/g_01_nmr_forward/magnet/datasets/nmrexp/jslots=8__maxbad=1000__trace=0__v1/20260205-195935/solvent_vocab.json \
    models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/client_input.py \
    models/g_01_nmr_forward/magnet_runner_contracts/runner_g_01_nmr_forward/identity.py \
    models/g_01_nmr_forward/magnet_runner_contracts/runner_g_01_nmr_forward/session.py \
    models/g_01_nmr_forward/provider/deployment.toml \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/about/hello.md \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/analysis_failure_policy.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/analysis_failure_policy.toml \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/binding.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/binding_config_v2.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/identity.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/processor.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/prompts/interpreter.md \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/provider_input.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/runner.py \
    models/g_01_nmr_forward/pyproject.toml \
    products/g01_local/provider-deployment.toml \
    products/g01_local/provider/magnet_provider_products/g01_local/__init__.py \
    products/g01_local/provider/magnet_provider_products/g01_local/command.py \
    products/g01_local/provider/pyproject.toml \
    provider-core-install.lock \
    provider-core-release.json \
    provider/process.py \
    pyproject.toml \
    requirements.lock \
    scripts/provider-wheel-report.py \
    scripts/stage-wheels.py \
    shared/protocol.py \
    wheelhouse-tool-release.json
# Combined selection reuses the existing fixture E01 authority and adds only
# the real lightweight E02/G01 packages. It must not broaden sibling captures.
mkdir -p "$fixture/products/proart" "$fixture/models/e_02_ch_nmrexp/provider" \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp"
cp -a -- "$source_root/products/proart/." "$fixture/products/proart/"
cp -a -- "$source_root/models/e_02_ch_nmrexp/magnet_runner_contracts" \
    "$fixture/models/e_02_ch_nmrexp/"
cp -a -- "$source_root/models/e_02_ch_nmrexp/provider/magnet_provider_bindings" \
    "$fixture/models/e_02_ch_nmrexp/provider/"
cp -a -- "$source_root/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input" \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/"
for file in deployment.toml image-inputs.txt; do
    cp -- "$source_root/models/e_02_ch_nmrexp/provider/$file" \
        "$fixture/models/e_02_ch_nmrexp/provider/$file"
done
cp -- "$source_root/models/e_02_ch_nmrexp/pyproject.toml" \
    "$fixture/models/e_02_ch_nmrexp/pyproject.toml"
write_fixture models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/inference_canary.py $'NOT_PROVIDER_INPUT=1\n'
write_fixture models/e_02_ch_nmrexp/runner/release/checkpoint_canary.pt $'NOT_PROVIDER_INPUT\n'
revision=$(commit_fixture 'add combined ProArt selection')
proart_provider_id=$(input_id "$revision" provider proart)
[[ "$proart_provider_id" =~ ^sha256:[0-9a-f]{64}$ && \
    "$proart_provider_id" != "$provider_id" && "$proart_provider_id" != "$g01_provider_id" && \
    "$(input_id "$revision" provider)" == "$provider_id" && \
    "$(input_id "$revision" provider default)" == "$provider_id" && \
    "$(input_id "$revision" provider g01_local)" == "$g01_provider_id" ]] ||
    fail 'combined selection changed sibling input identities or reused one'
mkdir "$work/provider-proart"
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 proart "$work/provider-proart" >/dev/null
# Prior assertions established both sibling contexts. Reuse only their shared
# implementation/core leaves, excluding each sibling product package.
{
    sed '/^products\//d' "$work/provider-singleton-paths"
    sed '/^products\//d' "$work/actual-paths"
    printf '%s\n' \
        models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py \
        models/e_02_ch_nmrexp/magnet_runner_contracts/runner_e_02_ch_nmrexp/identity.py \
        models/e_02_ch_nmrexp/magnet_runner_contracts/runner_e_02_ch_nmrexp/session.py \
        models/e_02_ch_nmrexp/provider/deployment.toml \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/__init__.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/about/hello.md \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/analysis_failure_policy.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/analysis_failure_policy.toml \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/binding.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/binding_config_v2.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/binding_policy.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/generation_backend.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/identity.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/processor.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/prompts/interpreter.md \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/provider_input.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/runner.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/unix_runner_backend.py \
        models/e_02_ch_nmrexp/pyproject.toml \
        products/proart/provider-deployment.toml \
        products/proart/provider/magnet_provider_products/proart/__init__.py \
        products/proart/provider/magnet_provider_products/proart/command.py \
        products/proart/provider/pyproject.toml
} | LC_ALL=C sort -u > "$work/proart-expected-paths"
list_context_paths "$work/provider-proart" "$work/proart-actual-paths"
diff -u "$work/proart-expected-paths" "$work/proart-actual-paths" ||
    fail 'ProArt capture differs from the closed three-binding source set'
printf '\n# combined selected drift\n' >> \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py"
revision=$(commit_fixture 'change combined-only E02 input')
[[ "$(input_id "$revision" provider proart)" != "$proart_provider_id" && \
    "$(input_id "$revision" provider)" == "$provider_id" && \
    "$(input_id "$revision" provider g01_local)" == "$g01_provider_id" ]] ||
    fail 'selected E02 drift missed ProArt or altered a sibling identity'
cp -- "$source_root/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py" \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py"
revision=$(commit_fixture 'restore combined-only E02 input')
[[ "$(input_id "$revision" provider proart)" == "$proart_provider_id" ]] ||
    fail 'restoring selected E02 bytes did not restore ProArt identity'
for product in '' '../default' 'missing_product' 'bad__key'; do
    if input_id "$revision" provider "$product" > /dev/null 2> "$work/product-rejection"; then
        fail 'malformed or unavailable committed product declaration was accepted'
    fi
done
printf '\n# unselected fixture drift\n' >> \
    "$fixture/models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py"
revision=$(commit_fixture 'change unselected embedded fixture binding')
[[ "$(input_id "$revision" provider)" == "$provider_id" ]] ||
    fail 'the unselected embedded fixture altered default provider inputs'
cp -- "$source_root/models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py" \
    "$fixture/models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py"
revision=$(commit_fixture 'restore unselected embedded fixture binding')
provider_contract_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"}],"product_id":"default"}'
for identity in "$provider_id" "$cpu_id" "$cuda_id"; do
    [[ "$identity" =~ ^sha256:[0-9a-f]{64}$ ]] ||
        fail 'image input identity is malformed'
done
[[ "$cpu_id" != "$cuda_id" ]] || fail 'runner target did not affect image input ID'

provider_reference="$(
    "$fixture/scripts/local-image-reference.sh" provider "$provider_id"
)"
runner_reference="$(
    "$fixture/scripts/local-image-reference.sh" runner "$cpu_id" \
        test_runner cpu
)"
cuda_reference="$(
    "$fixture/scripts/local-image-reference.sh" runner "$cuda_id" \
        test_runner cuda
)"
readonly docker_log="$work/provider-build.docker.log"
readonly build_stdout="$work/provider-build.stdout"
readonly build_stderr="$work/provider-build.stderr"
readonly build_tmp="$work/provider-build-tmp"
readonly build_retire_log="$work/image-retirement-after-build"
interactive_build_choice=0
mkdir "$build_tmp"

run_provider_build() {
    : > "$docker_log"
    : > "$build_stdout"
    : > "$build_stderr"
    rm -f -- "$build_retire_log"
    local -a invocation=(setsid --wait "$fixture/scripts/provider-deployment.sh" provider-build)
    if (( interactive_build_choice == 1 )); then
        local interactive_command
        printf -v interactive_command '%q provider-build' "$fixture/scripts/provider-deployment.sh"
        invocation=(timeout --signal=TERM --kill-after=2s 15s script -qec "$interactive_command" /dev/null)
    fi
    set +e
    env \
        PATH="$test_tools:$PATH" \
        TMPDIR="$build_tmp" \
        IMAGE_PLATFORM=linux/amd64 \
        NETWORK_INTERFACE_INPUT_ORIGIN=undefined NETWORK_INTERFACE_INPUT='' \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_BUILD_RETIRE_LOG="$build_retire_log" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$provider_id" \
        FAKE_DOCKER_IMAGE_REVISION="$revision" \
        FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$provider_contract_inventory" \
        "$@" \
        "${invocation[@]}" \
        > "$build_stdout" 2> "$build_stderr"
    build_status=$?
    set -e
}

for product_input in \
    'PRODUCT_INPUT_ORIGIN=environment' \
    'PRODUCT_INPUT_ORIGIN=file' \
    'PRODUCT_INPUT=' \
    'PRODUCT_INPUT=../default' \
    'PRODUCT_INPUT=unknown'; do
    run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=default "$product_input"
    [[ "$build_status" == 2 && ! -s "$docker_log" && \
        -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] ||
        fail 'invalid PRODUCT selection reached source capture or Docker effects'
done
g01_inventory='{"implementations":[{"implementation_ref":"g01","runner_contract_id":"magnet.g01.runner.v1","runner_ref":"g_01_nmr_forward"}],"product_id":"g01_local"}'
for product_action in config down provider-interpreter-outage-check runner-build; do
    : > "$docker_log"
    if env PATH="$test_tools:$PATH" FAKE_DOCKER_LOG="$docker_log" \
        PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=g01_local \
        "$fixture/scripts/provider-deployment.sh" "$product_action" \
        > "$build_stdout" 2> "$build_stderr"; then
        fail 'PRODUCT reached an unrelated deployment, resilience or runner action'
    fi
    [[ ! -s "$docker_log" && "$(<"$build_stderr")" == *'Cannot use PRODUCT'* ]] ||
        fail 'wrong-action PRODUCT rejection missed its owner or reached Docker effects'
done
run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=g01_local \
    FAKE_DOCKER_IMAGE_INPUT_ID="$g01_provider_id" \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$g01_inventory"
[[ "$build_status" == 0 && ! -s "$build_stderr" && \
    "$(cat "$docker_log")" == *"PROVIDER_CONTRACT_INVENTORY=$g01_inventory"* && \
    "$(<"$build_stdout")" == *"inputs=$g01_provider_id" ]] ||
    fail "G01 product image build did not use its captured identity and declared inventory build argument: $(cat "$build_stderr")"
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'G01 stream capture was not removed'

proart_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},{"implementation_ref":"e02","runner_contract_id":"magnet.e02.runner.v3","runner_ref":"e_02_ch_nmrexp"},{"implementation_ref":"g01","runner_contract_id":"magnet.g01.runner.v1","runner_ref":"g_01_nmr_forward"}],"product_id":"proart"}'
run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=proart \
    FAKE_DOCKER_IMAGE_INPUT_ID="$proart_provider_id" \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$proart_inventory"
[[ "$build_status" == 0 && ! -s "$build_stderr" && \
    "$(cat "$docker_log")" == *"PROVIDER_CONTRACT_INVENTORY=$proart_inventory"* && \
    "$(<"$build_stdout")" == *"inputs=$proart_provider_id" ]] ||
    fail 'ProArt build did not use its selected identity and three-contract inventory'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'ProArt stream capture was not removed'

# Cache selection is explicit; missing or relative paths must fail before Docker.
for invalid_choice in \
    'WHEELHOUSE_INPUT_ORIGIN=environment' \
    'WHEELHOUSE_INPUT=' \
    'WHEELHOUSE_INPUT=relative' \
    'WHEELHOUSE_INPUT=/missing-wheel-cache'; do
    run_provider_build "$invalid_choice"
    [[ "$build_status" == 2 && ! -s "$docker_log" && \
        -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] ||
        fail 'invalid wheelhouse selection reached Docker or retained capture'
done
run_provider_build WHEELHOUSE_INPUT_ORIGIN=undefined WHEELHOUSE_INPUT=''
[[ "$build_status" == 2 && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'must be set on the make command line'* ]] ||
    fail 'an unattended provider build silently selected a cache'

run_provider_build NETWORK_INTERFACE_INPUT_ORIGIN='command line' NETWORK_INTERFACE_INPUT=system
[[ "$build_status" == 2 && ! -s "$docker_log" ]] ||
    fail 'offline provider build accepted a network-route input'

run_provider_build FAKE_MUTATE_PATH="$fixture/unrelated.txt"
[[ "$build_status" == 0 && ! -s "$build_stderr" ]] ||
    fail 'provider build did not accept its verified captured context'
mapfile -t build_commands < "$docker_log"
[[ ${#build_commands[@]} -eq 7 && \
    "${build_commands[0]}" == *'run --rm --cidfile '* && \
    "${build_commands[0]}" == *'--pull=missing --network=none'* && \
    "${build_commands[1]}" == *"build --pull=false --network none --platform linux/amd64"* && \
    "${build_commands[1]}" == *"--build-arg SOURCE_REVISION=$revision"* && \
    "${build_commands[1]}" == *"--build-arg IMAGE_INPUT_ID=$provider_id"* && \
    "${build_commands[1]}" == *"--build-arg PROVIDER_CONTRACT_INVENTORY=$provider_contract_inventory"* && \
    "${build_commands[1]}" == *'--file source/containers/provider/Dockerfile -'* && \
    "${build_commands[5]}" == "tag sha256:0000000000000000000000000000000000000000000000000000000000000001 $provider_reference" && \
    "$(<"$build_stdout")" == \
        "built and verified $provider_reference image=sha256:0000000000000000000000000000000000000000000000000000000000000001 revision=$revision inputs=$provider_id" ]] ||
    fail 'provider build did not publish and verify its exact captured identity'
[[ -f "$build_retire_log" ]] || fail 'provider build did not retire images after releasing its lock'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'provider stream capture was not removed'
git -C "$fixture" restore -- unrelated.txt

run_provider_build FAKE_IMAGE_RETIRE_STATUS=7
[[ "$build_status" == 0 && -f "$build_retire_log" && \
    "$(<"$build_stdout")" == *'built and verified'* && \
    "$(<"$build_stderr")" == *'image was prepared'* && \
    "$(<"$build_stderr")" == *'retirement did not complete'* ]] ||
    fail 'retirement failure changed the completed provider build outcome'

run_provider_build FAKE_PROVIDER_REPORT_STATUS=7
[[ "$build_status" == 7 && "$(cat "$build_stderr")" == *'retirement is unconfirmed'* && \
    -n "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] ||
    fail 'failed selection did not retain its possibly borrowed inputs'
rm -rf -- "$build_tmp"/*

run_provider_build FAKE_PROVIDER_STREAM_STATUS=7
[[ "$build_status" == 7 && "$(cat "$docker_log")" != *'tag sha256:'* ]] ||
    fail 'failed stream was admitted as a provider image'

run_provider_build FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY='{}'
mapfile -t build_commands < "$docker_log"
[[ "$build_status" == 2 && ! -s "$build_stdout" && \
    ${#build_commands[@]} -eq 4 && \
    "$(<"$build_stderr")" == *'product contract inventory does not match'* ]] ||
    fail 'provider build accepted an image with the wrong product contracts'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'failed provider capture was not removed'

run_provider_build FAKE_DOCKER_BUILD_STATUS=7
mapfile -t build_commands < "$docker_log"
[[ "$build_status" == 7 && ! -f "$build_retire_log" && ! -s "$build_stdout" && \
    ${#build_commands[@]} -eq 2 && \
    "$(<"$build_stderr")" == *'no new input tag was published'* ]] ||
    fail 'provider build failure did not preserve its unverified effect state'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'failed provider build capture was not removed'

run_provider_build FAKE_DOCKER_IMAGE_INPUT_ID="sha256:$(printf 'f%.0s' {1..64})"
mapfile -t build_commands < "$docker_log"
[[ "$build_status" == 2 && ! -s "$build_stdout" && \
    ${#build_commands[@]} -eq 3 && \
    "$(<"$build_stderr")" == *'built image did not yield its expected identity'* ]] ||
    fail 'provider build accepted an unverified content-selected tag'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'unverified provider capture was not removed'

write_fixture unrelated.txt $'dirty\n'
run_provider_build
[[ "$build_status" == 2 && ! -s "$build_stdout" && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'uncommitted or untracked changes'* ]] ||
    fail 'provider build admitted a dirty checkout to Docker'
git -C "$fixture" restore -- unrelated.txt

mkdir -p \
    "$fixture/models/e_01_jvae_nmrexp/build/lib" \
    "$fixture/models/e_01_jvae_nmrexp/dist"
run_provider_build
[[ "$build_status" == 2 && ! -s "$build_stdout" && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'host-side Python package output exists'* && \
    "$(<"$build_stderr")" == *'residue: models/e_01_jvae_nmrexp/build'* && \
    "$(<"$build_stderr")" == *'residue: models/e_01_jvae_nmrexp/dist'* ]] ||
    fail 'provider build admitted ignored host-side Python package output'
rm -rf -- \
    "$fixture/models/e_01_jvae_nmrexp/build" \
    "$fixture/models/e_01_jvae_nmrexp/dist"

run_provider_build RUNNER_INPUT_ORIGIN='command line'
[[ "$build_status" == 2 && ! -s "$build_stdout" && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'RUNNER is not an input'* ]] ||
    fail 'provider build admitted a runner selector'

readonly runner_check_log="$work/runner-build.check.log"
readonly runner_stdout="$work/runner-build.stdout"
readonly runner_stderr="$work/runner-build.stderr"

run_runner_build() {
    : > "$docker_log"
    : > "$runner_check_log"
    : > "$runner_stdout"
    : > "$runner_stderr"
    rm -f -- "$build_retire_log"
    set +e
    env \
        PATH="$test_tools:$PATH" \
        TMPDIR="$build_tmp" \
        IMAGE_PLATFORM=linux/amd64 \
        NETWORK_INTERFACE_INPUT_ORIGIN=undefined NETWORK_INTERFACE_INPUT='' \
        RUNNER_INPUT=test_runner \
        RUNNER_INPUT_ORIGIN='command line' \
        TARGET_INPUT=cpu \
        TARGET_INPUT_ORIGIN='command line' \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_BUILD_RETIRE_LOG="$build_retire_log" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$cpu_id" \
        FAKE_DOCKER_IMAGE_REVISION="$revision" \
        FAKE_DOCKER_RUNNER_REF=test_runner \
        FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.test-runner.v1 \
        FAKE_DOCKER_RUNNER_TARGET=cpu \
        FAKE_RUNNER_CHECK_LOG="$runner_check_log" \
        "$@" \
        "$fixture/scripts/provider-deployment.sh" runner-build \
        > "$runner_stdout" 2> "$runner_stderr"
    runner_build_status=$?
    set -e
}

run_runner_build
mapfile -t build_commands < "$docker_log"
[[ "$runner_build_status" == 0 && ! -s "$runner_stderr" && \
    "$(<"$runner_check_log")" == '--target cpu' && \
    ${#build_commands[@]} -eq 6 && \
    "${build_commands[0]}" == *'run --rm --cidfile '* && \
    "${build_commands[1]}" == *"build --pull=false --network none --platform linux/amd64"* && \
    "${build_commands[1]}" == *"--build-arg RUNNER_TARGET=cpu"* && \
    "${build_commands[1]}" == *"--build-arg RUNNER_REF=test_runner"* && \
    "${build_commands[1]}" == *"--build-arg RUNNER_CONTRACT_ID=fixture.test-runner.v1"* && \
    "${build_commands[1]}" == *"--build-arg SOURCE_REVISION=$revision"* && \
    "${build_commands[1]}" == *"--build-arg IMAGE_INPUT_ID=$cpu_id"* && \
    "${build_commands[1]}" == *'--file models/test_runner/runner/Dockerfile.runner -'* && \
    "${build_commands[4]}" == "tag sha256:0000000000000000000000000000000000000000000000000000000000000001 $runner_reference" && \
    "$(<"$runner_stdout")" == \
        "built and verified $runner_reference image=sha256:0000000000000000000000000000000000000000000000000000000000000001 revision=$revision inputs=$cpu_id" ]] ||
    { printf 'runner status: %s\n' "$runner_build_status" >&2; cat "$runner_stderr" "$docker_log" >&2; fail 'runner build did not publish and verify its exact selected target'; }
[[ -f "$build_retire_log" ]] || fail 'runner build did not retire images after releasing its lock'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'runner stream capture was not removed'

run_runner_build FAKE_IMAGE_RETIRE_STATUS=7
[[ "$runner_build_status" == 0 && -f "$build_retire_log" && \
    "$(<"$runner_stdout")" == *'built and verified'* && \
    "$(<"$runner_stderr")" == *'retirement did not complete'* ]] ||
    fail 'retirement failure changed the completed runner build outcome'

run_runner_build FAKE_RUNNER_CHECK_STATUS=7
[[ "$runner_build_status" == 7 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == \
        *'No runner image build or disposable runner service was started'* ]] ||
    fail 'runner build did not preserve its input-check failure'

run_runner_build FAKE_RUNNER_CHECK_STATUS=124
[[ "$runner_build_status" == 124 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == *'status 124'* && \
    "$(<"$runner_stderr")" == *'outer deadline 10m'* ]] ||
    fail 'runner build did not explain its bounded input-check failure'

run_runner_build \
    FAKE_RUNNER_CHECK_MUTATE_PATH="$fixture/unrelated.txt"
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == *'uncommitted or untracked changes'* ]] ||
    fail 'runner build admitted checkout drift after its input check'
git -C "$fixture" restore -- unrelated.txt

run_runner_build FAKE_DOCKER_BUILD_STATUS=124
mapfile -t build_commands < "$docker_log"
[[ "$runner_build_status" == 124 && ! -f "$build_retire_log" && ! -s "$runner_stdout" && \
    ${#build_commands[@]} -eq 2 && \
    "$(<"$runner_stderr")" == *'no new input tag was published'* && \
    "$(<"$runner_stderr")" == *'outer deadline 6h'* ]] ||
    fail 'runner build did not preserve its six-hour deadline failure'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'runner stream capture was not removed'

run_runner_build FAKE_DOCKER_RUNNER_TARGET=cuda
mapfile -t build_commands < "$docker_log"
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    ${#build_commands[@]} -eq 3 && \
    "$(<"$runner_stderr")" == *'requires target cpu'* ]] ||
    fail 'runner build accepted an image with the wrong target label'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'runner stream capture was not removed'

run_runner_build FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.other-contract.v1
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    "$(<"$runner_stderr")" == *'requires contract fixture.test-runner.v1'* ]] ||
    fail 'runner build accepted an image with the wrong contract label'

write_fixture models/test_runner/magnet_runner_contracts/runner_test_runner/identity.py \
    $'RUNNER_REF = "other_runner"\nRUNNER_CONTRACT_ID = "fixture.test-runner.v1"\nRUNNER_IMAGE_ENVIRONMENT = "E01_RUNNER_IMAGE_REF"\nRUNNER_GPU_DEVICE_ENVIRONMENT = "E01_GPU_DEVICE"\n'
commit_fixture 'mismatch runner identity' >/dev/null
run_runner_build
[[ "$runner_build_status" == 2 && ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == *'captured identity selects other_runner'* ]] ||
    fail 'runner build admitted a captured identity for another runner'
write_fixture models/test_runner/magnet_runner_contracts/runner_test_runner/identity.py \
    $'RUNNER_REF = "test_runner"\nRUNNER_CONTRACT_ID = "fixture.test-runner.v1"\nRUNNER_IMAGE_ENVIRONMENT = "E01_RUNNER_IMAGE_REF"\nRUNNER_GPU_DEVICE_ENVIRONMENT = "E01_GPU_DEVICE"\n'
revision=$(commit_fixture 'restore runner identity')

run_runner_build FAKE_RUNNER_CHECK_COMMIT_REPO="$fixture"
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == \
        *'revision changed while the selected runner inputs were checked'* ]] ||
    fail 'runner build admitted a different clean revision after its input check'

readonly config_stdout="$work/deployment-config.stdout"
readonly config_stderr="$work/deployment-config.stderr"
readonly e01_runner_image_env=E01_RUNNER_IMAGE_REF
readonly e01_gpu_env=E01_GPU_DEVICE
readonly e01_binding_env=E01_BINDING_CONFIG_PATH
readonly e01_secret_env=E01_SECRET_ROOT
readonly other_runner_image_env=OTHER_RUNNER_IMAGE_REF
readonly other_gpu_env=OTHER_GPU_DEVICE
readonly other_binding_env=OTHER_BINDING_CONFIG_PATH
readonly other_secret_env=OTHER_SECRET_ROOT
readonly embedded_binding_env=EMBEDDED_FIXTURE_BINDING_CONFIG_PATH
readonly embedded_secret_env=EMBEDDED_FIXTURE_SECRET_ROOT
readonly cpu_variables=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nE01_RUNNER_IMAGE_REF true\nIMAGE_PLATFORM true\n'
readonly cuda_variables=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nE01_GPU_DEVICE true\nE01_RUNNER_IMAGE_REF true\nIMAGE_PLATFORM true\n'
readonly two_implementation_variables=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nE01_RUNNER_IMAGE_REF true\nOTHER_GPU_DEVICE true\nOTHER_RUNNER_IMAGE_REF true\nIMAGE_PLATFORM true\n'
readonly provider_echo_names="PROVIDER_IMAGE_REF $e01_runner_image_env \
PROVIDER_DEPLOYMENT $e01_gpu_env \
PROVIDER_CONFIG_PATH $e01_binding_env PROVIDER_SIGNING_CREDENTIAL_PATH \
$e01_secret_env"
readonly two_implementation_echo_names="$e01_runner_image_env \
$other_runner_image_env $e01_gpu_env $other_gpu_env $e01_binding_env \
$other_binding_env $e01_secret_env $other_secret_env"
readonly mixed_implementation_echo_names="$e01_runner_image_env \
$e01_gpu_env $e01_binding_env $embedded_binding_env $e01_secret_env \
$embedded_secret_env"

run_named_deployment_action() {
    local action=$1 stdout=$2 stderr=$3
    shift 3
    set +e
    env \
        PATH="$test_tools:$PATH" IMAGE_PLATFORM=linux/amd64 \
        DEPLOYMENT_INPUT=test DEPLOYMENT_INPUT_ORIGIN='command line' \
        DOCKER_HOST="unix://$work/fake-docker.sock" \
        MAGNET_DOCKER_ENDPOINT="unix://$work/fake-docker.sock" \
        XDG_RUNTIME_DIR="$work/runtime" \
        RUNNER_INPUT_ORIGIN=undefined TARGET_INPUT_ORIGIN=undefined \
        GPU_DEVICE_INPUT_ORIGIN=undefined \
        PROVIDER_LOCALHOST=0 "$@" \
        "$fixture/scripts/provider-deployment.sh" "$action" \
        > "$stdout" 2> "$stderr"
    deployment_action_status=$?
    set -e
}

run_deployment_config() {
    local preview_revision preview_product preview_id
    preview_revision="$(git -C "$fixture" rev-parse HEAD)"
    preview_product="$(python3 -B -P "$fixture/scripts/toml-to-bash.py" string "$fixture/config/deployments/test/deployment.toml" product_id)" || preview_product=default
    preview_id="$(input_id "$preview_revision" provider "$preview_product" 2>/dev/null)" || preview_id=$provider_id
    : > "$docker_log"
    : > "$config_stdout"
    : > "$config_stderr"
    run_named_deployment_action config "$config_stdout" "$config_stderr" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$preview_id" FAKE_DOCKER_IMAGE_REVISION="$preview_revision" \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$provider_echo_names" \
        "$@"
    config_status=$deployment_action_status
}

# A preview resolves the provider image, freezes selected inputs and removes its private staging.
write_fixture unrelated.txt $'dirty preview\n'
run_deployment_config
mapfile -t config_commands < <(sed -n '/^compose .* config/p' "$docker_log")
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    ${#config_commands[@]} -eq 2 && \
    "${config_commands[0]}" == \
        *"-f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml config --variables"* && \
    "${config_commands[1]}" == \
        *"-p magnet-deploy-provider-test --project-directory $fixture -f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml -f $fixture/compose/provider.yml -f $fixture/models/e_01_jvae_nmrexp/provider/provider.compose.yml -f $fixture/compose/provider-deployment.yml -f "*"/config/delivery.compose.json config"* && \
    "$(<"$config_stdout")" == *"PROVIDER_IMAGE_REF=sha256:0000000000000000000000000000000000000000000000000000000000000001"* && \
    "$(<"$config_stdout")" == *"$e01_runner_image_env=$runner_reference"* && \
    "$(<"$config_stdout")" == *"PROVIDER_DEPLOYMENT=test"* && \
    "$(<"$config_stdout")" == *"PROVIDER_CONFIG_PATH=$fixture/secrets/deployments/test/bundles/generation-"*"/config/provider.toml"* && \
    "$(<"$config_stdout")" == *"$e01_binding_env=$fixture/secrets/deployments/test/bundles/generation-"*"/config/implementations/e01.toml"* && \
    "$(<"$config_stdout")" == *"PROVIDER_SIGNING_CREDENTIAL_PATH=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/provider.signing.private.json"* && \
    "$(<"$config_stdout")" == *"$e01_secret_env=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/implementations/e01"* ]] ||
    fail "deployment config did not atomically project its exact committed inputs: $(<"$config_stderr")"
[[ -z "$(find "$fixture/secrets/deployments/test/bundles" -mindepth 1 -print -quit)" ]] ||
    fail 'successful preview retained its private input staging'
run_deployment_config FAKE_DOCKER_IDENTITY_RUN_STATUS=23
[[ "$config_status" == 2 && ! -s "$config_stdout" && \
    "$(<"$config_stderr")" == *'creation of probe magnet-deploy-provider-test-input-identity may still be pending'* && \
    "$(<"$config_stderr")" == *'Rerun the same provider deployment operation to reconcile it.'* ]] ||
    fail "ambiguous identity-probe failure was not preserved (status=$config_status; stderr=$(<"$config_stderr"))"
run_deployment_config FAKE_IDENTITY_RETIREMENT_STATUS=2
[[ "$config_status" == 2 && ! -s "$config_stdout" && \
    "$(<"$config_stderr")" == *'host process did not retire'* && \
    "$(<"$config_stderr")" == *'No deployment inputs were staged'* ]] ||
    fail 'unconfirmed identity-probe process retirement allowed input staging'
run_deployment_config FAKE_DELIVERY_MUTATE_DEFINITION=1
[[ "$config_status" == 0 && "$(<"$fixture/secrets/deployments/test/api.toml")" == 'definition = "changed"' ]] ||
    fail 'preview did not freeze the captured definition across source mutation'
assert_file_contains "$docker_log" "dst=/grants$fixture/selected-credential.json,readonly" \
    'freeze did not receive the exact selected credential grant'
assert_file_contains "$docker_log" "dst=/grants$fixture/selected-ca.crt,readonly" \
    'freeze did not receive the exact selected CA grant'
assert_file_excludes "$docker_log" '/unselected/' 'helper received an unselected trust input'
printf '%s\n' 'definition = "captured"' > "$fixture/secrets/deployments/test/api.toml"
chmod 0600 "$fixture/secrets/deployments/test/api.toml"

git -C "$fixture" restore -- unrelated.txt

run_deployment_config \
    RUNNER_INPUT_ORIGIN='command line' RUNNER_INPUT=other_runner
[[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
    "$(<"$config_stderr")" == *"RUNNER is not an input to repository operation 'config'"* ]] ||
    fail 'deployment config accepted a product-owned runner selector'

cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets-cuda.toml" \
    "$fixture/config/deployments/test/deployment.toml"
run_deployment_config FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cuda_variables"
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    "$(<"$config_stdout")" == *"$e01_runner_image_env=$cuda_reference"* && \
    "$(<"$config_stdout")" == \
        *"$e01_gpu_env=GPU-11111111-2222-3333-4444-555555555555"* ]] ||
    fail 'deployment config did not project the target-declared GPU input'
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets.toml" \
    "$fixture/config/deployments/test/deployment.toml"

run_deployment_config TARGET_INPUT_ORIGIN='command line'
[[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
    "$(<"$config_stderr")" == *"TARGET is not an input"* ]] ||
    fail 'deployment config accepted command-line target authority'

run_deployment_config GPU_DEVICE_INPUT_ORIGIN='command line'
[[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
    "$(<"$config_stderr")" == *"GPU_DEVICE is not an input"* ]] ||
    fail 'deployment config accepted command-line GPU authority'

run_deployment_config FAKE_DOCKER_COMPOSE_CONFIG_STATUS=7
[[ "$config_status" == 7 && ! -s "$config_stdout" ]] ||
    fail 'failed deployment config published a partial preview'

run_deployment_config FAKE_DOCKER_COMPOSE_VARIABLES_STATUS=7
[[ "$config_status" == 7 && ! -s "$config_stdout" ]] ||
    fail 'runner-input inspection failure lost deployment-preview context'

select_two_implementation_deployment() {
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/provider-deployment-two-implementations.toml" \
        "$fixture/products/default/provider-deployment.toml"
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets-two-implementations.toml" \
        "$fixture/config/deployments/test/deployment.toml"
}

select_mixed_deployment() {
    cp -- "$source_root/repository_checks/fixtures/provider-products/mixed.toml" \
        "$fixture/products/default/provider-deployment.toml"
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets.toml" \
        "$fixture/config/deployments/test/deployment.toml"
}

select_runnerless_deployment() {
    # This fixture switches both the default and explicitly named product to
    # a runnerless declaration; unrelated products remain independent.
    cp -- "$source_root/repository_checks/fixtures/provider-products/runnerless.toml" \
        "$fixture/products/default/provider-deployment.toml"
    mkdir -p "$fixture/products/runnerless_fixture/provider"
    cp -- "$source_root/repository_checks/fixtures/provider-products/runnerless.toml" \
        "$fixture/products/runnerless_fixture/provider-deployment.toml"
    cp -- "$fixture/products/default/provider/product.py" \
        "$fixture/products/default/provider/pyproject.toml" \
        "$fixture/products/runnerless_fixture/provider/"
    write_fixture products/runnerless_fixture/provider/image-inputs.txt \
        $'products/runnerless_fixture/provider/product.py\nproducts/runnerless_fixture/provider/pyproject.toml\n'
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets-runnerless.toml" \
        "$fixture/config/deployments/test/deployment.toml"
}

select_two_implementation_deployment
duplicate_manifest_cases=(
    $'implementation_ref = "e01"\nrunner_ref = "other_runner"\n'
    'repeats implementation ref: e01'
    $'implementation_ref = "other"\nrunner_ref = "test_runner"\n'
    'repeats runner ref: test_runner'
)
for ((case_index = 0; case_index < ${#duplicate_manifest_cases[@]}; case_index += 2)); do
    write_fixture models/other/provider/deployment.toml \
        "${duplicate_manifest_cases[case_index]}"
    run_deployment_config
    [[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
        "$(<"$config_stderr")" == *"${duplicate_manifest_cases[case_index + 1]}"* ]] ||
        fail 'provider product accepted duplicate implementation authority'
done
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/implementation-deployment-other.toml" \
    "$fixture/models/other/provider/deployment.toml"

two_implementation_revision=$(commit_fixture 'select two fixture implementations')
two_provider_id=$(input_id "$two_implementation_revision" provider)
mkdir "$work/provider-two-implementations"
"$fixture/scripts/image-build-inputs.sh" materialize provider \
    "$two_implementation_revision" linux/amd64 \
    "$work/provider-two-implementations" >/dev/null
[[ "$two_provider_id" != "$provider_id" ]] ||
    fail 'selecting another implementation did not alter provider inputs'
list_context_paths "$work/provider-two-implementations" "$work/provider-two-paths"
comm -13 "$work/provider-singleton-paths" "$work/provider-two-paths" \
    > "$work/provider-added-paths"
comm -23 "$work/provider-singleton-paths" "$work/provider-two-paths" \
    > "$work/provider-removed-paths"
printf '%s\n' \
    models/other/provider/binding.py \
    models/other/provider/deployment.toml \
    models/other/pyproject.toml > "$work/expected-paths"
[[ ! -s "$work/provider-removed-paths" ]] && \
    diff -u "$work/expected-paths" "$work/provider-added-paths" ||
    fail 'provider context omitted a selected implementation closure'
two_e01_id=$(input_id "$two_implementation_revision" runner test_runner cpu)
two_e01_reference="$(
    "$fixture/scripts/local-image-reference.sh" \
        runner "$two_e01_id" test_runner cpu
)"
other_id=$(input_id "$two_implementation_revision" runner other_runner edge)
other_reference="$(
    "$fixture/scripts/local-image-reference.sh" \
        runner "$other_id" other_runner edge
)"

run_deployment_config \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$two_implementation_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$two_implementation_echo_names"
mapfile -t config_commands < <(sed -n '/^compose .* config/p' "$docker_log")
two_config_output="$(<"$config_stdout")"
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    ${#config_commands[@]} -eq 3 && \
    "${config_commands[0]}" == *"models/test_runner/runner/targets/cpu/serve.compose.yml config --variables"* && \
    "${config_commands[1]}" == *"models/other_runner/runner/targets/edge/serve.compose.yml config --variables"* && \
    "${config_commands[2]}" == \
        *"-f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml -f $fixture/models/other_runner/runner/serve.compose.yml -f $fixture/models/other_runner/runner/targets/edge/serve.compose.yml -f $fixture/compose/provider.yml -f $fixture/models/e_01_jvae_nmrexp/provider/provider.compose.yml -f $fixture/models/other/provider/provider.compose.yml -f $fixture/compose/provider-deployment.yml -f "*"/config/delivery.compose.json config"* && \
    "$two_config_output" == *"$e01_runner_image_env=$two_e01_reference"* && \
    "$two_config_output" == *"$other_runner_image_env=$other_reference"* && \
    "$two_config_output" == *"$e01_gpu_env="$'\n'* && \
    "$two_config_output" == *"$other_gpu_env=GPU-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"* && \
    "$two_config_output" == *"$other_binding_env=$fixture/secrets/deployments/test/bundles/generation-"*"/config/implementations/other.toml"* && \
    "$two_config_output" == *"$other_secret_env=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/implementations/other"* ]] ||
    fail 'deployment config did not render every implementation in product order'

select_mixed_deployment
mixed_revision=$(commit_fixture 'select mixed runner-backed and embedded fixture implementations')
mixed_provider_id=$(input_id "$mixed_revision" provider)
mkdir "$work/provider-mixed"
"$fixture/scripts/image-build-inputs.sh" materialize provider \
    "$mixed_revision" linux/amd64 "$work/provider-mixed" >/dev/null
list_context_paths "$work/provider-mixed" "$work/provider-mixed-paths"
comm -13 "$work/provider-singleton-paths" "$work/provider-mixed-paths" \
    > "$work/provider-added-paths"
comm -23 "$work/provider-singleton-paths" "$work/provider-mixed-paths" \
    > "$work/provider-removed-paths"
printf '%s\n' \
    models/embedded_fixture/provider/deployment.toml \
    models/embedded_fixture/provider/embedded_fixture.toml.example \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/about/hello.md \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/analysis_failure_policy.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/analysis_failure_policy.toml \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/binding.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/binding_config_v1.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/identity.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/runtime_owner.py \
    models/embedded_fixture/provider/provider.compose.yml \
    models/embedded_fixture/pyproject.toml > "$work/expected-paths"
[[ "$mixed_provider_id" != "$provider_id" && \
    ! -s "$work/provider-removed-paths" ]] && \
    diff -u "$work/expected-paths" "$work/provider-added-paths" ||
    fail 'provider context omitted the runnerless implementation closure'

run_deployment_config \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names"
mapfile -t config_commands < <(sed -n '/^compose .* config/p' "$docker_log")
mixed_config_output="$(<"$config_stdout")"
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    ${#config_commands[@]} -eq 2 && \
    "${config_commands[0]}" == *"models/test_runner/runner/targets/cpu/serve.compose.yml config --variables"* && \
    "${config_commands[1]}" == \
        *"-f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml -f $fixture/compose/provider.yml -f $fixture/models/e_01_jvae_nmrexp/provider/provider.compose.yml -f $fixture/models/embedded_fixture/provider/provider.compose.yml -f $fixture/compose/provider-deployment.yml -f "*"/config/delivery.compose.json config"* && \
    "$mixed_config_output" == *"$e01_runner_image_env=$two_e01_reference"* && \
    "$mixed_config_output" == *"$embedded_binding_env=$fixture/secrets/deployments/test/bundles/generation-"*"/config/implementations/embedded_fixture.toml"* && \
    "$mixed_config_output" == *"$embedded_secret_env=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/implementations/embedded_fixture"* && \
    "$mixed_config_output" != *'EMBEDDED_FIXTURE_RUNNER_IMAGE_REF'* && \
    "$mixed_config_output" != *'EMBEDDED_FIXTURE_GPU_DEVICE'* ]] ||
    fail 'mixed deployment did not render the runnerless provider contribution without runner inputs'

write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations.embedded_fixture]\ntarget = []\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'implementation without a runner requirement: embedded_fixture'* ]] ||
    fail 'deployment targets accepted a runnerless implementation'

write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations.foreign]\ntarget = []\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'foreign implementation: foreign'* ]] ||
    fail 'deployment targets interpreted a foreign implementation body'

write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations]\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'do not match the runner-backed provider implementations'* ]] ||
    fail 'deployment targets accepted a missing runner-backed implementation'

select_runnerless_deployment
commit_fixture 'capture runnerless preview product' >/dev/null
write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "runnerless_fixture"\n\n[implementations.""]\ntarget = "cpu"\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'keys cannot represent empty table keys'* ]] ||
    fail 'runnerless deployment targets accepted an empty implementation key'

cp -- "$source_root/repository_checks/fixtures/image-build-inputs/provider-deployment.toml" \
    "$fixture/products/default/provider-deployment.toml"
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets.toml" \
    "$fixture/config/deployments/test/deployment.toml"
commit_fixture 'restore singleton deployment fixture' >/dev/null

provider_image_id="sha256:$(printf '1%.0s' {1..64})"
runner_image_id="sha256:$(printf '2%.0s' {1..64})"
cp -- "$source_root/repository_checks/fixtures/fake-image-identity-resolver.sh" \
    "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
commit_fixture 'install deployment-up image fixture' >/dev/null
readonly up_stdout="$work/deployment-up.stdout"
readonly up_stderr="$work/deployment-up.stderr"
readonly runner_container_id="$(printf 'a%.0s' {1..64})"
readonly provider_container_id="$(printf 'b%.0s' {1..64})"
readonly retired_runner_container_id="$(printf 'd%.0s' {1..64})"
readonly singleton_runner_images="test_runner=$runner_image_id"
readonly singleton_running_containers=$'runner-e01='"$runner_container_id"$'\nprovider='"$provider_container_id"
readonly singleton_container_images="$runner_container_id=$runner_image_id
$provider_container_id=$provider_image_id"
readonly owned_retired_topology=$'provider\tFalse\t'"$provider_container_id"$'\t'"$fixture"$'\ttest\nrunner\tFalse\t'"$retired_runner_container_id"$'\t'"$fixture"$'\ttest'
readonly malformed_owned_topology=$'runner/[old]\tFalse\t'"$retired_runner_container_id"$'\t'"$fixture"$'\ttest'
run_deployment_up() {
    : > "$docker_log"
    run_named_deployment_action up "$up_stdout" "$up_stderr" \
        XDG_RUNTIME_DIR="$work/runtime" \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_ROUTE_CHECKOUT="$fixture" \
        FAKE_VOLUME_SELECTED_PATH="$work/route-project" \
        FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
        FAKE_RUNNER_IMAGE_IDS="$singleton_runner_images" \
        FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$provider_contract_inventory" \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$provider_echo_names" \
        FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\nrunner-e01\n' \
        FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\nrunner-session-e01\n' \
        FAKE_DOCKER_RUNNING_CONTAINERS="$singleton_running_containers" \
        FAKE_DOCKER_CONTAINER_IMAGES="$singleton_container_images" "$@"
    up_status=$deployment_action_status
}

run_deployment_up FAKE_INITIAL_NAMESPACE_STATUS=1
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'Cannot determine provider identity probe identities'* && \
    "$(<"$up_stderr")" == *'before the identity probe was created'* && \
    "$(<"$up_stderr")" == *'No deployment inputs were staged.'* ]] ||
    fail 'an unqualified map-reader namespace created or admitted a provider identity probe'
assert_file_excludes "$docker_log" 'run --detach' \
    'an unqualified map-reader namespace created an identity probe'

run_deployment_up FAKE_DELIVERY_FREEZE_STATUS=7
[[ "$up_status" == 7 && ! -s "$up_stdout" && \
    "$(<"$up_stderr")" == *'selected provider inputs could not be frozen'* ]] ||
    fail 'failed input freezing did not preserve its refusal before replacement'
assert_file_excludes "$docker_log" ' stop provider' \
    'failed input freezing stopped the incumbent provider'
assert_file_excludes "$docker_log" ' up -d ' \
    'failed input freezing started deployment services'
[[ -z "$(find "$fixture/secrets/deployments/test/bundles" -mindepth 1 -print -quit)" ]] ||
    fail 'a retired failed freezer left unpublished inputs'

for missing_shared_volume in fixture-proxy-socket fixture-outbox-socket; do
    run_deployment_up FAKE_SHARED_VOLUME_MISSING="$missing_shared_volume"
    [[ "$up_status" != 0 && "$(<"$up_stderr")" == *'selected shared volume is unavailable'* ]] ||
        fail 'a missing shared socket volume did not refuse provider replacement'
    assert_file_excludes "$docker_log" ' run --name ' \
        'a missing shared socket volume started a one-off validator'
    assert_file_excludes "$docker_log" ' stop --timeout -1 provider' \
        'a missing shared socket volume stopped the incumbent'
done

for missing_shared_volume in fixture-proxy-socket fixture-outbox-socket; do
    run_deployment_up FAKE_SHARED_VOLUME_DISAPPEARS="$missing_shared_volume"
    [[ "$up_status" != 0 && "$(<"$up_stderr")" == *'selected shared volume is unavailable'* ]] ||
        fail 'a shared socket volume lost after startup validation did not refuse the signed read'
    assert_file_contains "$docker_log" ' validate-startup ' 'the disappearing-volume witness did not reach startup validation'
    assert_file_excludes "$docker_log" ' check-api ' 'a missing shared socket volume reached the signed read'
    assert_file_excludes "$docker_log" 'stop --timeout -1 provider' 'a missing shared socket volume stopped the incumbent'
    assert_file_excludes "$docker_log" 'volume create' 'provider validation created a shared volume'
    find "$fixture/secrets/deployments/test/bundles" -mindepth 1 -maxdepth 1 -type d -name 'generation-*' \
        -exec chmod -R u+w {} \; -exec rm -rf {} \;
done

run_deployment_up \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\n'
[[ "$up_status" != 0 && \
    "$(<"$up_stderr")" == *'runner-session-e01 volume'* ]] ||
    fail 'Cannot prove incomplete-runner-topology rejection: the fixture did not return its owning diagnostic.' \
        "$(<"$up_stderr")"
assert_file_excludes "$docker_log" ' run --name ' \
    'topology rejection started the provider validator'
assert_file_excludes "$docker_log" ' stop provider' \
    'topology rejection stopped the incumbent provider'

run_deployment_up \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'runner-session-e01\n'
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'provider-lifetime volume'* ]] ||
    fail 'provider replacement accepted a topology without its shared supervisor lifetime volume'
assert_file_excludes "$docker_log" ' run --name ' \
    'missing lifetime volume reached provider startup validation'
assert_file_excludes "$docker_log" ' stop --timeout ' \
    'missing lifetime volume stopped the incumbent provider'

for lifetime_record in \
    $'magnet-deploy-provider-test_provider-lifetime\tforeign-project\tprovider-lifetime\ttest' \
    $'magnet-deploy-provider-test_provider-lifetime\tmagnet-deploy-provider-test\tforeign-volume\ttest' \
    $'magnet-deploy-provider-test_provider-lifetime\tmagnet-deploy-provider-test\tprovider-lifetime\tforeign-deployment'; do
    run_deployment_up FAKE_DOCKER_VOLUME_OUTPUT="$lifetime_record"
    [[ "$up_status" == 2 && \
        "$(<"$up_stderr")" == *'provider-lifetime is not owned by this deployment'* ]] ||
        fail 'provider replacement accepted a lifetime volume with foreign ownership facts'
    assert_file_excludes "$docker_log" ' run --name ' \
        'foreign lifetime-volume ownership reached provider startup validation'
    assert_file_excludes "$docker_log" ' stop --timeout ' \
        'foreign lifetime-volume ownership stopped the incumbent provider'
done

run_deployment_up FAKE_DOCKER_PS_OUTPUT="$malformed_owned_topology"
[[ "$up_status" != 0 && "$(<"$up_stderr")" == *'malformed'* ]] ||
    fail 'provider replacement accepted a malformed owned service identity'
assert_file_excludes "$docker_log" ' stop provider' \
    'malformed service ownership stopped the incumbent provider'

run_deployment_up \
    FAKE_DOCKER_VOLUME_OUTPUT=$'magnet-deploy-provider-test_provider-lifetime\tmagnet-deploy-provider-test\tprovider-lifetime\ttest' \
    FAKE_DOCKER_COMPOSE_RUN_STATUS=7 \
    FAKE_DOCKER_COMPOSE_RUN_MUTATE_PATH="$fixture/config/deployments/test/provider.toml"
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 7 ]] || fail \
    "provider startup-validation fixture returned $up_status: $(<"$up_stderr")" \
    "fixture status: $(git -C "$fixture" status --short)"
[[ ! -s "$up_stdout" ]] ||
    fail 'provider startup-validation failure wrote stdout'
[[ ${#input_bundles[@]} -eq 1 ]] ||
    fail 'provider replacement did not retain exactly one input generation'
readonly input_bundle=${input_bundles[0]}
assert_file_equals "$input_bundle/config/provider.toml" 'config = 1' \
    'frozen provider config changed after the live config was edited'
assert_file_equals "$input_bundle/secrets/provider.signing.private.json" \
    '{"fixture": true}' 'frozen signing credential changed'
assert_file_equals "$input_bundle/config/implementations/e01.toml" 'e01 = 1' \
    'frozen implementation binding document changed'
assert_file_equals "$input_bundle/config/server-a-ca.crt" 'fixture CA' \
    'frozen selected CA certificate changed'
[[ -f "$input_bundle/secrets/implementations/e01/openai-chat-completions.d/.keep" ]] ||
    fail 'frozen implementation input omitted a directory entry'
assert_file_contains "$input_bundle/compose.yml" "$input_bundle" \
    'frozen Compose does not mount the retained input generation'
assert_file_excludes "$input_bundle/compose.yml" \
    "$fixture/config/deployments/test" \
    'frozen Compose still mounts live provider configuration'
assert_file_excludes "$input_bundle/compose.yml" \
    "$fixture/selected-credential.json" \
    'frozen Compose still mounts the live selected credential'
assert_file_excludes "$input_bundle/compose.yml" \
    "$fixture/secrets/deployments/test/implementations/e01" \
    'frozen Compose still mounts the live implementation input'
assert_file_excludes "$input_bundle/compose.yml" "$fixture/selected-ca.crt" \
    'frozen Compose still mounts the live selected CA certificate'
assert_file_contains "$up_stderr" 'startup validation' \
    'provider validation failure lost its operation context'
assert_file_contains "$up_stderr" 'input bundle retained' \
    'provider validation failure did not report retained inputs'
[[ -z "$(find "$input_bundle/config/provider.toml" \
    "$input_bundle/config/implementations" "$input_bundle/config/server-a-ca.crt" \
    "$input_bundle/secrets" -type f -perm /u+w -print -quit)" && \
    -z "$(find "$input_bundle" -type d -perm /u+w -print -quit)" ]] ||
    fail 'published runtime inputs or directories remain owner-writable'
[[ "$(stat -Lc '%a' -- "$input_bundle/config/deployment.toml")" == 600 && \
    "$(stat -Lc '%a' -- "$input_bundle/compose.yml")" == 400 && \
    "$(stat -Lc '%a' -- "$input_bundle/validation-route.compose.yml")" == 400 ]] ||
    fail 'published host-only deployment snapshots have unexpected permissions'

readonly stale_stage="$fixture/secrets/deployments/test/bundles/.staging.stale"
readonly external_sentinel="$work/external-input-sentinel"
printf 'unchanged\n' > "$external_sentinel"
chmod 0400 "$external_sentinel"
ln -s "$external_sentinel" "$stale_stage"
run_deployment_up \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" ]] ||
    fail "provider replacement did not reach healthy readiness: $(<"$up_stderr")"
assert_file_contains "$docker_log" 'volume inspect --format {{.Name}} fixture-proxy-socket' \
    'provider replacement did not inspect the shared proxy volume'
assert_file_contains "$docker_log" 'volume inspect --format {{.Name}} fixture-outbox-socket' \
    'provider replacement did not inspect the shared outbox volume'
assert_file_excludes "$docker_log" 'up -d --wait --wait-timeout 120 --no-build --pull never api' \
    'provider replacement started a private API proxy'
assert_file_contains "$docker_log" 'validation-route.compose.yml' \
    'signed validation did not use its isolated frozen route snapshot'
validation_start_line=$(first_file_line "$docker_log" 'volume inspect --format {{.Name}} fixture-proxy-socket')
validation_read_line=$(first_file_line "$docker_log" 'check-api /run/config/magnet-provider/provider.toml')
validation_cleanup_line=$(awk -v start="$validation_read_line" 'NR > start && /validation-route[.]compose[.]yml down --volumes --remove-orphans/ {print NR; exit}' "$docker_log")
provider_stop_line=$(first_file_line "$docker_log" 'stop --timeout -1 provider')
[[ -n "$validation_cleanup_line" ]] && (( validation_start_line < validation_read_line && validation_read_line < validation_cleanup_line && validation_cleanup_line < provider_stop_line )) ||
    fail 'shared-volume inspection and validation cleanup did not surround the signed read before incumbent stop'
[[ ${#input_bundles[@]} -eq 1 && ! -e "$input_bundle" && \
    ! -e "$stale_stage" && "$(stat -Lc '%a' "$external_sentinel")" == 400 && \
    "$(<"$external_sentinel")" == unchanged ]] ||
    fail 'healthy provider replacement retained superseded input generations'
assert_file_contains "$up_stdout" "inputs=${input_bundles[0]}" \
    'provider readiness did not identify its retained input generation'
route_container_id=$(printf 'd%.0s' {1..64})
route_status_row=$'service=api\toneoff=False\tdeployment=test\tid='"$route_container_id"$'\timage=fixture\tinputs=\trevision=\ttarget=\tstate=running\tstatus=healthy\tcheckout='"$fixture"
status_old_bundle="$fixture/secrets/deployments/test/bundles/generation-status"
mkdir "$status_old_bundle"
printf 'retained historical API composition\n' > "$status_old_bundle/compose.yml"
route_receipt=$'magnet-deploy-provider-test\tproxy\tfixture\ttest\t'"$status_old_bundle/compose.yml"$'\t'"$provider_image_id"
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="$route_status_row" FAKE_ROUTE_INSPECTION="$route_receipt"
[[ "$deployment_action_status" == 0 && "$(<"$up_stdout")" == *'service=api'* ]] ||
    fail "provider status did not recognize the route in its retained frozen plan: $(<"$up_stderr")"
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="$route_status_row" \
    FAKE_ROUTE_INSPECTION="${route_receipt/$'\tfixture\t'/$'\tforeign\t'}"
[[ "$deployment_action_status" != 0 ]] ||
    fail 'provider status accepted a route container with a foreign binding receipt'
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="${route_status_row/service=api/service=unapproved-name}" \
    FAKE_ROUTE_INSPECTION="$route_receipt" FAKE_ROUTE_SERVICE_NAME=unapproved-name
[[ "$deployment_action_status" != 0 ]] ||
    fail 'provider status accepted a route outside the SDK stable service names'
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="$route_status_row" FAKE_ROUTE_INSPECTION="$route_receipt" \
    FAKE_ROUTE_BAD_DEPENDENCY=1
[[ "$deployment_action_status" != 0 ]] ||
    fail 'provider status accepted a historical API route without its completed initializer'
rm -rf "$status_old_bundle"
provider_stop_line=$(first_file_line "$docker_log" 'stop --timeout -1 provider')
runner_reconciliation_line=$(first_file_line "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-e01')
(( provider_stop_line < runner_reconciliation_line )) ||
    fail 'obsolete owned services were not retired after the provider stopped'

readonly retired_api_bundle="$fixture/secrets/deployments/test/bundles/generation-retire"
readonly retired_api_volume=magnet-deploy-provider-test-route-old
readonly retired_api_receipt="$work/retired-api-volume"
mkdir "$retired_api_bundle"
printf 'retained old composition\n' > "$retired_api_bundle/compose.yml"
run_deployment_up \
    FAKE_OLD_API_VOLUME="$retired_api_volume" \
    FAKE_OLD_API_REMOVED="$retired_api_receipt" \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
[[ "$up_status" == 0 && -f "$retired_api_receipt" && ! -e "$retired_api_bundle" ]] ||
    fail 'provider replacement did not retire the unused old API volume before pruning its frozen inputs'
assert_file_excludes "$docker_log" 'volume rm fixture-proxy-socket' \
    'old API retirement attempted to remove the shared proxy socket'
assert_file_excludes "$docker_log" 'volume rm fixture-outbox-socket' \
    'old API retirement attempted to remove the shared outbox socket'

rm -f "$retired_api_receipt"
mkdir "$retired_api_bundle"
printf 'retained old composition\n' > "$retired_api_bundle/compose.yml"
run_deployment_up \
    FAKE_OLD_API_VOLUME=magnet-deploy-provider-test-route-fixture \
    FAKE_CURRENT_EXTERNAL_VOLUME=magnet-deploy-provider-test-route-fixture \
    FAKE_OLD_API_REMOVED="$retired_api_receipt" \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
[[ "$up_status" == 0 && ! -e "$retired_api_receipt" && ! -e "$retired_api_bundle" ]] ||
    fail 'provider replacement removed an API volume still used by the selected plan'

for retirement_failure in borrower foreign inspect replaced remove remove-after interrupt; do
    rm -f "$retired_api_receipt"
    mkdir "$retired_api_bundle"
    printf 'retained old composition\n' > "$retired_api_bundle/compose.yml"
    retirement_settings=()
    case "$retirement_failure" in
        borrower) retirement_settings+=(FAKE_OLD_API_BORROWER=1) ;;
        foreign) retirement_settings+=(FAKE_OLD_API_OWNER=foreign-project) ;;
        inspect) retirement_settings+=(FAKE_OLD_API_INSPECT_STATUS=7) ;;
        replaced)
            rm -f "$work/old-api-inspected"
            retirement_settings+=(FAKE_OLD_API_SWAP=1 FAKE_OLD_API_INSPECTED="$work/old-api-inspected")
            ;;
        remove) retirement_settings+=(FAKE_DOCKER_VOLUME_RM_STATUS=7) ;;
        remove-after) retirement_settings+=(FAKE_DOCKER_VOLUME_RM_STATUS=7 FAKE_OLD_API_REMOVE_AFTER=1) ;;
        interrupt) retirement_settings+=(FAKE_DOCKER_VOLUME_RM_STATUS=130 FAKE_OLD_API_REMOVE_AFTER=1) ;;
    esac
    run_deployment_up \
        FAKE_OLD_API_VOLUME="$retired_api_volume" \
        FAKE_OLD_API_REMOVED="$retired_api_receipt" \
        FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
        FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
        "${retirement_settings[@]}"
    [[ "$up_status" != 0 && -d "$retired_api_bundle" && \
        "$(<"$up_stderr")" == *'new provider may already be serving'* ]] ||
        fail "old API retirement did not retain ownership evidence after $retirement_failure"
    if [[ "$retirement_failure" == remove-after || "$retirement_failure" == interrupt ]]; then
        [[ -f "$retired_api_receipt" && "$(<"$up_stderr")" == *'may have been removed'* ]] ||
            fail 'old API retirement lost the uncertain removal effect'
        if [[ "$retirement_failure" == interrupt && "$up_status" != 130 ]]; then
            fail 'old API retirement lost the interrupted exit status'
        fi
    else
        [[ ! -f "$retired_api_receipt" ]] ||
            fail "old API retirement removed a volume after $retirement_failure"
    fi
    assert_file_excludes "$docker_log" 'volume rm fixture-proxy-socket' \
        'old API retirement attempted to remove the shared proxy socket'
    assert_file_excludes "$docker_log" 'volume rm fixture-outbox-socket' \
        'old API retirement attempted to remove the shared outbox socket'
    if [[ "$retirement_failure" == replaced ]]; then
        assert_file_contains "$up_stderr" 'changed during inspection' \
            'old API replacement lost its ownership-change diagnosis'
    fi
    rm -rf "$retired_api_bundle"
done

mkdir "$retired_api_bundle"
run_deployment_up \
    FAKE_OLD_API_VOLUME="$retired_api_volume" \
    FAKE_OLD_API_REMOVED="$retired_api_receipt" \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
[[ "$up_status" != 0 && -d "$retired_api_bundle" && \
    "$(<"$up_stderr")" == *'retained deployment plan is missing'* ]] ||
    fail 'old API retirement discarded a generation with missing ownership evidence'
rmdir "$retired_api_bundle"

for stop_status in 124 130 143; do
    run_deployment_up \
        FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
        FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
        FAKE_DOCKER_STOP_STATUS="$stop_status"
    [[ "$up_status" == "$stop_status" ]] ||
        fail 'unconfirmed provider stop lost its timeout or interruption status'
    assert_file_contains "$docker_log" 'stop --timeout -1 provider' \
        'provider replacement requested a finite force-kill timeout'
    if grep -F "compose -p magnet-deploy-provider-test --project-directory $fixture " "$docker_log" | grep -F ' up -d ' >/dev/null; then
        fail 'unconfirmed provider stop allowed production replacement containers to start'
    fi
    assert_file_contains "$up_stderr" 'may still be draining' \
        'unconfirmed provider stop omitted its retained-drain uncertainty'
done

run_deployment_up FAKE_DOCKER_COMPOSE_UP_STATUS=7
[[ "$up_status" == 7 && "$(<"$up_stderr")" == *'runner reconciliation did not complete'* ]] ||
    fail 'failed runner reconciliation lost its stopped-provider diagnosis'
assert_file_contains "$docker_log" ' check-api ' 'runner reconciliation preceded the signed candidate read'
assert_file_excludes "$docker_log" '--force-recreate provider' 'failed runner reconciliation started the provider'

run_deployment_up FAKE_DOCKER_DOWN_STATUS=7
[[ "$up_status" != 0 ]] || fail 'unconfirmed validation route cleanup allowed provider replacement'
assert_file_excludes "$docker_log" 'stop --timeout -1 provider' 'unconfirmed validation route cleanup stopped the incumbent'
[[ -n "$(find "$fixture/secrets/deployments/test/bundles" -name validation-route.compose.yml -print -quit)" ]] ||
    fail 'unconfirmed route cleanup discarded its retained generation'

run_deployment_up FAKE_VALIDATION_FOREIGN=1
[[ "$up_status" != 0 ]] || fail 'foreign validation-project container was accepted for cleanup'
assert_file_excludes "$docker_log" ' down --volumes --remove-orphans' 'foreign validation-project container reached removal'
assert_file_excludes "$docker_log" 'stop --timeout -1 provider' 'foreign validation-project container stopped the incumbent'

readonly orphan_generation="$fixture/secrets/deployments/test/bundles/generation-orphan"
mkdir "$orphan_generation"
for orphan_case in borrower inspection; do
    if [[ "$orphan_case" == borrower ]]; then
        run_deployment_up FAKE_VALIDATION_ORPHAN=1
    else
        run_deployment_up FAKE_VALIDATION_INSPECTION_STATUS=7
    fi
    [[ "$up_status" != 0 && -d "$orphan_generation" ]] ||
        fail "missing validation snapshot with $orphan_case was not retained"
    assert_file_excludes "$docker_log" 'stop --timeout -1 provider' \
        "missing validation snapshot with $orphan_case stopped the incumbent"
done
rmdir "$orphan_generation"

for stopped_record in $'running\t0\tfalse' $'exited\t137\tfalse' $'exited\t0\ttrue'; do
    run_deployment_up \
        FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
        FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
        FAKE_DOCKER_STOPPED_STATE_OUTPUT="$stopped_record"
    [[ "$up_status" != 0 ]] || fail 'unproved provider drain allowed replacement'
    if grep -F "compose -p magnet-deploy-provider-test --project-directory $fixture " "$docker_log" | grep -F ' up -d ' >/dev/null; then
        fail 'unproved provider drain allowed production runner reconciliation or replacement'
    fi
done

run_deployment_up \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
    FAKE_IMAGE_RETIRE_STATUS=7
[[ "$up_status" == 0 ]] || fail 'image-retirement failure changed successful deployment status'
assert_file_contains "$up_stdout" 'Provider deployment ready:' 'retirement failure lost successful readiness evidence'
assert_file_contains "$up_stderr" 'Provider deployment is ready' 'retirement failure claimed the deployment failed'
assert_file_contains "$up_stderr" 'packages/images/retire' 'retirement failure omitted its separate recovery command'

select_two_implementation_deployment
commit_fixture 'exercise two-implementation replacement' >/dev/null
other_runner_image_id="sha256:$(printf '3%.0s' {1..64})"
other_container_id="$(printf 'c%.0s' {1..64})"
two_runner_images="test_runner=$runner_image_id
other_runner=$other_runner_image_id"
two_running_containers="runner-e01=$runner_container_id
runner-other=$other_container_id
provider=$provider_container_id"
two_container_images="$runner_container_id=$runner_image_id
$other_container_id=$other_runner_image_id
$provider_container_id=$provider_image_id"
two_provider_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},{"implementation_ref":"other","runner_contract_id":"fixture.other-runner.v1","runner_ref":"other_runner"}],"product_id":"default"}'
run_deployment_up \
    FAKE_RUNNER_IMAGE_IDS="$two_runner_images" \
    FAKE_DOCKER_RUNNING_CONTAINERS="$two_running_containers" \
    FAKE_DOCKER_CONTAINER_IMAGES="$two_container_images" \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$two_provider_inventory" \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$two_implementation_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$two_implementation_echo_names" \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\nrunner-e01\nrunner-other\n' \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\nrunner-session-e01\nrunner-session-other\n' \
    FAKE_DOCKER_COMPOSE_CONFIG_MUTATE_PATH="$fixture/config/deployments/test/deployment.toml"
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" && \
    "$(<"$up_stdout")" == *'runners=2'* && ${#input_bundles[@]} -eq 1 && \
    -f "${input_bundles[0]}/config/deployment.toml" && \
    -f "${input_bundles[0]}/config/implementations/other.toml" && \
    -f "${input_bundles[0]}/secrets/implementations/other/batch-credentials.d/.keep" ]] ||
    fail "two-implementation replacement did not retain its complete product inputs: $(<"$up_stderr")"
assert_file_contains "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-e01 runner-other' \
    "provider replacement did not reconcile runners in product order: $(<"$docker_log")"
assert_file_contains "${input_bundles[0]}/compose.yml" \
    "$e01_runner_image_env=$runner_image_id" \
    'frozen composition omitted the exact E01 runner image'
assert_file_contains "${input_bundles[0]}/compose.yml" \
    "$other_runner_image_env=$other_runner_image_id" \
    'frozen composition omitted the exact other runner image'
e01_ps_line=$(first_file_line "$docker_log" \
    'ps -q --no-trunc --status running runner-e01')
e01_inspect_line=$(first_file_line "$docker_log" \
    "inspect --format {{.Image}} $runner_container_id")
other_ps_line=$(first_file_line "$docker_log" \
    'ps -q --no-trunc --status running runner-other')
other_inspect_line=$(first_file_line "$docker_log" \
    "inspect --format {{.Image}} $other_container_id")
provider_up_line=$(first_file_line "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never --force-recreate provider')
(( e01_ps_line < e01_inspect_line && \
    e01_inspect_line < other_ps_line && \
    other_ps_line < other_inspect_line && \
    other_inspect_line < provider_up_line )) ||
    fail 'provider replacement did not verify every runner before provider startup'
retirement_line=$(first_file_line "$docker_log" image-retirement-after-up)
(( provider_up_line < retirement_line )) || fail 'image retirement ran before provider startup completed'
assert_file_excludes "${input_bundles[0]}/config/deployment.toml" \
    'concurrent composition drift' \
    'frozen target selection changed with the live deployment document'

select_mixed_deployment
embedded_record='{"implementation_ref":"embedded_fixture"}'
mixed_provider_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},'"$embedded_record"'],"product_id":"default"}'
mixed_runner_backed_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},{"implementation_ref":"embedded_fixture","runner_contract_id":"fixture.other-runner.v1","runner_ref":"other_runner"}],"product_id":"default"}'
write_fixture models/embedded_fixture/provider/deployment.toml \
    $'implementation_ref = "embedded_fixture"\nrunner_ref = "other_runner"\n'
commit_fixture 'make only the host embedded fixture runner-backed' >/dev/null
run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory"
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'contract inventory does not match'* ]] ||
    fail 'host-only runner requirement was not rejected by product inventory reconciliation'
assert_file_excludes "$docker_log" ' run --name ' \
    'contract-inventory mismatch reached provider startup validation'

cp -- "$source_root/models/embedded_fixture/provider/deployment.toml" \
    "$fixture/models/embedded_fixture/provider/deployment.toml"
commit_fixture 'make the host embedded fixture runnerless again' >/dev/null
run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_runner_backed_inventory"
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'contract inventory does not match'* ]] ||
    fail 'installed-product-only runner requirement was not rejected by host inventory reconciliation'

run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names" \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\nrunner-e01\nrunner-embedded_fixture\n'
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'invented runner-embedded_fixture service'* ]] ||
    fail 'mixed deployment accepted an invented runnerless service'
assert_file_excludes "$docker_log" ' run --name ' \
    'invented runnerless service reached provider startup validation'

run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names" \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\nrunner-session-e01\nrunner-session-embedded_fixture\n'
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'invented runner-session-embedded_fixture volume'* ]] ||
    fail 'mixed deployment accepted an invented runnerless volume'
assert_file_excludes "$docker_log" ' run --name ' \
    'invented runnerless volume reached provider startup validation'

run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" && \
    "$(<"$up_stdout")" == *'runners=1'* && ${#input_bundles[@]} -eq 1 && \
    -f "${input_bundles[0]}/config/implementations/embedded_fixture.toml" && \
    -d "${input_bundles[0]}/secrets/implementations/embedded_fixture" ]] ||
    fail "mixed replacement did not retain runnerless provider inputs: $(<"$up_stderr")"
assert_file_contains "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-e01' \
    'mixed replacement did not reconcile its one declared runner'
assert_file_excludes "$docker_log" \
    'runner-embedded_fixture' \
    'mixed replacement reconciled its runnerless implementation'
assert_file_excludes "${input_bundles[0]}/compose.yml" \
    'EMBEDDED_FIXTURE_RUNNER_IMAGE_REF' \
    'mixed frozen composition invented a runner image input'

select_runnerless_deployment
: > "$work/runnerless-runner-check.log"
FAKE_RUNNER_CHECK_LOG="$work/runnerless-runner-check.log" \
    "$fixture/scripts/check-product-runner-inputs.sh" --product runnerless_fixture
[[ ! -s "$work/runnerless-runner-check.log" ]] ||
    fail 'product runner-input check invoked a runner for a runnerless implementation'
commit_fixture 'exercise provider-only replacement' >/dev/null
# A newly declared product is admitted by its manifest, not a code-maintained
# list of products. Deliberately withhold the wheelhouse after admission so the
# check can prove no source capture or Docker effect began.
run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=runnerless_fixture \
    WHEELHOUSE_INPUT_ORIGIN=undefined WHEELHOUSE_INPUT=''
[[ "$build_status" == 2 && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'WHEELHOUSE must be set on the make command line'* ]] ||
    fail 'declared runnerless product was rejected before ordinary build input admission'
runnerless_provider_inventory='{"implementations":['"$embedded_record"'],"product_id":"runnerless_fixture"}'
run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$runnerless_provider_inventory" \
    FAKE_RUNNER_IMAGE_IDS='' \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nIMAGE_PLATFORM true\n' \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$embedded_binding_env $embedded_secret_env" \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\n' \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\n' \
    FAKE_DOCKER_RUNNING_CONTAINERS="provider=$provider_container_id" \
    FAKE_DOCKER_CONTAINER_IMAGES="$provider_container_id=$provider_image_id" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" && \
    "$(<"$up_stdout")" == *'runners=0'* && ${#input_bundles[@]} -eq 1 && \
    -f "${input_bundles[0]}/config/implementations/embedded_fixture.toml" && \
    -d "${input_bundles[0]}/secrets/implementations/embedded_fixture" ]] ||
    fail "provider-only replacement did not reach healthy startup: $(<"$up_stderr")"
assert_file_excludes "$docker_log" 'models/test_runner/runner' \
    'provider-only replacement inspected runner Compose inputs'
assert_file_excludes "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-' \
    'provider-only replacement attempted runner reconciliation'
assert_file_contains "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never --force-recreate provider' \
    'provider-only replacement did not reach provider startup'
select_two_implementation_deployment
cp -- "$source_root/scripts/resolve-image-identity.sh" \
    "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
commit_fixture 'restore two-implementation deployment and image identity resolver' >/dev/null

readonly runner_runtime_stdout="$work/runner-runtime.stdout"
readonly runner_runtime_stderr="$work/runner-runtime.stderr"

run_runner_runtime() {
    local proof_action=runner-check
    if [[ "${1:-}" == runner-memory-check ]]; then
        proof_action=$1
        shift
    fi
    : > "$docker_log"
    : > "$runner_check_log"
    : > "$runner_runtime_stdout"
    : > "$runner_runtime_stderr"
    set +e
    env \
        PATH="$test_tools:$PATH" \
        XDG_RUNTIME_DIR="$work/runtime" \
        IMAGE_PLATFORM=linux/amd64 \
        RUNNER_INPUT=test_runner \
        RUNNER_INPUT_ORIGIN='command line' \
        TARGET_INPUT=cpu \
        TARGET_INPUT_ORIGIN='command line' \
        GPU_DEVICE_INPUT_ORIGIN=undefined \
        DEPLOYMENT_INPUT_ORIGIN=undefined \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_BUILD_RETIRE_LOG="$build_retire_log" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$cpu_id" \
        FAKE_DOCKER_IMAGE_REVISION="$revision" \
        FAKE_DOCKER_RUNNER_REF=test_runner \
        FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.test-runner.v1 \
        FAKE_DOCKER_RUNNER_TARGET=cpu \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_OUTPUT=$'services:\n  runner: {}\n' \
        FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider-check\nrunner\n' \
        FAKE_RUNNER_CHECK_LOG="$runner_check_log" \
        "$@" \
        "$fixture/scripts/provider-deployment.sh" "$proof_action" \
        > "$runner_runtime_stdout" 2> "$runner_runtime_stderr"
    runner_runtime_status=$?
    set -e
}

for outcome in success lost-volume lost-probe probe-failed; do
    rm -f "$work/runner-proof-state.json"
    lost=0
    [[ "$outcome" != lost-volume ]] || lost=1
    lost_probe=0
    [[ "$outcome" != lost-probe ]] || lost_probe=1
    failed_probe=0
    [[ "$outcome" != probe-failed ]] || failed_probe=1
    run_runner_runtime \
        FAKE_RUNNER_PROOF_MODE=1 \
        FAKE_RUNNER_PROOF_ENGINE="$source_root/repository_checks/fixtures/runner-proof-engine.py" \
        FAKE_RUNNER_PROOF_STATE="$work/runner-proof-state.json" \
        FAKE_RUNNER_PROOF_LOST_VOLUME="$lost" \
        FAKE_RUNNER_PROOF_LOST_PROBE="$lost_probe" \
        FAKE_RUNNER_PROOF_FAILED_PROBE="$failed_probe"
    if [[ "$outcome" == success ]]; then
        [[ "$runner_runtime_status" == 0 ]] || { cat "$runner_runtime_stderr" >&2; fail 'runner proof replacement did not complete'; }
        assert_file_contains "$runner_runtime_stdout" 'Runner composition proved:' 'runner proof replacement lost its result'
        assert_file_contains "$docker_log" 'volume rm ' 'runner proof did not remove its exact volume'
        assert_file_excludes "$docker_log" 'down --volumes' 'runner proof used broad Compose cleanup'
    elif [[ "$outcome" == probe-failed ]]; then
        [[ "$runner_runtime_status" == 17 ]] || fail 'runner proof lost the probe exit status'
        assert_file_contains "$runner_runtime_stderr" 'probe exited with status 17' 'runner proof hid the probe failure'
        assert_file_excludes "$docker_log" 'rm --force ' 'failed probe evidence was removed'
        assert_file_excludes "$docker_log" 'volume rm ' 'failed probe volume was removed'
        python3 - "$work/runner-proof-state.json" <<'PY'
import json, sys
state = json.load(open(sys.argv[1]))
assert state.get('volume') and set(state['containers']) == {'a' * 64, 'b' * 64}
PY
    else
        [[ "$runner_runtime_status" != 0 ]] || fail 'runner proof accepted a lost volume creation reply'
        assert_file_contains "$runner_runtime_stderr" 'creation outcome is uncertain' 'lost creation reply was not reported'
        assert_file_excludes "$docker_log" 'volume rm ' 'lost creation reply led to volume removal'
        assert_file_excludes "$docker_log" 'rm --force ' 'lost creation reply led to container removal'
        python3 - "$work/runner-proof-state.json" "$outcome" <<'PY'
import json, sys
state = json.load(open(sys.argv[1]))
assert state.get('volume'), 'uncertain volume was not retained'
if sys.argv[2] == 'lost-probe':
    assert set(state['containers']) == {'a' * 64, 'b' * 64}, 'uncertain probe or runner was not retained'
    assert state['containers']['a' * 64]['labels']['com.docker.compose.service'] == 'runner'
    assert state['containers']['b' * 64]['labels']['com.docker.compose.service'] == 'provider-check'
PY
    fi
done

rm -f "$work/runner-proof-state.json" "$work/runner-proof-held"
: > "$docker_log"
env PATH="$test_tools:$PATH" XDG_RUNTIME_DIR="$work/runtime" IMAGE_PLATFORM=linux/amd64 \
    RUNNER_INPUT=test_runner RUNNER_INPUT_ORIGIN='command line' \
    TARGET_INPUT=cpu TARGET_INPUT_ORIGIN='command line' GPU_DEVICE_INPUT_ORIGIN=undefined \
    DEPLOYMENT_INPUT_ORIGIN=undefined FAKE_DOCKER_LOG="$docker_log" \
    FAKE_DOCKER_IMAGE_INPUT_ID="$cpu_id" FAKE_DOCKER_IMAGE_REVISION="$revision" \
    FAKE_DOCKER_RUNNER_REF=test_runner FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.test-runner.v1 \
    FAKE_DOCKER_RUNNER_TARGET=cpu FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_OUTPUT=$'services:\n  runner: {}\n' \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider-check\nrunner\n' \
    FAKE_RUNNER_CHECK_LOG="$runner_check_log" FAKE_RUNNER_PROOF_MODE=1 \
    FAKE_RUNNER_PROOF_ENGINE="$source_root/repository_checks/fixtures/runner-proof-engine.py" \
    FAKE_RUNNER_PROOF_STATE="$work/runner-proof-state.json" \
    FAKE_RUNNER_PROOF_HOLD_VOLUME="$work/runner-proof-held" \
    "$fixture/scripts/provider-deployment.sh" runner-check > "$runner_runtime_stdout" 2> "$runner_runtime_stderr" &
proof_pid=$!
for ((attempt=0; attempt<200; attempt++)); do
    [[ ! -e "$work/runner-proof-held" ]] || break
    sleep 0.05
done
if [[ ! -e "$work/runner-proof-held" ]]; then
    kill "$proof_pid" 2>/dev/null || :
    wait "$proof_pid" 2>/dev/null || :
    fail 'runner proof cancellation fixture did not reach volume creation'
fi
kill -TERM "$proof_pid"
status=0
wait "$proof_pid" || status=$?
[[ "$status" == 143 ]] || fail 'runner proof did not preserve the termination status'
grep -Fq 'its Docker effect remains uncertain' "$runner_runtime_stderr" || {
    cat "$runner_runtime_stderr" >&2
    fail 'runner proof cancellation hid client uncertainty'
}
if kill -0 "$(<"$work/runner-proof-held")" 2>/dev/null; then
    fail 'runner proof cancellation returned while its client still ran'
fi
assert_file_contains "$docker_log" 'volume create' 'runner proof cancellation did not reach volume creation'
assert_file_excludes "$docker_log" 'volume rm ' 'runner proof cancellation removed an uncertain volume'
python3 - "$work/runner-proof-state.json" <<'PY'
import json, sys
assert json.load(open(sys.argv[1])).get('volume'), 'cancelled volume was not retained'
PY

# Bootstrap proof exercises host orchestration with an authored engine and
# fixtures. Actual CONNECT, TLS and child behavior are qualified elsewhere.
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/provider-deployment.toml" \
    "$fixture/products/default/provider-deployment.toml"
cp -- "$source_root/repository_checks/fixtures/fake-image-identity-resolver.sh" \
    "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
write_fixture products/default/deployment.toml.example \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations.e01]\ntarget = "cpu"\n'
write_fixture compose/provider-check.yml $'services:\n  fixture: {}\n'
write_fixture products/default/provider/proof/provider-check.compose.yml $'services: {}\n'
commit_fixture 'add provider proof host fixtures' >/dev/null

run_provider_bootstrap() {
    : > "$docker_log"
    rm -f "$work/proof-count" "$work/proof-project" "$work/route-project" "$work/proof-route-started" "$work/proof-fixture-started"
    run_named_deployment_action provider-check "$work/proof.stdout" "$work/proof.stderr" \
        DEPLOYMENT_INPUT_ORIGIN=undefined DEPLOYMENT_INPUT='' \
        RUNNER_INPUT_ORIGIN=undefined TARGET_INPUT_ORIGIN=undefined \
        FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
        FAKE_ROUTE_CHECKOUT="$fixture" \
        FAKE_RUNNER_IMAGE_IDS="$singleton_runner_images" \
        FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$provider_contract_inventory" \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$provider_echo_names" \
        FAKE_DOCKER_RUNNING_CONTAINERS="$singleton_running_containers" \
        FAKE_DOCKER_CONTAINER_IMAGES="$singleton_container_images" \
        FAKE_PROOF_MODE=1 FAKE_PROOF_COUNT_PATH="$work/proof-count" \
        FAKE_PROOF_PROJECT_PATH="$work/proof-project" FAKE_VOLUME_SELECTED_PATH="$work/route-project" \
        FAKE_PROOF_ROUTE_STARTED_PATH="$work/proof-route-started" \
        FAKE_PROOF_FIXTURE_STARTED_PATH="$work/proof-fixture-started" \
        FAKE_RUNNER_CHECK_LOG="$runner_check_log" "$@"
    proof_status=$deployment_action_status
}

run_provider_bootstrap FAKE_ACL_SET_STATUS=23
[[ "$proof_status" != 0 ]] || fail 'provider proof accepted an ACL setup failure'
assert_file_contains "$work/proof.stderr" 'default ACLs could not be removed' \
    'provider proof lost the ACL setup failure'
assert_file_excludes "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture' \
    'provider proof started the fixture after ACL setup failed'

for fault in network helper identity volume volume-inspect changed-volume foreign-container duplicate-container; do
    case "$fault" in
        network) run_provider_bootstrap FAKE_PROOF_NETWORK_INTERNAL=false ;;
        helper) run_provider_bootstrap FAKE_PROOF_HELPER_STATUS=7 ;;
        identity) run_provider_bootstrap FAKE_PROOF_FIXTURE_CHANGE=1 ;;
        volume) run_provider_bootstrap FAKE_FOREIGN_VOLUME_MODE=proof ;;
        volume-inspect) run_provider_bootstrap FAKE_FOREIGN_VOLUME_MODE=proof-inspect-fail ;;
        changed-volume) run_provider_bootstrap FAKE_FOREIGN_VOLUME_MODE=proof-after-start FAKE_PROOF_FIXTURE_CHANGE_AFTER_ROUTE=1 ;;
        foreign-container) run_provider_bootstrap FAKE_PROOF_FOREIGN_CONTAINER=1 FAKE_PROOF_FIXTURE_CHANGE=1 ;;
        duplicate-container) run_provider_bootstrap FAKE_PROOF_DUPLICATE_CONTAINER=1 FAKE_PROOF_FIXTURE_CHANGE=1 ;;
    esac
    [[ "$proof_status" != 0 ]] || fail "provider proof accepted $fault bootstrap failure"
    [[ "$(<"$docker_log")" == *'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture'* ]] ||
        fail "provider proof did not reach fixture bootstrap for $fault: $(<"$work/proof.stderr")"
    assert_file_contains "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture' \
        "provider proof did not start the fixture before $fault refusal"
    assert_file_excludes "$docker_log" 'up -d --no-recreate --no-build --pull never' \
        "provider proof started remaining services after $fault failure"
    if [[ "$fault" != network ]]; then
        assert_file_contains "$docker_log" 'network inspect' \
            "provider proof did not inspect its internal network before $fault refusal"
    fi
    case "$fault" in
        network) assert_file_contains "$work/proof.stderr" 'internal project receipt' 'proof network test did not reach receipt validation' ;;
        helper) assert_file_contains "$work/proof.stderr" 'fixture route could not be rendered' 'proof helper test did not reach route rendering' ;;
        identity) assert_file_contains "$work/proof.stderr" 'fixture identity or observed address changed' 'proof identity test did not reach the second observation' ;;
        volume) assert_file_contains "$work/proof.stderr" 'ownership does not match this deployment' 'proof volume test did not reach ownership validation' ;;
        volume-inspect) assert_file_contains "$work/proof.stderr" 'Docker could not confirm its ownership' 'proof volume test did not reach failed inspection' ;;
        changed-volume)
            assert_file_contains "$docker_log" 'up -d --wait --wait-timeout 120 --no-recreate --no-build --pull never api' \
                'changed proof volume was tested before route startup'
            assert_file_contains "$work/proof.stderr" 'ownership does not match this deployment' 'changed proof volume did not reach cleanup ownership validation'
            ;;
    esac
    if [[ "$fault" == volume || "$fault" == volume-inspect || "$fault" == changed-volume ]]; then
        assert_file_excludes "$docker_log" 'compose-route.yml down --timeout 0 --volumes --remove-orphans' \
            'proof cleanup used the route-bearing snapshot after refusing a foreign volume'
    fi
    if [[ "$fault" == foreign-container || "$fault" == duplicate-container ]]; then
        fixture_start_line=$(first_file_line "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture')
        if awk -v start="$fixture_start_line" 'NR > start && / (kill|down) / {found=1} END {exit !found}' "$docker_log"; then
            fail 'foreign proof container reached kill or down during cleanup'
        fi
        assert_file_contains "$work/proof.stderr" 'unconfirmed container ownership; preserving it and fixture' \
            "$fault did not retain its fixture"
    fi
    if [[ "$fault" == network || "$fault" == helper || "$fault" == identity ]]; then
        fixture_start_line=$(first_file_line "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture')
        if ! awk -v start="$fixture_start_line" 'NR > start && / down --timeout 0 --volumes --remove-orphans/ {found=1} END {exit !found}' "$docker_log"; then
            fail "owned proof fixture did not reach confirmed cleanup after $fault refusal"
        fi
    fi
done

run_provider_bootstrap FAKE_DOCKER_DOWN_STATUS=7
[[ "$proof_status" != 0 ]] || fail 'provider proof accepted uncertain project cleanup'
assert_file_contains "$work/proof.stderr" 'preserving private fixture' \
    'uncertain proof cleanup did not retain its fixture'

select_two_implementation_deployment
cp -- "$source_root/scripts/resolve-image-identity.sh" "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
revision=$(commit_fixture 'restore product after provider proof host fixtures')

# Dirty and remove selected worktree files after capturing the revision. The
# materialized context must still come exclusively from that Git snapshot.
write_fixture models/test_runner/runner/common.py $'DIRTY=1\n'
chmod 0755 "$fixture/models/test_runner/runner/common.py"
rm "$fixture/models/test_runner/runner/targets/cpu/requirements.lock"
mkdir "$work/context"
captured_cpu_id="$(
    "$fixture/scripts/image-build-inputs.sh" materialize runner "$revision" \
        linux/amd64 test_runner cpu "$work/context"
)"
[[ "$captured_cpu_id" == "$cpu_id" ]] ||
    fail 'runner ID and materialized context disagree'
printf '%s\n' \
    models/test_runner/magnet_runner_contracts/runner_test_runner/identity.py \
    models/test_runner/runner/Dockerfile.runner \
    models/test_runner/runner/build-requirements.lock \
    models/test_runner/runner/common.py \
    models/test_runner/runner/targets/cpu/requirements.lock \
    provider-core-native-install.lock \
    provider-core-release.json \
    scripts/provider-wheel-report.py \
    scripts/runner-wheel-report.py \
    scripts/stage-wheels.py \
    shared/protocol.py \
    wheelhouse-tool-release.json > "$work/expected-paths"
find "$work/context" -mindepth 1 ! -type d -printf '%P\n' | LC_ALL=C sort \
    > "$work/actual-paths"
diff -u "$work/expected-paths" "$work/actual-paths" ||
    fail 'runner context did not contain exactly the selected target inputs'
git -C "$fixture" cat-file blob \
    "$revision:models/test_runner/runner/common.py" > "$work/expected-common"
git -C "$fixture" cat-file blob \
    "$revision:models/test_runner/runner/targets/cpu/requirements.lock" \
    > "$work/expected-lock"
[[ "$(stat -c '%a' "$work/context/models/test_runner/runner/common.py")" == 644 ]] && \
    cmp --silent "$work/expected-common" \
        "$work/context/models/test_runner/runner/common.py" && \
    cmp --silent "$work/expected-lock" \
        "$work/context/models/test_runner/runner/targets/cpu/requirements.lock" ||
    fail 'runner context did not preserve the captured Git bytes and mode'
git -C "$fixture" restore -- \
    models/test_runner/runner/build-requirements.lock \
    models/test_runner/runner/common.py \
    models/test_runner/runner/targets/cpu/requirements.lock

write_fixture unrelated.txt $'two\n'
revision=$(commit_fixture unrelated)
provider_after_unrelated=$(input_id "$revision" provider)
cpu_after_unrelated=$(input_id "$revision" runner test_runner cpu)
[[ "$provider_after_unrelated" == "$two_provider_id" && \
    "$cpu_after_unrelated" == "$cpu_id" ]] || fail \
    'unrelated revision change altered a component input ID'

write_fixture models/e_01_jvae_nmrexp/provider/binding.py $'BINDING=2\n'
revision=$(commit_fixture selected-binding)
[[ "$(input_id "$revision" provider)" != "$two_provider_id" ]] ||
    fail 'a selected binding change did not alter provider inputs'
write_fixture models/e_01_jvae_nmrexp/provider/binding.py $'BINDING=1\n'
revision=$(commit_fixture restore-binding)
[[ "$(input_id "$revision" provider)" == "$two_provider_id" ]] ||
    fail 'restoring a selected binding did not restore provider inputs'

rm "$fixture/models/other/provider/image-inputs.txt"
revision=$(commit_fixture 'remove selected binding manifest')
if input_id "$revision" provider >/dev/null 2>&1; then
    fail 'provider inputs accepted a selected implementation without a manifest'
fi
write_fixture models/other/provider/image-inputs.txt \
    $'models/other/provider/binding.py\nmodels/other/pyproject.toml\n'
revision=$(commit_fixture 'restore selected binding manifest')

write_fixture shared/protocol.py $'PROTOCOL=2\n'
revision=$(commit_fixture shared)
changed_cpu_id=$(input_id "$revision" runner test_runner cpu)
changed_cuda_id=$(input_id "$revision" runner test_runner cuda)
[[ "$(input_id "$revision" provider)" != "$provider_id" && \
    "$changed_cpu_id" != "$cpu_id" && "$changed_cuda_id" != "$cuda_id" ]] ||
    fail 'shared input change did not alter every owning component ID'

write_fixture models/test_runner/runner/targets/cpu/requirements.lock $'cpu==2 \\\n    --hash=sha256:'"${core_digest%% *}"$'\n'
revision=$(commit_fixture cpu-lock)
cpu_after_lock_id=$(input_id "$revision" runner test_runner cpu)
[[ "$cpu_after_lock_id" != "$changed_cpu_id" && \
    "$(input_id "$revision" runner test_runner cuda)" == "$changed_cuda_id" ]] ||
    fail 'one target lock altered the wrong runner input identity'

chmod 0755 "$fixture/models/test_runner/runner/targets/cpu/requirements.lock"
revision=$(commit_fixture executable-target-lock)
if input_id "$revision" runner test_runner cpu >/dev/null 2>&1; then
    fail 'executable runner target lock was accepted'
fi
chmod 0644 "$fixture/models/test_runner/runner/targets/cpu/requirements.lock"
revision=$(commit_fixture regular-target-lock)
[[ "$(input_id "$revision" runner test_runner cpu)" == "$cpu_after_lock_id" ]] ||
    fail 'restoring the runner target lock mode did not restore its identity'

chmod 0755 "$fixture/models/test_runner/runner/common.py"
revision=$(commit_fixture executable-mode)
[[ "$(input_id "$revision" runner test_runner cpu)" != "$cpu_after_lock_id" ]] ||
    fail 'Git executable intent did not affect runner input identity'
mkdir "$work/executable-context"
"$fixture/scripts/image-build-inputs.sh" materialize runner "$revision" \
    linux/amd64 test_runner cpu "$work/executable-context" >/dev/null
[[ "$(stat -c '%a' "$work/executable-context/models/test_runner/runner/common.py")" == 755 ]] ||
    fail 'runner context did not preserve executable Git intent'
[[ "$(
    "$fixture/scripts/image-build-inputs.sh" id runner "$revision" \
        linux/arm64 test_runner cpu
)" != "$(input_id "$revision" runner test_runner cpu)" ]] ||
    fail 'platform did not affect runner input identity'

write_fixture models/test_runner/runner/image-inputs.txt \
    $'models/test_runner/runner/Dockerfile.runner\nmodels/test_runner/runner/build-requirements.lock\nmodels/test_runner/runner/common.py\nmodels/test_runner/runner/targets/\nshared/protocol.py\n'
revision=$(commit_fixture target-tree)
if input_id "$revision" runner test_runner cpu >/dev/null 2>&1; then
    fail 'runner common manifest admitted the target tree'
fi

write_fixture containers/provider/image-inputs.txt \
    $'containers/provider/Dockerfile\nprovider/\nprovider/process.py\nshared/protocol.py\n'
revision=$(commit_fixture overlapping-inputs)
if input_id "$revision" provider >/dev/null 2>&1; then
    fail 'provider manifest admitted a path already selected by a tree'
fi

rm "$fixture/containers/provider/image-inputs.txt"
ln -s provider/ "$fixture/containers/provider/image-inputs.txt"
revision=$(commit_fixture symlink-manifest)
if input_id "$revision" provider >/dev/null 2>&1; then
    fail 'symlinked image input manifest was accepted'
fi

printf '%s\n' \
    'image build input identities, contexts, and deployment preview are coherent'
#!/bin/sh\nexit 0\n'
chmod 0755 "$fixture/models/other_runner/runner/check-inputs.sh"

git -C "$fixture" init --quiet --object-format=sha1 --template="$git_template"
git -C "$fixture" config user.name 'Image Input Check'
git -C "$fixture" config user.email 'image-input-check@example.invalid'
git -C "$fixture" config core.filemode true

commit_fixture() {
    git -C "$fixture" add --all
    git -C "$fixture" commit --quiet -m "$1"
    git -C "$fixture" rev-parse --verify HEAD
}

input_id() {
    local revision=$1 role=$2
    shift 2
    "$fixture/scripts/image-build-inputs.sh" id "$role" "$revision" \
        linux/amd64 "$@"
}

revision=$(commit_fixture initial)
provider_id=$(input_id "$revision" provider)
cpu_id=$(input_id "$revision" runner test_runner cpu)
cuda_id=$(input_id "$revision" runner test_runner cuda)
mkdir "$work/provider-initial"
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 "$work/provider-initial" >/dev/null
assert_context_paths "$work/provider-initial" \
    'provider context did not contain exactly its selected product closure' \
    containers/provider/Dockerfile \
    models/e_01_jvae_nmrexp/provider/binding.py \
    models/e_01_jvae_nmrexp/provider/deployment.toml \
    models/e_01_jvae_nmrexp/pyproject.toml \
    products/default/provider-deployment.toml \
    products/default/provider/product.py \
    products/default/provider/pyproject.toml \
    provider-core-install.lock \
    provider-core-release.json \
    provider/process.py \
    pyproject.toml \
    requirements.lock \
    scripts/provider-wheel-report.py \
    scripts/stage-wheels.py \
    shared/protocol.py \
    wheelhouse-tool-release.json
cp "$work/actual-paths" "$work/provider-singleton-paths"
mkdir "$work/provider-stream"
"$fixture/scripts/image-build-inputs.sh" materialize-stream provider "$revision" \
    linux/amd64 default "$work/provider-stream" "$work/provider-sources.json" >/dev/null
printf 'changed after Git capture\n' > "$work/provider-stream/provider/process.py"
python3 -I - "$work/provider-sources.json" "$work/provider-stream/provider/process.py" <<'PY'
import hashlib, json, pathlib, sys
entries = json.loads(pathlib.Path(sys.argv[1]).read_text())
entry = next(item for item in entries if item['destination'] == 'source/provider/process.py')
assert entry['sha256'] == hashlib.sha256(b'PROVIDER=1\n').hexdigest()
assert entry['sha256'] != hashlib.sha256(pathlib.Path(sys.argv[2]).read_bytes()).hexdigest()
assert entry['executable'] is False
PY

# The second real product must change only its selected closure, not the
# default identity. Capture actual lightweight G01 declarations/packages;
# inference and artifact canaries must remain outside the builder context.
mkdir -p "$fixture/products/g01_local" "$fixture/models/g_01_nmr_forward/provider" \
    "$fixture/models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward"
cp -a -- "$source_root/products/g01_local/." "$fixture/products/g01_local/"
cp -a -- "$source_root/models/g_01_nmr_forward/magnet_runner_contracts" \
    "$fixture/models/g_01_nmr_forward/"
cp -a -- "$source_root/models/g_01_nmr_forward/provider/magnet_provider_bindings" \
    "$fixture/models/g_01_nmr_forward/provider/"
for file in deployment.toml image-inputs.txt; do
    cp -- "$source_root/models/g_01_nmr_forward/provider/$file" \
        "$fixture/models/g_01_nmr_forward/provider/$file"
done
cp -- "$source_root/models/g_01_nmr_forward/pyproject.toml" \
    "$fixture/models/g_01_nmr_forward/pyproject.toml"
cp -- "$source_root/models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/client_input.py" \
    "$fixture/models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/"
solvent_resource=magnet/datasets/nmrexp/jslots=8__maxbad=1000__trace=0__v1/20260205-195935/solvent_vocab.json
mkdir -p "$fixture/models/g_01_nmr_forward/${solvent_resource%/*}"
cp -- "$source_root/models/g_01_nmr_forward/$solvent_resource" \
    "$fixture/models/g_01_nmr_forward/$solvent_resource"
write_fixture models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/inference_canary.py $'NOT_PROVIDER_INPUT=1\n'
write_fixture models/g_01_nmr_forward/runner/release/checkpoint_canary.pt $'NOT_PROVIDER_INPUT\n'
revision=$(commit_fixture 'add independent G01 local product')
[[ "$(input_id "$revision" provider)" == "$provider_id" && \
    "$(input_id "$revision" provider default)" == "$provider_id" ]] ||
    fail 'adding or explicitly selecting G01 changed the default provider input identity'
g01_provider_id=$(input_id "$revision" provider g01_local)
[[ "$g01_provider_id" != "$provider_id" ]] || fail 'G01 selection reused the default provider identity'
mkdir "$work/provider-explicit-default" "$work/provider-g01"
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 default "$work/provider-explicit-default" >/dev/null
diff -qr "$work/provider-initial" "$work/provider-explicit-default" ||
    fail 'explicit default selection changed the captured files or bytes'
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 g01_local "$work/provider-g01" >/dev/null
assert_context_paths "$work/provider-g01" 'G01 provider context differs from its lightweight installed closure' \
    containers/provider/Dockerfile \
    models/g_01_nmr_forward/magnet/datasets/nmrexp/jslots=8__maxbad=1000__trace=0__v1/20260205-195935/solvent_vocab.json \
    models/g_01_nmr_forward/magnet/stairway/g_01_nmr_forward/client_input.py \
    models/g_01_nmr_forward/magnet_runner_contracts/runner_g_01_nmr_forward/identity.py \
    models/g_01_nmr_forward/magnet_runner_contracts/runner_g_01_nmr_forward/session.py \
    models/g_01_nmr_forward/provider/deployment.toml \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/about/hello.md \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/analysis_failure_policy.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/analysis_failure_policy.toml \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/binding.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/binding_config_v2.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/identity.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/processor.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/prompts/interpreter.md \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/provider_input.py \
    models/g_01_nmr_forward/provider/magnet_provider_bindings/g_01_nmr_forward/runner.py \
    models/g_01_nmr_forward/pyproject.toml \
    products/g01_local/provider-deployment.toml \
    products/g01_local/provider/magnet_provider_products/g01_local/__init__.py \
    products/g01_local/provider/magnet_provider_products/g01_local/command.py \
    products/g01_local/provider/pyproject.toml \
    provider-core-install.lock \
    provider-core-release.json \
    provider/process.py \
    pyproject.toml \
    requirements.lock \
    scripts/provider-wheel-report.py \
    scripts/stage-wheels.py \
    shared/protocol.py \
    wheelhouse-tool-release.json
# Combined selection reuses the existing fixture E01 authority and adds only
# the real lightweight E02/G01 packages. It must not broaden sibling captures.
mkdir -p "$fixture/products/proart" "$fixture/models/e_02_ch_nmrexp/provider" \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp"
cp -a -- "$source_root/products/proart/." "$fixture/products/proart/"
cp -a -- "$source_root/models/e_02_ch_nmrexp/magnet_runner_contracts" \
    "$fixture/models/e_02_ch_nmrexp/"
cp -a -- "$source_root/models/e_02_ch_nmrexp/provider/magnet_provider_bindings" \
    "$fixture/models/e_02_ch_nmrexp/provider/"
cp -a -- "$source_root/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input" \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/"
for file in deployment.toml image-inputs.txt; do
    cp -- "$source_root/models/e_02_ch_nmrexp/provider/$file" \
        "$fixture/models/e_02_ch_nmrexp/provider/$file"
done
cp -- "$source_root/models/e_02_ch_nmrexp/pyproject.toml" \
    "$fixture/models/e_02_ch_nmrexp/pyproject.toml"
write_fixture models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/inference_canary.py $'NOT_PROVIDER_INPUT=1\n'
write_fixture models/e_02_ch_nmrexp/runner/release/checkpoint_canary.pt $'NOT_PROVIDER_INPUT\n'
revision=$(commit_fixture 'add combined ProArt selection')
proart_provider_id=$(input_id "$revision" provider proart)
[[ "$proart_provider_id" =~ ^sha256:[0-9a-f]{64}$ && \
    "$proart_provider_id" != "$provider_id" && "$proart_provider_id" != "$g01_provider_id" && \
    "$(input_id "$revision" provider)" == "$provider_id" && \
    "$(input_id "$revision" provider default)" == "$provider_id" && \
    "$(input_id "$revision" provider g01_local)" == "$g01_provider_id" ]] ||
    fail 'combined selection changed sibling input identities or reused one'
mkdir "$work/provider-proart"
"$fixture/scripts/image-build-inputs.sh" materialize provider "$revision" \
    linux/amd64 proart "$work/provider-proart" >/dev/null
# Prior assertions established both sibling contexts. Reuse only their shared
# implementation/core leaves, excluding each sibling product package.
{
    sed '/^products\//d' "$work/provider-singleton-paths"
    sed '/^products\//d' "$work/actual-paths"
    printf '%s\n' \
        models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py \
        models/e_02_ch_nmrexp/magnet_runner_contracts/runner_e_02_ch_nmrexp/identity.py \
        models/e_02_ch_nmrexp/magnet_runner_contracts/runner_e_02_ch_nmrexp/session.py \
        models/e_02_ch_nmrexp/provider/deployment.toml \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/__init__.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/about/hello.md \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/analysis_failure_policy.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/analysis_failure_policy.toml \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/binding.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/binding_config_v2.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/binding_policy.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/generation_backend.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/identity.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/processor.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/prompts/interpreter.md \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/provider_input.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/runner.py \
        models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/unix_runner_backend.py \
        models/e_02_ch_nmrexp/pyproject.toml \
        products/proart/provider-deployment.toml \
        products/proart/provider/magnet_provider_products/proart/__init__.py \
        products/proart/provider/magnet_provider_products/proart/command.py \
        products/proart/provider/pyproject.toml
} | LC_ALL=C sort -u > "$work/proart-expected-paths"
list_context_paths "$work/provider-proart" "$work/proart-actual-paths"
diff -u "$work/proart-expected-paths" "$work/proart-actual-paths" ||
    fail 'ProArt capture differs from the closed three-binding source set'
printf '\n# combined selected drift\n' >> \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py"
revision=$(commit_fixture 'change combined-only E02 input')
[[ "$(input_id "$revision" provider proart)" != "$proart_provider_id" && \
    "$(input_id "$revision" provider)" == "$provider_id" && \
    "$(input_id "$revision" provider g01_local)" == "$g01_provider_id" ]] ||
    fail 'selected E02 drift missed ProArt or altered a sibling identity'
cp -- "$source_root/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py" \
    "$fixture/models/e_02_ch_nmrexp/magnet/stairway/e_02_ch_nmrexp/client_input/__init__.py"
revision=$(commit_fixture 'restore combined-only E02 input')
[[ "$(input_id "$revision" provider proart)" == "$proart_provider_id" ]] ||
    fail 'restoring selected E02 bytes did not restore ProArt identity'
for product in '' '../default' 'missing_product' 'bad__key'; do
    if input_id "$revision" provider "$product" > /dev/null 2> "$work/product-rejection"; then
        fail 'malformed or unavailable committed product declaration was accepted'
    fi
done
printf '\n# unselected fixture drift\n' >> \
    "$fixture/models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py"
revision=$(commit_fixture 'change unselected embedded fixture binding')
[[ "$(input_id "$revision" provider)" == "$provider_id" ]] ||
    fail 'the unselected embedded fixture altered default provider inputs'
cp -- "$source_root/models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py" \
    "$fixture/models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py"
revision=$(commit_fixture 'restore unselected embedded fixture binding')
provider_contract_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"}],"product_id":"default"}'
for identity in "$provider_id" "$cpu_id" "$cuda_id"; do
    [[ "$identity" =~ ^sha256:[0-9a-f]{64}$ ]] ||
        fail 'image input identity is malformed'
done
[[ "$cpu_id" != "$cuda_id" ]] || fail 'runner target did not affect image input ID'

provider_reference="$(
    "$fixture/scripts/local-image-reference.sh" provider "$provider_id"
)"
runner_reference="$(
    "$fixture/scripts/local-image-reference.sh" runner "$cpu_id" \
        test_runner cpu
)"
cuda_reference="$(
    "$fixture/scripts/local-image-reference.sh" runner "$cuda_id" \
        test_runner cuda
)"
readonly docker_log="$work/provider-build.docker.log"
readonly build_stdout="$work/provider-build.stdout"
readonly build_stderr="$work/provider-build.stderr"
readonly build_tmp="$work/provider-build-tmp"
readonly build_retire_log="$work/image-retirement-after-build"
interactive_build_choice=0
mkdir "$build_tmp"

run_provider_build() {
    : > "$docker_log"
    : > "$build_stdout"
    : > "$build_stderr"
    rm -f -- "$build_retire_log"
    local -a invocation=(setsid --wait "$fixture/scripts/provider-deployment.sh" provider-build)
    if (( interactive_build_choice == 1 )); then
        local interactive_command
        printf -v interactive_command '%q provider-build' "$fixture/scripts/provider-deployment.sh"
        invocation=(timeout --signal=TERM --kill-after=2s 15s script -qec "$interactive_command" /dev/null)
    fi
    set +e
    env \
        PATH="$test_tools:$PATH" \
        TMPDIR="$build_tmp" \
        IMAGE_PLATFORM=linux/amd64 \
        NETWORK_INTERFACE_INPUT_ORIGIN=undefined NETWORK_INTERFACE_INPUT='' \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_BUILD_RETIRE_LOG="$build_retire_log" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$provider_id" \
        FAKE_DOCKER_IMAGE_REVISION="$revision" \
        FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$provider_contract_inventory" \
        "$@" \
        "${invocation[@]}" \
        > "$build_stdout" 2> "$build_stderr"
    build_status=$?
    set -e
}

for product_input in \
    'PRODUCT_INPUT_ORIGIN=environment' \
    'PRODUCT_INPUT_ORIGIN=file' \
    'PRODUCT_INPUT=' \
    'PRODUCT_INPUT=../default' \
    'PRODUCT_INPUT=unknown'; do
    run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=default "$product_input"
    [[ "$build_status" == 2 && ! -s "$docker_log" && \
        -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] ||
        fail 'invalid PRODUCT selection reached source capture or Docker effects'
done
g01_inventory='{"implementations":[{"implementation_ref":"g01","runner_contract_id":"magnet.g01.runner.v1","runner_ref":"g_01_nmr_forward"}],"product_id":"g01_local"}'
for product_action in config down provider-interpreter-outage-check runner-build; do
    : > "$docker_log"
    if env PATH="$test_tools:$PATH" FAKE_DOCKER_LOG="$docker_log" \
        PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=g01_local \
        "$fixture/scripts/provider-deployment.sh" "$product_action" \
        > "$build_stdout" 2> "$build_stderr"; then
        fail 'PRODUCT reached an unrelated deployment, resilience or runner action'
    fi
    [[ ! -s "$docker_log" && "$(<"$build_stderr")" == *'Cannot use PRODUCT'* ]] ||
        fail 'wrong-action PRODUCT rejection missed its owner or reached Docker effects'
done
run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=g01_local \
    FAKE_DOCKER_IMAGE_INPUT_ID="$g01_provider_id" \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$g01_inventory"
[[ "$build_status" == 0 && ! -s "$build_stderr" && \
    "$(cat "$docker_log")" == *"PROVIDER_CONTRACT_INVENTORY=$g01_inventory"* && \
    "$(<"$build_stdout")" == *"inputs=$g01_provider_id" ]] ||
    fail "G01 product image build did not use its captured identity and declared inventory build argument: $(cat "$build_stderr")"
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'G01 stream capture was not removed'

proart_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},{"implementation_ref":"e02","runner_contract_id":"magnet.e02.runner.v3","runner_ref":"e_02_ch_nmrexp"},{"implementation_ref":"g01","runner_contract_id":"magnet.g01.runner.v1","runner_ref":"g_01_nmr_forward"}],"product_id":"proart"}'
run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=proart \
    FAKE_DOCKER_IMAGE_INPUT_ID="$proart_provider_id" \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$proart_inventory"
[[ "$build_status" == 0 && ! -s "$build_stderr" && \
    "$(cat "$docker_log")" == *"PROVIDER_CONTRACT_INVENTORY=$proart_inventory"* && \
    "$(<"$build_stdout")" == *"inputs=$proart_provider_id" ]] ||
    fail 'ProArt build did not use its selected identity and three-contract inventory'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'ProArt stream capture was not removed'

# Cache selection is explicit; missing or relative paths must fail before Docker.
for invalid_choice in \
    'WHEELHOUSE_INPUT_ORIGIN=environment' \
    'WHEELHOUSE_INPUT=' \
    'WHEELHOUSE_INPUT=relative' \
    'WHEELHOUSE_INPUT=/missing-wheel-cache'; do
    run_provider_build "$invalid_choice"
    [[ "$build_status" == 2 && ! -s "$docker_log" && \
        -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] ||
        fail 'invalid wheelhouse selection reached Docker or retained capture'
done
run_provider_build WHEELHOUSE_INPUT_ORIGIN=undefined WHEELHOUSE_INPUT=''
[[ "$build_status" == 2 && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'must be set on the make command line'* ]] ||
    fail 'an unattended provider build silently selected a cache'

run_provider_build NETWORK_INTERFACE_INPUT_ORIGIN='command line' NETWORK_INTERFACE_INPUT=system
[[ "$build_status" == 2 && ! -s "$docker_log" ]] ||
    fail 'offline provider build accepted a network-route input'

run_provider_build FAKE_MUTATE_PATH="$fixture/unrelated.txt"
[[ "$build_status" == 0 && ! -s "$build_stderr" ]] ||
    fail 'provider build did not accept its verified captured context'
mapfile -t build_commands < "$docker_log"
[[ ${#build_commands[@]} -eq 7 && \
    "${build_commands[0]}" == *'run --rm --cidfile '* && \
    "${build_commands[0]}" == *'--pull=missing --network=none'* && \
    "${build_commands[1]}" == *"build --pull=false --network none --platform linux/amd64"* && \
    "${build_commands[1]}" == *"--build-arg SOURCE_REVISION=$revision"* && \
    "${build_commands[1]}" == *"--build-arg IMAGE_INPUT_ID=$provider_id"* && \
    "${build_commands[1]}" == *"--build-arg PROVIDER_CONTRACT_INVENTORY=$provider_contract_inventory"* && \
    "${build_commands[1]}" == *'--file source/containers/provider/Dockerfile -'* && \
    "${build_commands[5]}" == "tag sha256:0000000000000000000000000000000000000000000000000000000000000001 $provider_reference" && \
    "$(<"$build_stdout")" == \
        "built and verified $provider_reference image=sha256:0000000000000000000000000000000000000000000000000000000000000001 revision=$revision inputs=$provider_id" ]] ||
    fail 'provider build did not publish and verify its exact captured identity'
[[ -f "$build_retire_log" ]] || fail 'provider build did not retire images after releasing its lock'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'provider stream capture was not removed'
git -C "$fixture" restore -- unrelated.txt

run_provider_build FAKE_IMAGE_RETIRE_STATUS=7
[[ "$build_status" == 0 && -f "$build_retire_log" && \
    "$(<"$build_stdout")" == *'built and verified'* && \
    "$(<"$build_stderr")" == *'image was prepared'* && \
    "$(<"$build_stderr")" == *'retirement did not complete'* ]] ||
    fail 'retirement failure changed the completed provider build outcome'

run_provider_build FAKE_PROVIDER_REPORT_STATUS=7
[[ "$build_status" == 7 && "$(cat "$build_stderr")" == *'retirement is unconfirmed'* && \
    -n "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] ||
    fail 'failed selection did not retain its possibly borrowed inputs'
rm -rf -- "$build_tmp"/*

run_provider_build FAKE_PROVIDER_STREAM_STATUS=7
[[ "$build_status" == 7 && "$(cat "$docker_log")" != *'tag sha256:'* ]] ||
    fail 'failed stream was admitted as a provider image'

run_provider_build FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY='{}'
mapfile -t build_commands < "$docker_log"
[[ "$build_status" == 2 && ! -s "$build_stdout" && \
    ${#build_commands[@]} -eq 4 && \
    "$(<"$build_stderr")" == *'product contract inventory does not match'* ]] ||
    fail 'provider build accepted an image with the wrong product contracts'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'failed provider capture was not removed'

run_provider_build FAKE_DOCKER_BUILD_STATUS=7
mapfile -t build_commands < "$docker_log"
[[ "$build_status" == 7 && ! -f "$build_retire_log" && ! -s "$build_stdout" && \
    ${#build_commands[@]} -eq 2 && \
    "$(<"$build_stderr")" == *'no new input tag was published'* ]] ||
    fail 'provider build failure did not preserve its unverified effect state'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'failed provider build capture was not removed'

run_provider_build FAKE_DOCKER_IMAGE_INPUT_ID="sha256:$(printf 'f%.0s' {1..64})"
mapfile -t build_commands < "$docker_log"
[[ "$build_status" == 2 && ! -s "$build_stdout" && \
    ${#build_commands[@]} -eq 3 && \
    "$(<"$build_stderr")" == *'built image did not yield its expected identity'* ]] ||
    fail 'provider build accepted an unverified content-selected tag'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'unverified provider capture was not removed'

write_fixture unrelated.txt $'dirty\n'
run_provider_build
[[ "$build_status" == 2 && ! -s "$build_stdout" && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'uncommitted or untracked changes'* ]] ||
    fail 'provider build admitted a dirty checkout to Docker'
git -C "$fixture" restore -- unrelated.txt

mkdir -p \
    "$fixture/models/e_01_jvae_nmrexp/build/lib" \
    "$fixture/models/e_01_jvae_nmrexp/dist"
run_provider_build
[[ "$build_status" == 2 && ! -s "$build_stdout" && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'host-side Python package output exists'* && \
    "$(<"$build_stderr")" == *'residue: models/e_01_jvae_nmrexp/build'* && \
    "$(<"$build_stderr")" == *'residue: models/e_01_jvae_nmrexp/dist'* ]] ||
    fail 'provider build admitted ignored host-side Python package output'
rm -rf -- \
    "$fixture/models/e_01_jvae_nmrexp/build" \
    "$fixture/models/e_01_jvae_nmrexp/dist"

run_provider_build RUNNER_INPUT_ORIGIN='command line'
[[ "$build_status" == 2 && ! -s "$build_stdout" && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'RUNNER is not an input'* ]] ||
    fail 'provider build admitted a runner selector'

readonly runner_check_log="$work/runner-build.check.log"
readonly runner_stdout="$work/runner-build.stdout"
readonly runner_stderr="$work/runner-build.stderr"

run_runner_build() {
    : > "$docker_log"
    : > "$runner_check_log"
    : > "$runner_stdout"
    : > "$runner_stderr"
    rm -f -- "$build_retire_log"
    set +e
    env \
        PATH="$test_tools:$PATH" \
        TMPDIR="$build_tmp" \
        IMAGE_PLATFORM=linux/amd64 \
        NETWORK_INTERFACE_INPUT_ORIGIN=undefined NETWORK_INTERFACE_INPUT='' \
        RUNNER_INPUT=test_runner \
        RUNNER_INPUT_ORIGIN='command line' \
        TARGET_INPUT=cpu \
        TARGET_INPUT_ORIGIN='command line' \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_BUILD_RETIRE_LOG="$build_retire_log" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$cpu_id" \
        FAKE_DOCKER_IMAGE_REVISION="$revision" \
        FAKE_DOCKER_RUNNER_REF=test_runner \
        FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.test-runner.v1 \
        FAKE_DOCKER_RUNNER_TARGET=cpu \
        FAKE_RUNNER_CHECK_LOG="$runner_check_log" \
        "$@" \
        "$fixture/scripts/provider-deployment.sh" runner-build \
        > "$runner_stdout" 2> "$runner_stderr"
    runner_build_status=$?
    set -e
}

run_runner_build
mapfile -t build_commands < "$docker_log"
[[ "$runner_build_status" == 0 && ! -s "$runner_stderr" && \
    "$(<"$runner_check_log")" == '--target cpu' && \
    ${#build_commands[@]} -eq 6 && \
    "${build_commands[0]}" == *'run --rm --cidfile '* && \
    "${build_commands[1]}" == *"build --pull=false --network none --platform linux/amd64"* && \
    "${build_commands[1]}" == *"--build-arg RUNNER_TARGET=cpu"* && \
    "${build_commands[1]}" == *"--build-arg RUNNER_REF=test_runner"* && \
    "${build_commands[1]}" == *"--build-arg RUNNER_CONTRACT_ID=fixture.test-runner.v1"* && \
    "${build_commands[1]}" == *"--build-arg SOURCE_REVISION=$revision"* && \
    "${build_commands[1]}" == *"--build-arg IMAGE_INPUT_ID=$cpu_id"* && \
    "${build_commands[1]}" == *'--file models/test_runner/runner/Dockerfile.runner -'* && \
    "${build_commands[4]}" == "tag sha256:0000000000000000000000000000000000000000000000000000000000000001 $runner_reference" && \
    "$(<"$runner_stdout")" == \
        "built and verified $runner_reference image=sha256:0000000000000000000000000000000000000000000000000000000000000001 revision=$revision inputs=$cpu_id" ]] ||
    { printf 'runner status: %s\n' "$runner_build_status" >&2; cat "$runner_stderr" "$docker_log" >&2; fail 'runner build did not publish and verify its exact selected target'; }
[[ -f "$build_retire_log" ]] || fail 'runner build did not retire images after releasing its lock'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'runner stream capture was not removed'

run_runner_build FAKE_IMAGE_RETIRE_STATUS=7
[[ "$runner_build_status" == 0 && -f "$build_retire_log" && \
    "$(<"$runner_stdout")" == *'built and verified'* && \
    "$(<"$runner_stderr")" == *'retirement did not complete'* ]] ||
    fail 'retirement failure changed the completed runner build outcome'

run_runner_build FAKE_RUNNER_CHECK_STATUS=7
[[ "$runner_build_status" == 7 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == \
        *'No runner image build or disposable runner service was started'* ]] ||
    fail 'runner build did not preserve its input-check failure'

run_runner_build FAKE_RUNNER_CHECK_STATUS=124
[[ "$runner_build_status" == 124 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == *'status 124'* && \
    "$(<"$runner_stderr")" == *'outer deadline 10m'* ]] ||
    fail 'runner build did not explain its bounded input-check failure'

run_runner_build \
    FAKE_RUNNER_CHECK_MUTATE_PATH="$fixture/unrelated.txt"
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == *'uncommitted or untracked changes'* ]] ||
    fail 'runner build admitted checkout drift after its input check'
git -C "$fixture" restore -- unrelated.txt

run_runner_build FAKE_DOCKER_BUILD_STATUS=124
mapfile -t build_commands < "$docker_log"
[[ "$runner_build_status" == 124 && ! -f "$build_retire_log" && ! -s "$runner_stdout" && \
    ${#build_commands[@]} -eq 2 && \
    "$(<"$runner_stderr")" == *'no new input tag was published'* && \
    "$(<"$runner_stderr")" == *'outer deadline 6h'* ]] ||
    fail 'runner build did not preserve its six-hour deadline failure'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'runner stream capture was not removed'

run_runner_build FAKE_DOCKER_RUNNER_TARGET=cuda
mapfile -t build_commands < "$docker_log"
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    ${#build_commands[@]} -eq 3 && \
    "$(<"$runner_stderr")" == *'requires target cpu'* ]] ||
    fail 'runner build accepted an image with the wrong target label'
[[ -z "$(find "$build_tmp" -mindepth 1 -print -quit)" ]] || fail 'runner stream capture was not removed'

run_runner_build FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.other-contract.v1
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    "$(<"$runner_stderr")" == *'requires contract fixture.test-runner.v1'* ]] ||
    fail 'runner build accepted an image with the wrong contract label'

write_fixture models/test_runner/magnet_runner_contracts/runner_test_runner/identity.py \
    $'RUNNER_REF = "other_runner"\nRUNNER_CONTRACT_ID = "fixture.test-runner.v1"\nRUNNER_IMAGE_ENVIRONMENT = "E01_RUNNER_IMAGE_REF"\nRUNNER_GPU_DEVICE_ENVIRONMENT = "E01_GPU_DEVICE"\n'
commit_fixture 'mismatch runner identity' >/dev/null
run_runner_build
[[ "$runner_build_status" == 2 && ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == *'captured identity selects other_runner'* ]] ||
    fail 'runner build admitted a captured identity for another runner'
write_fixture models/test_runner/magnet_runner_contracts/runner_test_runner/identity.py \
    $'RUNNER_REF = "test_runner"\nRUNNER_CONTRACT_ID = "fixture.test-runner.v1"\nRUNNER_IMAGE_ENVIRONMENT = "E01_RUNNER_IMAGE_REF"\nRUNNER_GPU_DEVICE_ENVIRONMENT = "E01_GPU_DEVICE"\n'
revision=$(commit_fixture 'restore runner identity')

run_runner_build FAKE_RUNNER_CHECK_COMMIT_REPO="$fixture"
[[ "$runner_build_status" == 2 && ! -s "$runner_stdout" && \
    ! -s "$docker_log" && \
    "$(<"$runner_stderr")" == \
        *'revision changed while the selected runner inputs were checked'* ]] ||
    fail 'runner build admitted a different clean revision after its input check'

readonly config_stdout="$work/deployment-config.stdout"
readonly config_stderr="$work/deployment-config.stderr"
readonly e01_runner_image_env=E01_RUNNER_IMAGE_REF
readonly e01_gpu_env=E01_GPU_DEVICE
readonly e01_binding_env=E01_BINDING_CONFIG_PATH
readonly e01_secret_env=E01_SECRET_ROOT
readonly other_runner_image_env=OTHER_RUNNER_IMAGE_REF
readonly other_gpu_env=OTHER_GPU_DEVICE
readonly other_binding_env=OTHER_BINDING_CONFIG_PATH
readonly other_secret_env=OTHER_SECRET_ROOT
readonly embedded_binding_env=EMBEDDED_FIXTURE_BINDING_CONFIG_PATH
readonly embedded_secret_env=EMBEDDED_FIXTURE_SECRET_ROOT
readonly cpu_variables=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nE01_RUNNER_IMAGE_REF true\nIMAGE_PLATFORM true\n'
readonly cuda_variables=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nE01_GPU_DEVICE true\nE01_RUNNER_IMAGE_REF true\nIMAGE_PLATFORM true\n'
readonly two_implementation_variables=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nE01_RUNNER_IMAGE_REF true\nOTHER_GPU_DEVICE true\nOTHER_RUNNER_IMAGE_REF true\nIMAGE_PLATFORM true\n'
readonly provider_echo_names="PROVIDER_IMAGE_REF $e01_runner_image_env \
PROVIDER_DEPLOYMENT $e01_gpu_env \
PROVIDER_CONFIG_PATH $e01_binding_env PROVIDER_SIGNING_CREDENTIAL_PATH \
$e01_secret_env"
readonly two_implementation_echo_names="$e01_runner_image_env \
$other_runner_image_env $e01_gpu_env $other_gpu_env $e01_binding_env \
$other_binding_env $e01_secret_env $other_secret_env"
readonly mixed_implementation_echo_names="$e01_runner_image_env \
$e01_gpu_env $e01_binding_env $embedded_binding_env $e01_secret_env \
$embedded_secret_env"

run_named_deployment_action() {
    local action=$1 stdout=$2 stderr=$3
    shift 3
    set +e
    env \
        PATH="$test_tools:$PATH" IMAGE_PLATFORM=linux/amd64 \
        DEPLOYMENT_INPUT=test DEPLOYMENT_INPUT_ORIGIN='command line' \
        DOCKER_HOST="unix://$work/fake-docker.sock" \
        MAGNET_DOCKER_ENDPOINT="unix://$work/fake-docker.sock" \
        XDG_RUNTIME_DIR="$work/runtime" \
        RUNNER_INPUT_ORIGIN=undefined TARGET_INPUT_ORIGIN=undefined \
        GPU_DEVICE_INPUT_ORIGIN=undefined \
        PROVIDER_LOCALHOST=0 "$@" \
        "$fixture/scripts/provider-deployment.sh" "$action" \
        > "$stdout" 2> "$stderr"
    deployment_action_status=$?
    set -e
}

run_deployment_config() {
    local preview_revision preview_product preview_id
    preview_revision="$(git -C "$fixture" rev-parse HEAD)"
    preview_product="$(python3 -B -P "$fixture/scripts/toml-to-bash.py" string "$fixture/config/deployments/test/deployment.toml" product_id)" || preview_product=default
    preview_id="$(input_id "$preview_revision" provider "$preview_product" 2>/dev/null)" || preview_id=$provider_id
    : > "$docker_log"
    : > "$config_stdout"
    : > "$config_stderr"
    run_named_deployment_action config "$config_stdout" "$config_stderr" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$preview_id" FAKE_DOCKER_IMAGE_REVISION="$preview_revision" \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$provider_echo_names" \
        "$@"
    config_status=$deployment_action_status
}

# A preview resolves the provider image, freezes selected inputs and removes its private staging.
write_fixture unrelated.txt $'dirty preview\n'
run_deployment_config
mapfile -t config_commands < <(sed -n '/^compose .* config/p' "$docker_log")
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    ${#config_commands[@]} -eq 2 && \
    "${config_commands[0]}" == \
        *"-f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml config --variables"* && \
    "${config_commands[1]}" == \
        *"-p magnet-deploy-provider-test --project-directory $fixture -f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml -f $fixture/compose/provider.yml -f $fixture/models/e_01_jvae_nmrexp/provider/provider.compose.yml -f $fixture/compose/provider-deployment.yml -f "*"/config/delivery.compose.json config"* && \
    "$(<"$config_stdout")" == *"PROVIDER_IMAGE_REF=sha256:0000000000000000000000000000000000000000000000000000000000000001"* && \
    "$(<"$config_stdout")" == *"$e01_runner_image_env=$runner_reference"* && \
    "$(<"$config_stdout")" == *"PROVIDER_DEPLOYMENT=test"* && \
    "$(<"$config_stdout")" == *"PROVIDER_CONFIG_PATH=$fixture/secrets/deployments/test/bundles/generation-"*"/config/provider.toml"* && \
    "$(<"$config_stdout")" == *"$e01_binding_env=$fixture/secrets/deployments/test/bundles/generation-"*"/config/implementations/e01.toml"* && \
    "$(<"$config_stdout")" == *"PROVIDER_SIGNING_CREDENTIAL_PATH=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/provider.signing.private.json"* && \
    "$(<"$config_stdout")" == *"$e01_secret_env=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/implementations/e01"* ]] ||
    fail "deployment config did not atomically project its exact committed inputs: $(<"$config_stderr")"
[[ -z "$(find "$fixture/secrets/deployments/test/bundles" -mindepth 1 -print -quit)" ]] ||
    fail 'successful preview retained its private input staging'
run_deployment_config FAKE_DOCKER_IDENTITY_RUN_STATUS=23
[[ "$config_status" == 2 && ! -s "$config_stdout" && \
    "$(<"$config_stderr")" == *'creation of probe magnet-deploy-provider-test-input-identity may still be pending'* && \
    "$(<"$config_stderr")" == *'Rerun the same provider deployment operation to reconcile it.'* ]] ||
    fail "ambiguous identity-probe failure was not preserved (status=$config_status; stderr=$(<"$config_stderr"))"
run_deployment_config FAKE_IDENTITY_RETIREMENT_STATUS=2
[[ "$config_status" == 2 && ! -s "$config_stdout" && \
    "$(<"$config_stderr")" == *'host process did not retire'* && \
    "$(<"$config_stderr")" == *'No deployment inputs were staged'* ]] ||
    fail 'unconfirmed identity-probe process retirement allowed input staging'
run_deployment_config FAKE_DELIVERY_MUTATE_DEFINITION=1
[[ "$config_status" == 0 && "$(<"$fixture/secrets/deployments/test/api.toml")" == 'definition = "changed"' ]] ||
    fail 'preview did not freeze the captured definition across source mutation'
assert_file_contains "$docker_log" "dst=/grants$fixture/selected-credential.json,readonly" \
    'freeze did not receive the exact selected credential grant'
assert_file_contains "$docker_log" "dst=/grants$fixture/selected-ca.crt,readonly" \
    'freeze did not receive the exact selected CA grant'
assert_file_excludes "$docker_log" '/unselected/' 'helper received an unselected trust input'
printf '%s\n' 'definition = "captured"' > "$fixture/secrets/deployments/test/api.toml"
chmod 0600 "$fixture/secrets/deployments/test/api.toml"

git -C "$fixture" restore -- unrelated.txt

run_deployment_config \
    RUNNER_INPUT_ORIGIN='command line' RUNNER_INPUT=other_runner
[[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
    "$(<"$config_stderr")" == *"RUNNER is not an input to repository operation 'config'"* ]] ||
    fail 'deployment config accepted a product-owned runner selector'

cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets-cuda.toml" \
    "$fixture/config/deployments/test/deployment.toml"
run_deployment_config FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cuda_variables"
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    "$(<"$config_stdout")" == *"$e01_runner_image_env=$cuda_reference"* && \
    "$(<"$config_stdout")" == \
        *"$e01_gpu_env=GPU-11111111-2222-3333-4444-555555555555"* ]] ||
    fail 'deployment config did not project the target-declared GPU input'
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets.toml" \
    "$fixture/config/deployments/test/deployment.toml"

run_deployment_config TARGET_INPUT_ORIGIN='command line'
[[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
    "$(<"$config_stderr")" == *"TARGET is not an input"* ]] ||
    fail 'deployment config accepted command-line target authority'

run_deployment_config GPU_DEVICE_INPUT_ORIGIN='command line'
[[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
    "$(<"$config_stderr")" == *"GPU_DEVICE is not an input"* ]] ||
    fail 'deployment config accepted command-line GPU authority'

run_deployment_config FAKE_DOCKER_COMPOSE_CONFIG_STATUS=7
[[ "$config_status" == 7 && ! -s "$config_stdout" ]] ||
    fail 'failed deployment config published a partial preview'

run_deployment_config FAKE_DOCKER_COMPOSE_VARIABLES_STATUS=7
[[ "$config_status" == 7 && ! -s "$config_stdout" ]] ||
    fail 'runner-input inspection failure lost deployment-preview context'

select_two_implementation_deployment() {
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/provider-deployment-two-implementations.toml" \
        "$fixture/products/default/provider-deployment.toml"
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets-two-implementations.toml" \
        "$fixture/config/deployments/test/deployment.toml"
}

select_mixed_deployment() {
    cp -- "$source_root/repository_checks/fixtures/provider-products/mixed.toml" \
        "$fixture/products/default/provider-deployment.toml"
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets.toml" \
        "$fixture/config/deployments/test/deployment.toml"
}

select_runnerless_deployment() {
    # This fixture switches both the default and explicitly named product to
    # a runnerless declaration; unrelated products remain independent.
    cp -- "$source_root/repository_checks/fixtures/provider-products/runnerless.toml" \
        "$fixture/products/default/provider-deployment.toml"
    mkdir -p "$fixture/products/runnerless_fixture/provider"
    cp -- "$source_root/repository_checks/fixtures/provider-products/runnerless.toml" \
        "$fixture/products/runnerless_fixture/provider-deployment.toml"
    cp -- "$fixture/products/default/provider/product.py" \
        "$fixture/products/default/provider/pyproject.toml" \
        "$fixture/products/runnerless_fixture/provider/"
    write_fixture products/runnerless_fixture/provider/image-inputs.txt \
        $'products/runnerless_fixture/provider/product.py\nproducts/runnerless_fixture/provider/pyproject.toml\n'
    cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets-runnerless.toml" \
        "$fixture/config/deployments/test/deployment.toml"
}

select_two_implementation_deployment
duplicate_manifest_cases=(
    $'implementation_ref = "e01"\nrunner_ref = "other_runner"\n'
    'repeats implementation ref: e01'
    $'implementation_ref = "other"\nrunner_ref = "test_runner"\n'
    'repeats runner ref: test_runner'
)
for ((case_index = 0; case_index < ${#duplicate_manifest_cases[@]}; case_index += 2)); do
    write_fixture models/other/provider/deployment.toml \
        "${duplicate_manifest_cases[case_index]}"
    run_deployment_config
    [[ "$config_status" == 2 && ! -s "$config_stdout" && ! -s "$docker_log" && \
        "$(<"$config_stderr")" == *"${duplicate_manifest_cases[case_index + 1]}"* ]] ||
        fail 'provider product accepted duplicate implementation authority'
done
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/implementation-deployment-other.toml" \
    "$fixture/models/other/provider/deployment.toml"

two_implementation_revision=$(commit_fixture 'select two fixture implementations')
two_provider_id=$(input_id "$two_implementation_revision" provider)
mkdir "$work/provider-two-implementations"
"$fixture/scripts/image-build-inputs.sh" materialize provider \
    "$two_implementation_revision" linux/amd64 \
    "$work/provider-two-implementations" >/dev/null
[[ "$two_provider_id" != "$provider_id" ]] ||
    fail 'selecting another implementation did not alter provider inputs'
list_context_paths "$work/provider-two-implementations" "$work/provider-two-paths"
comm -13 "$work/provider-singleton-paths" "$work/provider-two-paths" \
    > "$work/provider-added-paths"
comm -23 "$work/provider-singleton-paths" "$work/provider-two-paths" \
    > "$work/provider-removed-paths"
printf '%s\n' \
    models/other/provider/binding.py \
    models/other/provider/deployment.toml \
    models/other/pyproject.toml > "$work/expected-paths"
[[ ! -s "$work/provider-removed-paths" ]] && \
    diff -u "$work/expected-paths" "$work/provider-added-paths" ||
    fail 'provider context omitted a selected implementation closure'
two_e01_id=$(input_id "$two_implementation_revision" runner test_runner cpu)
two_e01_reference="$(
    "$fixture/scripts/local-image-reference.sh" \
        runner "$two_e01_id" test_runner cpu
)"
other_id=$(input_id "$two_implementation_revision" runner other_runner edge)
other_reference="$(
    "$fixture/scripts/local-image-reference.sh" \
        runner "$other_id" other_runner edge
)"

run_deployment_config \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$two_implementation_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$two_implementation_echo_names"
mapfile -t config_commands < <(sed -n '/^compose .* config/p' "$docker_log")
two_config_output="$(<"$config_stdout")"
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    ${#config_commands[@]} -eq 3 && \
    "${config_commands[0]}" == *"models/test_runner/runner/targets/cpu/serve.compose.yml config --variables"* && \
    "${config_commands[1]}" == *"models/other_runner/runner/targets/edge/serve.compose.yml config --variables"* && \
    "${config_commands[2]}" == \
        *"-f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml -f $fixture/models/other_runner/runner/serve.compose.yml -f $fixture/models/other_runner/runner/targets/edge/serve.compose.yml -f $fixture/compose/provider.yml -f $fixture/models/e_01_jvae_nmrexp/provider/provider.compose.yml -f $fixture/models/other/provider/provider.compose.yml -f $fixture/compose/provider-deployment.yml -f "*"/config/delivery.compose.json config"* && \
    "$two_config_output" == *"$e01_runner_image_env=$two_e01_reference"* && \
    "$two_config_output" == *"$other_runner_image_env=$other_reference"* && \
    "$two_config_output" == *"$e01_gpu_env="$'\n'* && \
    "$two_config_output" == *"$other_gpu_env=GPU-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"* && \
    "$two_config_output" == *"$other_binding_env=$fixture/secrets/deployments/test/bundles/generation-"*"/config/implementations/other.toml"* && \
    "$two_config_output" == *"$other_secret_env=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/implementations/other"* ]] ||
    fail 'deployment config did not render every implementation in product order'

select_mixed_deployment
mixed_revision=$(commit_fixture 'select mixed runner-backed and embedded fixture implementations')
mixed_provider_id=$(input_id "$mixed_revision" provider)
mkdir "$work/provider-mixed"
"$fixture/scripts/image-build-inputs.sh" materialize provider \
    "$mixed_revision" linux/amd64 "$work/provider-mixed" >/dev/null
list_context_paths "$work/provider-mixed" "$work/provider-mixed-paths"
comm -13 "$work/provider-singleton-paths" "$work/provider-mixed-paths" \
    > "$work/provider-added-paths"
comm -23 "$work/provider-singleton-paths" "$work/provider-mixed-paths" \
    > "$work/provider-removed-paths"
printf '%s\n' \
    models/embedded_fixture/provider/deployment.toml \
    models/embedded_fixture/provider/embedded_fixture.toml.example \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/about/hello.md \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/analysis_failure_policy.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/analysis_failure_policy.toml \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/binding.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/binding_config_v1.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/identity.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/processor.py \
    models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture/runtime_owner.py \
    models/embedded_fixture/provider/provider.compose.yml \
    models/embedded_fixture/pyproject.toml > "$work/expected-paths"
[[ "$mixed_provider_id" != "$provider_id" && \
    ! -s "$work/provider-removed-paths" ]] && \
    diff -u "$work/expected-paths" "$work/provider-added-paths" ||
    fail 'provider context omitted the runnerless implementation closure'

run_deployment_config \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names"
mapfile -t config_commands < <(sed -n '/^compose .* config/p' "$docker_log")
mixed_config_output="$(<"$config_stdout")"
[[ "$config_status" == 0 && "$(<"$config_stderr")" == *'Preview only:'* && \
    ${#config_commands[@]} -eq 2 && \
    "${config_commands[0]}" == *"models/test_runner/runner/targets/cpu/serve.compose.yml config --variables"* && \
    "${config_commands[1]}" == \
        *"-f $fixture/models/test_runner/runner/serve.compose.yml -f $fixture/models/test_runner/runner/targets/cpu/serve.compose.yml -f $fixture/compose/provider.yml -f $fixture/models/e_01_jvae_nmrexp/provider/provider.compose.yml -f $fixture/models/embedded_fixture/provider/provider.compose.yml -f $fixture/compose/provider-deployment.yml -f "*"/config/delivery.compose.json config"* && \
    "$mixed_config_output" == *"$e01_runner_image_env=$two_e01_reference"* && \
    "$mixed_config_output" == *"$embedded_binding_env=$fixture/secrets/deployments/test/bundles/generation-"*"/config/implementations/embedded_fixture.toml"* && \
    "$mixed_config_output" == *"$embedded_secret_env=$fixture/secrets/deployments/test/bundles/generation-"*"/secrets/implementations/embedded_fixture"* && \
    "$mixed_config_output" != *'EMBEDDED_FIXTURE_RUNNER_IMAGE_REF'* && \
    "$mixed_config_output" != *'EMBEDDED_FIXTURE_GPU_DEVICE'* ]] ||
    fail 'mixed deployment did not render the runnerless provider contribution without runner inputs'

write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations.embedded_fixture]\ntarget = []\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'implementation without a runner requirement: embedded_fixture'* ]] ||
    fail 'deployment targets accepted a runnerless implementation'

write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations.foreign]\ntarget = []\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'foreign implementation: foreign'* ]] ||
    fail 'deployment targets interpreted a foreign implementation body'

write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations]\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'do not match the runner-backed provider implementations'* ]] ||
    fail 'deployment targets accepted a missing runner-backed implementation'

select_runnerless_deployment
commit_fixture 'capture runnerless preview product' >/dev/null
write_fixture config/deployments/test/deployment.toml \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "runnerless_fixture"\n\n[implementations.""]\ntarget = "cpu"\n'
run_deployment_config
[[ "$config_status" == 2 && ! -s "$config_stdout" && $(grep -c '^compose ' "$docker_log") == 0 && \
    "$(<"$config_stderr")" == *'keys cannot represent empty table keys'* ]] ||
    fail 'runnerless deployment targets accepted an empty implementation key'

cp -- "$source_root/repository_checks/fixtures/image-build-inputs/provider-deployment.toml" \
    "$fixture/products/default/provider-deployment.toml"
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/deployment-targets.toml" \
    "$fixture/config/deployments/test/deployment.toml"
commit_fixture 'restore singleton deployment fixture' >/dev/null

provider_image_id="sha256:$(printf '1%.0s' {1..64})"
runner_image_id="sha256:$(printf '2%.0s' {1..64})"
cp -- "$source_root/repository_checks/fixtures/fake-image-identity-resolver.sh" \
    "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
commit_fixture 'install deployment-up image fixture' >/dev/null
readonly up_stdout="$work/deployment-up.stdout"
readonly up_stderr="$work/deployment-up.stderr"
readonly runner_container_id="$(printf 'a%.0s' {1..64})"
readonly provider_container_id="$(printf 'b%.0s' {1..64})"
readonly retired_runner_container_id="$(printf 'd%.0s' {1..64})"
readonly singleton_runner_images="test_runner=$runner_image_id"
readonly singleton_running_containers=$'runner-e01='"$runner_container_id"$'\nprovider='"$provider_container_id"
readonly singleton_container_images="$runner_container_id=$runner_image_id
$provider_container_id=$provider_image_id"
readonly owned_retired_topology=$'provider\tFalse\t'"$provider_container_id"$'\t'"$fixture"$'\ttest\nrunner\tFalse\t'"$retired_runner_container_id"$'\t'"$fixture"$'\ttest'
readonly malformed_owned_topology=$'runner/[old]\tFalse\t'"$retired_runner_container_id"$'\t'"$fixture"$'\ttest'
run_deployment_up() {
    : > "$docker_log"
    run_named_deployment_action up "$up_stdout" "$up_stderr" \
        XDG_RUNTIME_DIR="$work/runtime" \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_ROUTE_CHECKOUT="$fixture" \
        FAKE_VOLUME_SELECTED_PATH="$work/route-project" \
        FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
        FAKE_RUNNER_IMAGE_IDS="$singleton_runner_images" \
        FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$provider_contract_inventory" \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$provider_echo_names" \
        FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\nrunner-e01\n' \
        FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\nrunner-session-e01\n' \
        FAKE_DOCKER_RUNNING_CONTAINERS="$singleton_running_containers" \
        FAKE_DOCKER_CONTAINER_IMAGES="$singleton_container_images" "$@"
    up_status=$deployment_action_status
}

run_deployment_up FAKE_INITIAL_NAMESPACE_STATUS=1
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'Cannot determine provider identity probe identities'* && \
    "$(<"$up_stderr")" == *'before the identity probe was created'* && \
    "$(<"$up_stderr")" == *'No deployment inputs were staged.'* ]] ||
    fail 'an unqualified map-reader namespace created or admitted a provider identity probe'
assert_file_excludes "$docker_log" 'run --detach' \
    'an unqualified map-reader namespace created an identity probe'

run_deployment_up FAKE_DELIVERY_FREEZE_STATUS=7
[[ "$up_status" == 7 && ! -s "$up_stdout" && \
    "$(<"$up_stderr")" == *'selected provider inputs could not be frozen'* ]] ||
    fail 'failed input freezing did not preserve its refusal before replacement'
assert_file_excludes "$docker_log" ' stop provider' \
    'failed input freezing stopped the incumbent provider'
assert_file_excludes "$docker_log" ' up -d ' \
    'failed input freezing started deployment services'
[[ -z "$(find "$fixture/secrets/deployments/test/bundles" -mindepth 1 -print -quit)" ]] ||
    fail 'a retired failed freezer left unpublished inputs'

for missing_shared_volume in fixture-proxy-socket fixture-outbox-socket; do
    run_deployment_up FAKE_SHARED_VOLUME_MISSING="$missing_shared_volume"
    [[ "$up_status" != 0 && "$(<"$up_stderr")" == *'selected shared volume is unavailable'* ]] ||
        fail 'a missing shared socket volume did not refuse provider replacement'
    assert_file_excludes "$docker_log" ' run --name ' \
        'a missing shared socket volume started a one-off validator'
    assert_file_excludes "$docker_log" ' stop --timeout -1 provider' \
        'a missing shared socket volume stopped the incumbent'
done

for missing_shared_volume in fixture-proxy-socket fixture-outbox-socket; do
    run_deployment_up FAKE_SHARED_VOLUME_DISAPPEARS="$missing_shared_volume"
    [[ "$up_status" != 0 && "$(<"$up_stderr")" == *'selected shared volume is unavailable'* ]] ||
        fail 'a shared socket volume lost after startup validation did not refuse the signed read'
    assert_file_contains "$docker_log" ' validate-startup ' 'the disappearing-volume witness did not reach startup validation'
    assert_file_excludes "$docker_log" ' check-api ' 'a missing shared socket volume reached the signed read'
    assert_file_excludes "$docker_log" 'stop --timeout -1 provider' 'a missing shared socket volume stopped the incumbent'
    assert_file_excludes "$docker_log" 'volume create' 'provider validation created a shared volume'
    find "$fixture/secrets/deployments/test/bundles" -mindepth 1 -maxdepth 1 -type d -name 'generation-*' \
        -exec chmod -R u+w {} \; -exec rm -rf {} \;
done

run_deployment_up \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\n'
[[ "$up_status" != 0 && \
    "$(<"$up_stderr")" == *'runner-session-e01 volume'* ]] ||
    fail 'Cannot prove incomplete-runner-topology rejection: the fixture did not return its owning diagnostic.' \
        "$(<"$up_stderr")"
assert_file_excludes "$docker_log" ' run --name ' \
    'topology rejection started the provider validator'
assert_file_excludes "$docker_log" ' stop provider' \
    'topology rejection stopped the incumbent provider'

run_deployment_up \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'runner-session-e01\n'
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'provider-lifetime volume'* ]] ||
    fail 'provider replacement accepted a topology without its shared supervisor lifetime volume'
assert_file_excludes "$docker_log" ' run --name ' \
    'missing lifetime volume reached provider startup validation'
assert_file_excludes "$docker_log" ' stop --timeout ' \
    'missing lifetime volume stopped the incumbent provider'

for lifetime_record in \
    $'magnet-deploy-provider-test_provider-lifetime\tforeign-project\tprovider-lifetime\ttest' \
    $'magnet-deploy-provider-test_provider-lifetime\tmagnet-deploy-provider-test\tforeign-volume\ttest' \
    $'magnet-deploy-provider-test_provider-lifetime\tmagnet-deploy-provider-test\tprovider-lifetime\tforeign-deployment'; do
    run_deployment_up FAKE_DOCKER_VOLUME_OUTPUT="$lifetime_record"
    [[ "$up_status" == 2 && \
        "$(<"$up_stderr")" == *'provider-lifetime is not owned by this deployment'* ]] ||
        fail 'provider replacement accepted a lifetime volume with foreign ownership facts'
    assert_file_excludes "$docker_log" ' run --name ' \
        'foreign lifetime-volume ownership reached provider startup validation'
    assert_file_excludes "$docker_log" ' stop --timeout ' \
        'foreign lifetime-volume ownership stopped the incumbent provider'
done

run_deployment_up FAKE_DOCKER_PS_OUTPUT="$malformed_owned_topology"
[[ "$up_status" != 0 && "$(<"$up_stderr")" == *'malformed'* ]] ||
    fail 'provider replacement accepted a malformed owned service identity'
assert_file_excludes "$docker_log" ' stop provider' \
    'malformed service ownership stopped the incumbent provider'

run_deployment_up \
    FAKE_DOCKER_VOLUME_OUTPUT=$'magnet-deploy-provider-test_provider-lifetime\tmagnet-deploy-provider-test\tprovider-lifetime\ttest' \
    FAKE_DOCKER_COMPOSE_RUN_STATUS=7 \
    FAKE_DOCKER_COMPOSE_RUN_MUTATE_PATH="$fixture/config/deployments/test/provider.toml"
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 7 ]] || fail \
    "provider startup-validation fixture returned $up_status: $(<"$up_stderr")" \
    "fixture status: $(git -C "$fixture" status --short)"
[[ ! -s "$up_stdout" ]] ||
    fail 'provider startup-validation failure wrote stdout'
[[ ${#input_bundles[@]} -eq 1 ]] ||
    fail 'provider replacement did not retain exactly one input generation'
readonly input_bundle=${input_bundles[0]}
assert_file_equals "$input_bundle/config/provider.toml" 'config = 1' \
    'frozen provider config changed after the live config was edited'
assert_file_equals "$input_bundle/secrets/provider.signing.private.json" \
    '{"fixture": true}' 'frozen signing credential changed'
assert_file_equals "$input_bundle/config/implementations/e01.toml" 'e01 = 1' \
    'frozen implementation binding document changed'
assert_file_equals "$input_bundle/config/server-a-ca.crt" 'fixture CA' \
    'frozen selected CA certificate changed'
[[ -f "$input_bundle/secrets/implementations/e01/openai-chat-completions.d/.keep" ]] ||
    fail 'frozen implementation input omitted a directory entry'
assert_file_contains "$input_bundle/compose.yml" "$input_bundle" \
    'frozen Compose does not mount the retained input generation'
assert_file_excludes "$input_bundle/compose.yml" \
    "$fixture/config/deployments/test" \
    'frozen Compose still mounts live provider configuration'
assert_file_excludes "$input_bundle/compose.yml" \
    "$fixture/selected-credential.json" \
    'frozen Compose still mounts the live selected credential'
assert_file_excludes "$input_bundle/compose.yml" \
    "$fixture/secrets/deployments/test/implementations/e01" \
    'frozen Compose still mounts the live implementation input'
assert_file_excludes "$input_bundle/compose.yml" "$fixture/selected-ca.crt" \
    'frozen Compose still mounts the live selected CA certificate'
assert_file_contains "$up_stderr" 'startup validation' \
    'provider validation failure lost its operation context'
assert_file_contains "$up_stderr" 'input bundle retained' \
    'provider validation failure did not report retained inputs'
[[ -z "$(find "$input_bundle/config/provider.toml" \
    "$input_bundle/config/implementations" "$input_bundle/config/server-a-ca.crt" \
    "$input_bundle/secrets" -type f -perm /u+w -print -quit)" && \
    -z "$(find "$input_bundle" -type d -perm /u+w -print -quit)" ]] ||
    fail 'published runtime inputs or directories remain owner-writable'
[[ "$(stat -Lc '%a' -- "$input_bundle/config/deployment.toml")" == 600 && \
    "$(stat -Lc '%a' -- "$input_bundle/compose.yml")" == 400 && \
    "$(stat -Lc '%a' -- "$input_bundle/validation-route.compose.yml")" == 400 ]] ||
    fail 'published host-only deployment snapshots have unexpected permissions'

readonly stale_stage="$fixture/secrets/deployments/test/bundles/.staging.stale"
readonly external_sentinel="$work/external-input-sentinel"
printf 'unchanged\n' > "$external_sentinel"
chmod 0400 "$external_sentinel"
ln -s "$external_sentinel" "$stale_stage"
run_deployment_up \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" ]] ||
    fail "provider replacement did not reach healthy readiness: $(<"$up_stderr")"
assert_file_contains "$docker_log" 'volume inspect --format {{.Name}} fixture-proxy-socket' \
    'provider replacement did not inspect the shared proxy volume'
assert_file_contains "$docker_log" 'volume inspect --format {{.Name}} fixture-outbox-socket' \
    'provider replacement did not inspect the shared outbox volume'
assert_file_excludes "$docker_log" 'up -d --wait --wait-timeout 120 --no-build --pull never api' \
    'provider replacement started a private API proxy'
assert_file_contains "$docker_log" 'validation-route.compose.yml' \
    'signed validation did not use its isolated frozen route snapshot'
validation_start_line=$(first_file_line "$docker_log" 'volume inspect --format {{.Name}} fixture-proxy-socket')
validation_read_line=$(first_file_line "$docker_log" 'check-api /run/config/magnet-provider/provider.toml')
validation_cleanup_line=$(awk -v start="$validation_read_line" 'NR > start && /validation-route[.]compose[.]yml down --volumes --remove-orphans/ {print NR; exit}' "$docker_log")
provider_stop_line=$(first_file_line "$docker_log" 'stop --timeout -1 provider')
[[ -n "$validation_cleanup_line" ]] && (( validation_start_line < validation_read_line && validation_read_line < validation_cleanup_line && validation_cleanup_line < provider_stop_line )) ||
    fail 'shared-volume inspection and validation cleanup did not surround the signed read before incumbent stop'
[[ ${#input_bundles[@]} -eq 1 && ! -e "$input_bundle" && \
    ! -e "$stale_stage" && "$(stat -Lc '%a' "$external_sentinel")" == 400 && \
    "$(<"$external_sentinel")" == unchanged ]] ||
    fail 'healthy provider replacement retained superseded input generations'
assert_file_contains "$up_stdout" "inputs=${input_bundles[0]}" \
    'provider readiness did not identify its retained input generation'
route_container_id=$(printf 'd%.0s' {1..64})
route_status_row=$'service=api\toneoff=False\tdeployment=test\tid='"$route_container_id"$'\timage=fixture\tinputs=\trevision=\ttarget=\tstate=running\tstatus=healthy\tcheckout='"$fixture"
status_old_bundle="$fixture/secrets/deployments/test/bundles/generation-status"
mkdir "$status_old_bundle"
printf 'retained historical API composition\n' > "$status_old_bundle/compose.yml"
route_receipt=$'magnet-deploy-provider-test\tproxy\tfixture\ttest\t'"$status_old_bundle/compose.yml"$'\t'"$provider_image_id"
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="$route_status_row" FAKE_ROUTE_INSPECTION="$route_receipt"
[[ "$deployment_action_status" == 0 && "$(<"$up_stdout")" == *'service=api'* ]] ||
    fail "provider status did not recognize the route in its retained frozen plan: $(<"$up_stderr")"
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="$route_status_row" \
    FAKE_ROUTE_INSPECTION="${route_receipt/$'\tfixture\t'/$'\tforeign\t'}"
[[ "$deployment_action_status" != 0 ]] ||
    fail 'provider status accepted a route container with a foreign binding receipt'
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="${route_status_row/service=api/service=unapproved-name}" \
    FAKE_ROUTE_INSPECTION="$route_receipt" FAKE_ROUTE_SERVICE_NAME=unapproved-name
[[ "$deployment_action_status" != 0 ]] ||
    fail 'provider status accepted a route outside the SDK stable service names'
run_named_deployment_action status "$up_stdout" "$up_stderr" \
    FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
    FAKE_DOCKER_PS_OUTPUT="$route_status_row" FAKE_ROUTE_INSPECTION="$route_receipt" \
    FAKE_ROUTE_BAD_DEPENDENCY=1
[[ "$deployment_action_status" != 0 ]] ||
    fail 'provider status accepted a historical API route without its completed initializer'
rm -rf "$status_old_bundle"
provider_stop_line=$(first_file_line "$docker_log" 'stop --timeout -1 provider')
runner_reconciliation_line=$(first_file_line "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-e01')
(( provider_stop_line < runner_reconciliation_line )) ||
    fail 'obsolete owned services were not retired after the provider stopped'

readonly retired_api_bundle="$fixture/secrets/deployments/test/bundles/generation-retire"
readonly retired_api_volume=magnet-deploy-provider-test-route-old
readonly retired_api_receipt="$work/retired-api-volume"
mkdir "$retired_api_bundle"
printf 'retained old composition\n' > "$retired_api_bundle/compose.yml"
run_deployment_up \
    FAKE_OLD_API_VOLUME="$retired_api_volume" \
    FAKE_OLD_API_REMOVED="$retired_api_receipt" \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
[[ "$up_status" == 0 && -f "$retired_api_receipt" && ! -e "$retired_api_bundle" ]] ||
    fail 'provider replacement did not retire the unused old API volume before pruning its frozen inputs'
assert_file_excludes "$docker_log" 'volume rm fixture-proxy-socket' \
    'old API retirement attempted to remove the shared proxy socket'
assert_file_excludes "$docker_log" 'volume rm fixture-outbox-socket' \
    'old API retirement attempted to remove the shared outbox socket'

rm -f "$retired_api_receipt"
mkdir "$retired_api_bundle"
printf 'retained old composition\n' > "$retired_api_bundle/compose.yml"
run_deployment_up \
    FAKE_OLD_API_VOLUME=magnet-deploy-provider-test-route-fixture \
    FAKE_CURRENT_EXTERNAL_VOLUME=magnet-deploy-provider-test-route-fixture \
    FAKE_OLD_API_REMOVED="$retired_api_receipt" \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
[[ "$up_status" == 0 && ! -e "$retired_api_receipt" && ! -e "$retired_api_bundle" ]] ||
    fail 'provider replacement removed an API volume still used by the selected plan'

for retirement_failure in borrower foreign inspect replaced remove remove-after interrupt; do
    rm -f "$retired_api_receipt"
    mkdir "$retired_api_bundle"
    printf 'retained old composition\n' > "$retired_api_bundle/compose.yml"
    retirement_settings=()
    case "$retirement_failure" in
        borrower) retirement_settings+=(FAKE_OLD_API_BORROWER=1) ;;
        foreign) retirement_settings+=(FAKE_OLD_API_OWNER=foreign-project) ;;
        inspect) retirement_settings+=(FAKE_OLD_API_INSPECT_STATUS=7) ;;
        replaced)
            rm -f "$work/old-api-inspected"
            retirement_settings+=(FAKE_OLD_API_SWAP=1 FAKE_OLD_API_INSPECTED="$work/old-api-inspected")
            ;;
        remove) retirement_settings+=(FAKE_DOCKER_VOLUME_RM_STATUS=7) ;;
        remove-after) retirement_settings+=(FAKE_DOCKER_VOLUME_RM_STATUS=7 FAKE_OLD_API_REMOVE_AFTER=1) ;;
        interrupt) retirement_settings+=(FAKE_DOCKER_VOLUME_RM_STATUS=130 FAKE_OLD_API_REMOVE_AFTER=1) ;;
    esac
    run_deployment_up \
        FAKE_OLD_API_VOLUME="$retired_api_volume" \
        FAKE_OLD_API_REMOVED="$retired_api_receipt" \
        FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
        FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
        "${retirement_settings[@]}"
    [[ "$up_status" != 0 && -d "$retired_api_bundle" && \
        "$(<"$up_stderr")" == *'new provider may already be serving'* ]] ||
        fail "old API retirement did not retain ownership evidence after $retirement_failure"
    if [[ "$retirement_failure" == remove-after || "$retirement_failure" == interrupt ]]; then
        [[ -f "$retired_api_receipt" && "$(<"$up_stderr")" == *'may have been removed'* ]] ||
            fail 'old API retirement lost the uncertain removal effect'
        if [[ "$retirement_failure" == interrupt && "$up_status" != 130 ]]; then
            fail 'old API retirement lost the interrupted exit status'
        fi
    else
        [[ ! -f "$retired_api_receipt" ]] ||
            fail "old API retirement removed a volume after $retirement_failure"
    fi
    assert_file_excludes "$docker_log" 'volume rm fixture-proxy-socket' \
        'old API retirement attempted to remove the shared proxy socket'
    assert_file_excludes "$docker_log" 'volume rm fixture-outbox-socket' \
        'old API retirement attempted to remove the shared outbox socket'
    if [[ "$retirement_failure" == replaced ]]; then
        assert_file_contains "$up_stderr" 'changed during inspection' \
            'old API replacement lost its ownership-change diagnosis'
    fi
    rm -rf "$retired_api_bundle"
done

mkdir "$retired_api_bundle"
run_deployment_up \
    FAKE_OLD_API_VOLUME="$retired_api_volume" \
    FAKE_OLD_API_REMOVED="$retired_api_receipt" \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
[[ "$up_status" != 0 && -d "$retired_api_bundle" && \
    "$(<"$up_stderr")" == *'retained deployment plan is missing'* ]] ||
    fail 'old API retirement discarded a generation with missing ownership evidence'
rmdir "$retired_api_bundle"

for stop_status in 124 130 143; do
    run_deployment_up \
        FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
        FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
        FAKE_DOCKER_STOP_STATUS="$stop_status"
    [[ "$up_status" == "$stop_status" ]] ||
        fail 'unconfirmed provider stop lost its timeout or interruption status'
    assert_file_contains "$docker_log" 'stop --timeout -1 provider' \
        'provider replacement requested a finite force-kill timeout'
    if grep -F "compose -p magnet-deploy-provider-test --project-directory $fixture " "$docker_log" | grep -F ' up -d ' >/dev/null; then
        fail 'unconfirmed provider stop allowed production replacement containers to start'
    fi
    assert_file_contains "$up_stderr" 'may still be draining' \
        'unconfirmed provider stop omitted its retained-drain uncertainty'
done

run_deployment_up FAKE_DOCKER_COMPOSE_UP_STATUS=7
[[ "$up_status" == 7 && "$(<"$up_stderr")" == *'runner reconciliation did not complete'* ]] ||
    fail 'failed runner reconciliation lost its stopped-provider diagnosis'
assert_file_contains "$docker_log" ' check-api ' 'runner reconciliation preceded the signed candidate read'
assert_file_excludes "$docker_log" '--force-recreate provider' 'failed runner reconciliation started the provider'

run_deployment_up FAKE_DOCKER_DOWN_STATUS=7
[[ "$up_status" != 0 ]] || fail 'unconfirmed validation route cleanup allowed provider replacement'
assert_file_excludes "$docker_log" 'stop --timeout -1 provider' 'unconfirmed validation route cleanup stopped the incumbent'
[[ -n "$(find "$fixture/secrets/deployments/test/bundles" -name validation-route.compose.yml -print -quit)" ]] ||
    fail 'unconfirmed route cleanup discarded its retained generation'

run_deployment_up FAKE_VALIDATION_FOREIGN=1
[[ "$up_status" != 0 ]] || fail 'foreign validation-project container was accepted for cleanup'
assert_file_excludes "$docker_log" ' down --volumes --remove-orphans' 'foreign validation-project container reached removal'
assert_file_excludes "$docker_log" 'stop --timeout -1 provider' 'foreign validation-project container stopped the incumbent'

readonly orphan_generation="$fixture/secrets/deployments/test/bundles/generation-orphan"
mkdir "$orphan_generation"
for orphan_case in borrower inspection; do
    if [[ "$orphan_case" == borrower ]]; then
        run_deployment_up FAKE_VALIDATION_ORPHAN=1
    else
        run_deployment_up FAKE_VALIDATION_INSPECTION_STATUS=7
    fi
    [[ "$up_status" != 0 && -d "$orphan_generation" ]] ||
        fail "missing validation snapshot with $orphan_case was not retained"
    assert_file_excludes "$docker_log" 'stop --timeout -1 provider' \
        "missing validation snapshot with $orphan_case stopped the incumbent"
done
rmdir "$orphan_generation"

for stopped_record in $'running\t0\tfalse' $'exited\t137\tfalse' $'exited\t0\ttrue'; do
    run_deployment_up \
        FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
        FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
        FAKE_DOCKER_STOPPED_STATE_OUTPUT="$stopped_record"
    [[ "$up_status" != 0 ]] || fail 'unproved provider drain allowed replacement'
    if grep -F "compose -p magnet-deploy-provider-test --project-directory $fixture " "$docker_log" | grep -F ' up -d ' >/dev/null; then
        fail 'unproved provider drain allowed production runner reconciliation or replacement'
    fi
done

run_deployment_up \
    FAKE_DOCKER_PS_OUTPUT="$owned_retired_topology" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning' \
    FAKE_IMAGE_RETIRE_STATUS=7
[[ "$up_status" == 0 ]] || fail 'image-retirement failure changed successful deployment status'
assert_file_contains "$up_stdout" 'Provider deployment ready:' 'retirement failure lost successful readiness evidence'
assert_file_contains "$up_stderr" 'Provider deployment is ready' 'retirement failure claimed the deployment failed'
assert_file_contains "$up_stderr" 'packages/images/retire' 'retirement failure omitted its separate recovery command'

select_two_implementation_deployment
commit_fixture 'exercise two-implementation replacement' >/dev/null
other_runner_image_id="sha256:$(printf '3%.0s' {1..64})"
other_container_id="$(printf 'c%.0s' {1..64})"
two_runner_images="test_runner=$runner_image_id
other_runner=$other_runner_image_id"
two_running_containers="runner-e01=$runner_container_id
runner-other=$other_container_id
provider=$provider_container_id"
two_container_images="$runner_container_id=$runner_image_id
$other_container_id=$other_runner_image_id
$provider_container_id=$provider_image_id"
two_provider_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},{"implementation_ref":"other","runner_contract_id":"fixture.other-runner.v1","runner_ref":"other_runner"}],"product_id":"default"}'
run_deployment_up \
    FAKE_RUNNER_IMAGE_IDS="$two_runner_images" \
    FAKE_DOCKER_RUNNING_CONTAINERS="$two_running_containers" \
    FAKE_DOCKER_CONTAINER_IMAGES="$two_container_images" \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$two_provider_inventory" \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$two_implementation_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$two_implementation_echo_names" \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\nrunner-e01\nrunner-other\n' \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\nrunner-session-e01\nrunner-session-other\n' \
    FAKE_DOCKER_COMPOSE_CONFIG_MUTATE_PATH="$fixture/config/deployments/test/deployment.toml"
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" && \
    "$(<"$up_stdout")" == *'runners=2'* && ${#input_bundles[@]} -eq 1 && \
    -f "${input_bundles[0]}/config/deployment.toml" && \
    -f "${input_bundles[0]}/config/implementations/other.toml" && \
    -f "${input_bundles[0]}/secrets/implementations/other/batch-credentials.d/.keep" ]] ||
    fail "two-implementation replacement did not retain its complete product inputs: $(<"$up_stderr")"
assert_file_contains "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-e01 runner-other' \
    "provider replacement did not reconcile runners in product order: $(<"$docker_log")"
assert_file_contains "${input_bundles[0]}/compose.yml" \
    "$e01_runner_image_env=$runner_image_id" \
    'frozen composition omitted the exact E01 runner image'
assert_file_contains "${input_bundles[0]}/compose.yml" \
    "$other_runner_image_env=$other_runner_image_id" \
    'frozen composition omitted the exact other runner image'
e01_ps_line=$(first_file_line "$docker_log" \
    'ps -q --no-trunc --status running runner-e01')
e01_inspect_line=$(first_file_line "$docker_log" \
    "inspect --format {{.Image}} $runner_container_id")
other_ps_line=$(first_file_line "$docker_log" \
    'ps -q --no-trunc --status running runner-other')
other_inspect_line=$(first_file_line "$docker_log" \
    "inspect --format {{.Image}} $other_container_id")
provider_up_line=$(first_file_line "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never --force-recreate provider')
(( e01_ps_line < e01_inspect_line && \
    e01_inspect_line < other_ps_line && \
    other_ps_line < other_inspect_line && \
    other_inspect_line < provider_up_line )) ||
    fail 'provider replacement did not verify every runner before provider startup'
retirement_line=$(first_file_line "$docker_log" image-retirement-after-up)
(( provider_up_line < retirement_line )) || fail 'image retirement ran before provider startup completed'
assert_file_excludes "${input_bundles[0]}/config/deployment.toml" \
    'concurrent composition drift' \
    'frozen target selection changed with the live deployment document'

select_mixed_deployment
embedded_record='{"implementation_ref":"embedded_fixture"}'
mixed_provider_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},'"$embedded_record"'],"product_id":"default"}'
mixed_runner_backed_inventory='{"implementations":[{"implementation_ref":"e01","runner_contract_id":"fixture.test-runner.v1","runner_ref":"test_runner"},{"implementation_ref":"embedded_fixture","runner_contract_id":"fixture.other-runner.v1","runner_ref":"other_runner"}],"product_id":"default"}'
write_fixture models/embedded_fixture/provider/deployment.toml \
    $'implementation_ref = "embedded_fixture"\nrunner_ref = "other_runner"\n'
commit_fixture 'make only the host embedded fixture runner-backed' >/dev/null
run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory"
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'contract inventory does not match'* ]] ||
    fail 'host-only runner requirement was not rejected by product inventory reconciliation'
assert_file_excludes "$docker_log" ' run --name ' \
    'contract-inventory mismatch reached provider startup validation'

cp -- "$source_root/models/embedded_fixture/provider/deployment.toml" \
    "$fixture/models/embedded_fixture/provider/deployment.toml"
commit_fixture 'make the host embedded fixture runnerless again' >/dev/null
run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_runner_backed_inventory"
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'contract inventory does not match'* ]] ||
    fail 'installed-product-only runner requirement was not rejected by host inventory reconciliation'

run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names" \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\nrunner-e01\nrunner-embedded_fixture\n'
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'invented runner-embedded_fixture service'* ]] ||
    fail 'mixed deployment accepted an invented runnerless service'
assert_file_excludes "$docker_log" ' run --name ' \
    'invented runnerless service reached provider startup validation'

run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names" \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\nrunner-session-e01\nrunner-session-embedded_fixture\n'
[[ "$up_status" == 2 && \
    "$(<"$up_stderr")" == *'invented runner-session-embedded_fixture volume'* ]] ||
    fail 'mixed deployment accepted an invented runnerless volume'
assert_file_excludes "$docker_log" ' run --name ' \
    'invented runnerless volume reached provider startup validation'

run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$mixed_provider_inventory" \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$mixed_implementation_echo_names" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" && \
    "$(<"$up_stdout")" == *'runners=1'* && ${#input_bundles[@]} -eq 1 && \
    -f "${input_bundles[0]}/config/implementations/embedded_fixture.toml" && \
    -d "${input_bundles[0]}/secrets/implementations/embedded_fixture" ]] ||
    fail "mixed replacement did not retain runnerless provider inputs: $(<"$up_stderr")"
assert_file_contains "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-e01' \
    'mixed replacement did not reconcile its one declared runner'
assert_file_excludes "$docker_log" \
    'runner-embedded_fixture' \
    'mixed replacement reconciled its runnerless implementation'
assert_file_excludes "${input_bundles[0]}/compose.yml" \
    'EMBEDDED_FIXTURE_RUNNER_IMAGE_REF' \
    'mixed frozen composition invented a runner image input'

select_runnerless_deployment
: > "$work/runnerless-runner-check.log"
FAKE_RUNNER_CHECK_LOG="$work/runnerless-runner-check.log" \
    "$fixture/scripts/check-product-runner-inputs.sh" --product runnerless_fixture
[[ ! -s "$work/runnerless-runner-check.log" ]] ||
    fail 'product runner-input check invoked a runner for a runnerless implementation'
commit_fixture 'exercise provider-only replacement' >/dev/null
# A newly declared product is admitted by its manifest, not a code-maintained
# list of products. Deliberately withhold the wheelhouse after admission so the
# check can prove no source capture or Docker effect began.
run_provider_build PRODUCT_INPUT_ORIGIN='command line' PRODUCT_INPUT=runnerless_fixture \
    WHEELHOUSE_INPUT_ORIGIN=undefined WHEELHOUSE_INPUT=''
[[ "$build_status" == 2 && ! -s "$docker_log" && \
    "$(<"$build_stderr")" == *'WHEELHOUSE must be set on the make command line'* ]] ||
    fail 'declared runnerless product was rejected before ordinary build input admission'
runnerless_provider_inventory='{"implementations":['"$embedded_record"'],"product_id":"runnerless_fixture"}'
run_deployment_up \
    FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$runnerless_provider_inventory" \
    FAKE_RUNNER_IMAGE_IDS='' \
    FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT=$'NAME REQUIRED DEFAULT VALUE ALTERNATE VALUE\nIMAGE_PLATFORM true\n' \
    FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$embedded_binding_env $embedded_secret_env" \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider\n' \
    FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT=$'provider-lifetime\n' \
    FAKE_DOCKER_RUNNING_CONTAINERS="provider=$provider_container_id" \
    FAKE_DOCKER_CONTAINER_IMAGES="$provider_container_id=$provider_image_id" \
    FAKE_DOCKER_PROVIDER_STATE_OUTPUT="$provider_container_id"$'\trunning'
mapfile -t input_bundles < <(
    find "$fixture/secrets/deployments/test/bundles" \
        -mindepth 1 -maxdepth 1 -type d -name 'generation-*'
)
[[ "$up_status" == 0 && ! -s "$up_stderr" && \
    "$(<"$up_stdout")" == *'runners=0'* && ${#input_bundles[@]} -eq 1 && \
    -f "${input_bundles[0]}/config/implementations/embedded_fixture.toml" && \
    -d "${input_bundles[0]}/secrets/implementations/embedded_fixture" ]] ||
    fail "provider-only replacement did not reach healthy startup: $(<"$up_stderr")"
assert_file_excludes "$docker_log" 'models/test_runner/runner' \
    'provider-only replacement inspected runner Compose inputs'
assert_file_excludes "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never runner-' \
    'provider-only replacement attempted runner reconciliation'
assert_file_contains "$docker_log" \
    'up -d --wait --wait-timeout 120 --remove-orphans --no-deps --no-build --pull never --force-recreate provider' \
    'provider-only replacement did not reach provider startup'
select_two_implementation_deployment
cp -- "$source_root/scripts/resolve-image-identity.sh" \
    "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
commit_fixture 'restore two-implementation deployment and image identity resolver' >/dev/null

readonly runner_runtime_stdout="$work/runner-runtime.stdout"
readonly runner_runtime_stderr="$work/runner-runtime.stderr"

run_runner_runtime() {
    local proof_action=runner-check
    if [[ "${1:-}" == runner-memory-check ]]; then
        proof_action=$1
        shift
    fi
    : > "$docker_log"
    : > "$runner_check_log"
    : > "$runner_runtime_stdout"
    : > "$runner_runtime_stderr"
    set +e
    env \
        PATH="$test_tools:$PATH" \
        XDG_RUNTIME_DIR="$work/runtime" \
        IMAGE_PLATFORM=linux/amd64 \
        RUNNER_INPUT=test_runner \
        RUNNER_INPUT_ORIGIN='command line' \
        TARGET_INPUT=cpu \
        TARGET_INPUT_ORIGIN='command line' \
        GPU_DEVICE_INPUT_ORIGIN=undefined \
        DEPLOYMENT_INPUT_ORIGIN=undefined \
        FAKE_DOCKER_LOG="$docker_log" \
        FAKE_BUILD_RETIRE_LOG="$build_retire_log" \
        FAKE_DOCKER_IMAGE_INPUT_ID="$cpu_id" \
        FAKE_DOCKER_IMAGE_REVISION="$revision" \
        FAKE_DOCKER_RUNNER_REF=test_runner \
        FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.test-runner.v1 \
        FAKE_DOCKER_RUNNER_TARGET=cpu \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_OUTPUT=$'services:\n  runner: {}\n' \
        FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider-check\nrunner\n' \
        FAKE_RUNNER_CHECK_LOG="$runner_check_log" \
        "$@" \
        "$fixture/scripts/provider-deployment.sh" "$proof_action" \
        > "$runner_runtime_stdout" 2> "$runner_runtime_stderr"
    runner_runtime_status=$?
    set -e
}

for outcome in success lost-volume lost-probe probe-failed; do
    rm -f "$work/runner-proof-state.json"
    lost=0
    [[ "$outcome" != lost-volume ]] || lost=1
    lost_probe=0
    [[ "$outcome" != lost-probe ]] || lost_probe=1
    failed_probe=0
    [[ "$outcome" != probe-failed ]] || failed_probe=1
    run_runner_runtime \
        FAKE_RUNNER_PROOF_MODE=1 \
        FAKE_RUNNER_PROOF_ENGINE="$source_root/repository_checks/fixtures/runner-proof-engine.py" \
        FAKE_RUNNER_PROOF_STATE="$work/runner-proof-state.json" \
        FAKE_RUNNER_PROOF_LOST_VOLUME="$lost" \
        FAKE_RUNNER_PROOF_LOST_PROBE="$lost_probe" \
        FAKE_RUNNER_PROOF_FAILED_PROBE="$failed_probe"
    if [[ "$outcome" == success ]]; then
        [[ "$runner_runtime_status" == 0 ]] || { cat "$runner_runtime_stderr" >&2; fail 'runner proof replacement did not complete'; }
        assert_file_contains "$runner_runtime_stdout" 'Runner composition proved:' 'runner proof replacement lost its result'
        assert_file_contains "$docker_log" 'volume rm ' 'runner proof did not remove its exact volume'
        assert_file_excludes "$docker_log" 'down --volumes' 'runner proof used broad Compose cleanup'
    elif [[ "$outcome" == probe-failed ]]; then
        [[ "$runner_runtime_status" == 17 ]] || fail 'runner proof lost the probe exit status'
        assert_file_contains "$runner_runtime_stderr" 'probe exited with status 17' 'runner proof hid the probe failure'
        assert_file_excludes "$docker_log" 'rm --force ' 'failed probe evidence was removed'
        assert_file_excludes "$docker_log" 'volume rm ' 'failed probe volume was removed'
        python3 - "$work/runner-proof-state.json" <<'PY'
import json, sys
state = json.load(open(sys.argv[1]))
assert state.get('volume') and set(state['containers']) == {'a' * 64, 'b' * 64}
PY
    else
        [[ "$runner_runtime_status" != 0 ]] || fail 'runner proof accepted a lost volume creation reply'
        assert_file_contains "$runner_runtime_stderr" 'creation outcome is uncertain' 'lost creation reply was not reported'
        assert_file_excludes "$docker_log" 'volume rm ' 'lost creation reply led to volume removal'
        assert_file_excludes "$docker_log" 'rm --force ' 'lost creation reply led to container removal'
        python3 - "$work/runner-proof-state.json" "$outcome" <<'PY'
import json, sys
state = json.load(open(sys.argv[1]))
assert state.get('volume'), 'uncertain volume was not retained'
if sys.argv[2] == 'lost-probe':
    assert set(state['containers']) == {'a' * 64, 'b' * 64}, 'uncertain probe or runner was not retained'
    assert state['containers']['a' * 64]['labels']['com.docker.compose.service'] == 'runner'
    assert state['containers']['b' * 64]['labels']['com.docker.compose.service'] == 'provider-check'
PY
    fi
done

rm -f "$work/runner-proof-state.json" "$work/runner-proof-held"
: > "$docker_log"
env PATH="$test_tools:$PATH" XDG_RUNTIME_DIR="$work/runtime" IMAGE_PLATFORM=linux/amd64 \
    RUNNER_INPUT=test_runner RUNNER_INPUT_ORIGIN='command line' \
    TARGET_INPUT=cpu TARGET_INPUT_ORIGIN='command line' GPU_DEVICE_INPUT_ORIGIN=undefined \
    DEPLOYMENT_INPUT_ORIGIN=undefined FAKE_DOCKER_LOG="$docker_log" \
    FAKE_DOCKER_IMAGE_INPUT_ID="$cpu_id" FAKE_DOCKER_IMAGE_REVISION="$revision" \
    FAKE_DOCKER_RUNNER_REF=test_runner FAKE_DOCKER_RUNNER_CONTRACT_ID=fixture.test-runner.v1 \
    FAKE_DOCKER_RUNNER_TARGET=cpu FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
    FAKE_DOCKER_COMPOSE_CONFIG_OUTPUT=$'services:\n  runner: {}\n' \
    FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT=$'provider-check\nrunner\n' \
    FAKE_RUNNER_CHECK_LOG="$runner_check_log" FAKE_RUNNER_PROOF_MODE=1 \
    FAKE_RUNNER_PROOF_ENGINE="$source_root/repository_checks/fixtures/runner-proof-engine.py" \
    FAKE_RUNNER_PROOF_STATE="$work/runner-proof-state.json" \
    FAKE_RUNNER_PROOF_HOLD_VOLUME="$work/runner-proof-held" \
    "$fixture/scripts/provider-deployment.sh" runner-check > "$runner_runtime_stdout" 2> "$runner_runtime_stderr" &
proof_pid=$!
for ((attempt=0; attempt<200; attempt++)); do
    [[ ! -e "$work/runner-proof-held" ]] || break
    sleep 0.05
done
if [[ ! -e "$work/runner-proof-held" ]]; then
    kill "$proof_pid" 2>/dev/null || :
    wait "$proof_pid" 2>/dev/null || :
    fail 'runner proof cancellation fixture did not reach volume creation'
fi
kill -TERM "$proof_pid"
status=0
wait "$proof_pid" || status=$?
[[ "$status" == 143 ]] || fail 'runner proof did not preserve the termination status'
grep -Fq 'its Docker effect remains uncertain' "$runner_runtime_stderr" || {
    cat "$runner_runtime_stderr" >&2
    fail 'runner proof cancellation hid client uncertainty'
}
if kill -0 "$(<"$work/runner-proof-held")" 2>/dev/null; then
    fail 'runner proof cancellation returned while its client still ran'
fi
assert_file_contains "$docker_log" 'volume create' 'runner proof cancellation did not reach volume creation'
assert_file_excludes "$docker_log" 'volume rm ' 'runner proof cancellation removed an uncertain volume'
python3 - "$work/runner-proof-state.json" <<'PY'
import json, sys
assert json.load(open(sys.argv[1])).get('volume'), 'cancelled volume was not retained'
PY

# Bootstrap proof exercises host orchestration with an authored engine and
# fixtures. Actual CONNECT, TLS and child behavior are qualified elsewhere.
cp -- "$source_root/repository_checks/fixtures/image-build-inputs/provider-deployment.toml" \
    "$fixture/products/default/provider-deployment.toml"
cp -- "$source_root/repository_checks/fixtures/fake-image-identity-resolver.sh" \
    "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
write_fixture products/default/deployment.toml.example \
    $'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "default"\n\n[implementations.e01]\ntarget = "cpu"\n'
write_fixture compose/provider-check.yml $'services:\n  fixture: {}\n'
write_fixture products/default/provider/proof/provider-check.compose.yml $'services: {}\n'
commit_fixture 'add provider proof host fixtures' >/dev/null

run_provider_bootstrap() {
    : > "$docker_log"
    rm -f "$work/proof-count" "$work/proof-project" "$work/route-project" "$work/proof-route-started" "$work/proof-fixture-started"
    run_named_deployment_action provider-check "$work/proof.stdout" "$work/proof.stderr" \
        DEPLOYMENT_INPUT_ORIGIN=undefined DEPLOYMENT_INPUT='' \
        RUNNER_INPUT_ORIGIN=undefined TARGET_INPUT_ORIGIN=undefined \
        FAKE_DOCKER_LOG="$docker_log" FAKE_PROVIDER_IMAGE_ID="$provider_image_id" \
        FAKE_ROUTE_CHECKOUT="$fixture" \
        FAKE_RUNNER_IMAGE_IDS="$singleton_runner_images" \
        FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY="$provider_contract_inventory" \
        FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT="$cpu_variables" \
        FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES="$provider_echo_names" \
        FAKE_DOCKER_RUNNING_CONTAINERS="$singleton_running_containers" \
        FAKE_DOCKER_CONTAINER_IMAGES="$singleton_container_images" \
        FAKE_PROOF_MODE=1 FAKE_PROOF_COUNT_PATH="$work/proof-count" \
        FAKE_PROOF_PROJECT_PATH="$work/proof-project" FAKE_VOLUME_SELECTED_PATH="$work/route-project" \
        FAKE_PROOF_ROUTE_STARTED_PATH="$work/proof-route-started" \
        FAKE_PROOF_FIXTURE_STARTED_PATH="$work/proof-fixture-started" \
        FAKE_RUNNER_CHECK_LOG="$runner_check_log" "$@"
    proof_status=$deployment_action_status
}

run_provider_bootstrap FAKE_ACL_SET_STATUS=23
[[ "$proof_status" != 0 ]] || fail 'provider proof accepted an ACL setup failure'
assert_file_contains "$work/proof.stderr" 'default ACLs could not be removed' \
    'provider proof lost the ACL setup failure'
assert_file_excludes "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture' \
    'provider proof started the fixture after ACL setup failed'

for fault in network helper identity volume volume-inspect changed-volume foreign-container duplicate-container; do
    case "$fault" in
        network) run_provider_bootstrap FAKE_PROOF_NETWORK_INTERNAL=false ;;
        helper) run_provider_bootstrap FAKE_PROOF_HELPER_STATUS=7 ;;
        identity) run_provider_bootstrap FAKE_PROOF_FIXTURE_CHANGE=1 ;;
        volume) run_provider_bootstrap FAKE_FOREIGN_VOLUME_MODE=proof ;;
        volume-inspect) run_provider_bootstrap FAKE_FOREIGN_VOLUME_MODE=proof-inspect-fail ;;
        changed-volume) run_provider_bootstrap FAKE_FOREIGN_VOLUME_MODE=proof-after-start FAKE_PROOF_FIXTURE_CHANGE_AFTER_ROUTE=1 ;;
        foreign-container) run_provider_bootstrap FAKE_PROOF_FOREIGN_CONTAINER=1 FAKE_PROOF_FIXTURE_CHANGE=1 ;;
        duplicate-container) run_provider_bootstrap FAKE_PROOF_DUPLICATE_CONTAINER=1 FAKE_PROOF_FIXTURE_CHANGE=1 ;;
    esac
    [[ "$proof_status" != 0 ]] || fail "provider proof accepted $fault bootstrap failure"
    [[ "$(<"$docker_log")" == *'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture'* ]] ||
        fail "provider proof did not reach fixture bootstrap for $fault: $(<"$work/proof.stderr")"
    assert_file_contains "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture' \
        "provider proof did not start the fixture before $fault refusal"
    assert_file_excludes "$docker_log" 'up -d --no-recreate --no-build --pull never' \
        "provider proof started remaining services after $fault failure"
    if [[ "$fault" != network ]]; then
        assert_file_contains "$docker_log" 'network inspect' \
            "provider proof did not inspect its internal network before $fault refusal"
    fi
    case "$fault" in
        network) assert_file_contains "$work/proof.stderr" 'internal project receipt' 'proof network test did not reach receipt validation' ;;
        helper) assert_file_contains "$work/proof.stderr" 'fixture route could not be rendered' 'proof helper test did not reach route rendering' ;;
        identity) assert_file_contains "$work/proof.stderr" 'fixture identity or observed address changed' 'proof identity test did not reach the second observation' ;;
        volume) assert_file_contains "$work/proof.stderr" 'ownership does not match this deployment' 'proof volume test did not reach ownership validation' ;;
        volume-inspect) assert_file_contains "$work/proof.stderr" 'Docker could not confirm its ownership' 'proof volume test did not reach failed inspection' ;;
        changed-volume)
            assert_file_contains "$docker_log" 'up -d --wait --wait-timeout 120 --no-recreate --no-build --pull never api' \
                'changed proof volume was tested before route startup'
            assert_file_contains "$work/proof.stderr" 'ownership does not match this deployment' 'changed proof volume did not reach cleanup ownership validation'
            ;;
    esac
    if [[ "$fault" == volume || "$fault" == volume-inspect || "$fault" == changed-volume ]]; then
        assert_file_excludes "$docker_log" 'compose-route.yml down --timeout 0 --volumes --remove-orphans' \
            'proof cleanup used the route-bearing snapshot after refusing a foreign volume'
    fi
    if [[ "$fault" == foreign-container || "$fault" == duplicate-container ]]; then
        fixture_start_line=$(first_file_line "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture')
        if awk -v start="$fixture_start_line" 'NR > start && / (kill|down) / {found=1} END {exit !found}' "$docker_log"; then
            fail 'foreign proof container reached kill or down during cleanup'
        fi
        assert_file_contains "$work/proof.stderr" 'unconfirmed container ownership; preserving it and fixture' \
            "$fault did not retain its fixture"
    fi
    if [[ "$fault" == network || "$fault" == helper || "$fault" == identity ]]; then
        fixture_start_line=$(first_file_line "$docker_log" 'up -d --wait --wait-timeout 120 --no-deps --no-build --pull never fixture')
        if ! awk -v start="$fixture_start_line" 'NR > start && / down --timeout 0 --volumes --remove-orphans/ {found=1} END {exit !found}' "$docker_log"; then
            fail "owned proof fixture did not reach confirmed cleanup after $fault refusal"
        fi
    fi
done

run_provider_bootstrap FAKE_DOCKER_DOWN_STATUS=7
[[ "$proof_status" != 0 ]] || fail 'provider proof accepted uncertain project cleanup'
assert_file_contains "$work/proof.stderr" 'preserving private fixture' \
    'uncertain proof cleanup did not retain its fixture'

select_two_implementation_deployment
cp -- "$source_root/scripts/resolve-image-identity.sh" "$fixture/scripts/resolve-image-identity.sh"
chmod 0755 "$fixture/scripts/resolve-image-identity.sh"
revision=$(commit_fixture 'restore product after provider proof host fixtures')

# Dirty and remove selected worktree files after capturing the revision. The
# materialized context must still come exclusively from that Git snapshot.
write_fixture models/test_runner/runner/common.py $'DIRTY=1\n'
chmod 0755 "$fixture/models/test_runner/runner/common.py"
rm "$fixture/models/test_runner/runner/targets/cpu/requirements.lock"
mkdir "$work/context"
captured_cpu_id="$(
    "$fixture/scripts/image-build-inputs.sh" materialize runner "$revision" \
        linux/amd64 test_runner cpu "$work/context"
)"
[[ "$captured_cpu_id" == "$cpu_id" ]] ||
    fail 'runner ID and materialized context disagree'
printf '%s\n' \
    models/test_runner/magnet_runner_contracts/runner_test_runner/identity.py \
    models/test_runner/runner/Dockerfile.runner \
    models/test_runner/runner/build-requirements.lock \
    models/test_runner/runner/common.py \
    models/test_runner/runner/targets/cpu/requirements.lock \
    provider-core-native-install.lock \
    provider-core-release.json \
    scripts/provider-wheel-report.py \
    scripts/runner-wheel-report.py \
    scripts/stage-wheels.py \
    shared/protocol.py \
    wheelhouse-tool-release.json > "$work/expected-paths"
find "$work/context" -mindepth 1 ! -type d -printf '%P\n' | LC_ALL=C sort \
    > "$work/actual-paths"
diff -u "$work/expected-paths" "$work/actual-paths" ||
    fail 'runner context did not contain exactly the selected target inputs'
git -C "$fixture" cat-file blob \
    "$revision:models/test_runner/runner/common.py" > "$work/expected-common"
git -C "$fixture" cat-file blob \
    "$revision:models/test_runner/runner/targets/cpu/requirements.lock" \
    > "$work/expected-lock"
[[ "$(stat -c '%a' "$work/context/models/test_runner/runner/common.py")" == 644 ]] && \
    cmp --silent "$work/expected-common" \
        "$work/context/models/test_runner/runner/common.py" && \
    cmp --silent "$work/expected-lock" \
        "$work/context/models/test_runner/runner/targets/cpu/requirements.lock" ||
    fail 'runner context did not preserve the captured Git bytes and mode'
git -C "$fixture" restore -- \
    models/test_runner/runner/build-requirements.lock \
    models/test_runner/runner/common.py \
    models/test_runner/runner/targets/cpu/requirements.lock

write_fixture unrelated.txt $'two\n'
revision=$(commit_fixture unrelated)
provider_after_unrelated=$(input_id "$revision" provider)
cpu_after_unrelated=$(input_id "$revision" runner test_runner cpu)
[[ "$provider_after_unrelated" == "$two_provider_id" && \
    "$cpu_after_unrelated" == "$cpu_id" ]] || fail \
    'unrelated revision change altered a component input ID'

write_fixture models/e_01_jvae_nmrexp/provider/binding.py $'BINDING=2\n'
revision=$(commit_fixture selected-binding)
[[ "$(input_id "$revision" provider)" != "$two_provider_id" ]] ||
    fail 'a selected binding change did not alter provider inputs'
write_fixture models/e_01_jvae_nmrexp/provider/binding.py $'BINDING=1\n'
revision=$(commit_fixture restore-binding)
[[ "$(input_id "$revision" provider)" == "$two_provider_id" ]] ||
    fail 'restoring a selected binding did not restore provider inputs'

rm "$fixture/models/other/provider/image-inputs.txt"
revision=$(commit_fixture 'remove selected binding manifest')
if input_id "$revision" provider >/dev/null 2>&1; then
    fail 'provider inputs accepted a selected implementation without a manifest'
fi
write_fixture models/other/provider/image-inputs.txt \
    $'models/other/provider/binding.py\nmodels/other/pyproject.toml\n'
revision=$(commit_fixture 'restore selected binding manifest')

write_fixture shared/protocol.py $'PROTOCOL=2\n'
revision=$(commit_fixture shared)
changed_cpu_id=$(input_id "$revision" runner test_runner cpu)
changed_cuda_id=$(input_id "$revision" runner test_runner cuda)
[[ "$(input_id "$revision" provider)" != "$provider_id" && \
    "$changed_cpu_id" != "$cpu_id" && "$changed_cuda_id" != "$cuda_id" ]] ||
    fail 'shared input change did not alter every owning component ID'

write_fixture models/test_runner/runner/targets/cpu/requirements.lock $'cpu==2 \\\n    --hash=sha256:'"${core_digest%% *}"$'\n'
revision=$(commit_fixture cpu-lock)
cpu_after_lock_id=$(input_id "$revision" runner test_runner cpu)
[[ "$cpu_after_lock_id" != "$changed_cpu_id" && \
    "$(input_id "$revision" runner test_runner cuda)" == "$changed_cuda_id" ]] ||
    fail 'one target lock altered the wrong runner input identity'

chmod 0755 "$fixture/models/test_runner/runner/targets/cpu/requirements.lock"
revision=$(commit_fixture executable-target-lock)
if input_id "$revision" runner test_runner cpu >/dev/null 2>&1; then
    fail 'executable runner target lock was accepted'
fi
chmod 0644 "$fixture/models/test_runner/runner/targets/cpu/requirements.lock"
revision=$(commit_fixture regular-target-lock)
[[ "$(input_id "$revision" runner test_runner cpu)" == "$cpu_after_lock_id" ]] ||
    fail 'restoring the runner target lock mode did not restore its identity'

chmod 0755 "$fixture/models/test_runner/runner/common.py"
revision=$(commit_fixture executable-mode)
[[ "$(input_id "$revision" runner test_runner cpu)" != "$cpu_after_lock_id" ]] ||
    fail 'Git executable intent did not affect runner input identity'
mkdir "$work/executable-context"
"$fixture/scripts/image-build-inputs.sh" materialize runner "$revision" \
    linux/amd64 test_runner cpu "$work/executable-context" >/dev/null
[[ "$(stat -c '%a' "$work/executable-context/models/test_runner/runner/common.py")" == 755 ]] ||
    fail 'runner context did not preserve executable Git intent'
[[ "$(
    "$fixture/scripts/image-build-inputs.sh" id runner "$revision" \
        linux/arm64 test_runner cpu
)" != "$(input_id "$revision" runner test_runner cpu)" ]] ||
    fail 'platform did not affect runner input identity'

write_fixture models/test_runner/runner/image-inputs.txt \
    $'models/test_runner/runner/Dockerfile.runner\nmodels/test_runner/runner/build-requirements.lock\nmodels/test_runner/runner/common.py\nmodels/test_runner/runner/targets/\nshared/protocol.py\n'
revision=$(commit_fixture target-tree)
if input_id "$revision" runner test_runner cpu >/dev/null 2>&1; then
    fail 'runner common manifest admitted the target tree'
fi

write_fixture containers/provider/image-inputs.txt \
    $'containers/provider/Dockerfile\nprovider/\nprovider/process.py\nshared/protocol.py\n'
revision=$(commit_fixture overlapping-inputs)
if input_id "$revision" provider >/dev/null 2>&1; then
    fail 'provider manifest admitted a path already selected by a tree'
fi

rm "$fixture/containers/provider/image-inputs.txt"
ln -s provider/ "$fixture/containers/provider/image-inputs.txt"
revision=$(commit_fixture symlink-manifest)
if input_id "$revision" provider >/dev/null 2>&1; then
    fail 'symlinked image input manifest was accepted'
fi

printf '%s\n' \
    'image build input identities, contexts, and deployment preview are coherent'
