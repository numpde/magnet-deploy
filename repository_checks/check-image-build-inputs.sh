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
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
readonly fixture="$work/repo"
readonly git_template="$work/git-template"
mkdir -p "$fixture/scripts" "$git_template"
export GIT_CONFIG_NOSYSTEM=1
export GIT_CONFIG_GLOBAL=/dev/null
cp -- "$source_root/scripts/image-build-inputs.sh" \
    "$fixture/scripts/image-build-inputs.sh"
chmod 0755 "$fixture/scripts/image-build-inputs.sh"

write_fixture() {
    local path=$1 content=$2 parent=${1%/*}
    [[ "$parent" == "$path" ]] || mkdir -p -- "$fixture/$parent"
    printf '%s' "$content" > "$fixture/$path"
}

write_fixture containers/provider/Dockerfile $'FROM scratch\n'
write_fixture containers/provider/image-inputs.txt \
    $'containers/provider/Dockerfile\nprovider/\nshared/protocol.py\n'
write_fixture provider/process.py $'PROVIDER=1\n'
write_fixture models/test_runner/runner/Dockerfile.runner $'FROM scratch\n'
write_fixture models/test_runner/runner/common.py $'COMMON=1\n'
write_fixture models/test_runner/runner/image-inputs.txt \
    $'models/test_runner/runner/Dockerfile.runner\nmodels/test_runner/runner/common.py\nshared/protocol.py\n'
write_fixture models/test_runner/runner/targets/cpu/requirements.lock $'cpu==1\n'
write_fixture models/test_runner/runner/targets/cuda/requirements.lock $'cuda==1\n'
write_fixture shared/protocol.py $'PROTOCOL=1\n'
write_fixture unrelated.txt $'one\n'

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
[[ "$provider_id" == sha256:0f24f2ea5c1dcadb607f8b0a60a5891a0eaf1d7fc9e688ae4e4124c008e419bf && \
    "$cpu_id" == sha256:66694ed09eb90e74e224f7ab06b7ee4f113363a3dc25170b13b6abc3ca73b670 && \
    "$cuda_id" == sha256:fa3058ffb1472ffe40b1c2b7acb625588bd43d35ba2a9346ed7f3f28910415db ]] ||
    fail 'version-one image input identity semantics drifted'
[[ "$cpu_id" != "$cuda_id" ]] || fail 'runner target did not affect image input ID'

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
    models/test_runner/runner/Dockerfile.runner \
    models/test_runner/runner/common.py \
    models/test_runner/runner/targets/cpu/requirements.lock \
    shared/protocol.py > "$work/expected-paths"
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
    models/test_runner/runner/common.py \
    models/test_runner/runner/targets/cpu/requirements.lock

write_fixture unrelated.txt $'two\n'
revision=$(commit_fixture unrelated)
[[ "$(input_id "$revision" provider)" == "$provider_id" && \
    "$(input_id "$revision" runner test_runner cpu)" == "$cpu_id" ]] ||
    fail 'unrelated revision change altered a component input ID'

write_fixture shared/protocol.py $'PROTOCOL=2\n'
revision=$(commit_fixture shared)
changed_cpu_id=$(input_id "$revision" runner test_runner cpu)
changed_cuda_id=$(input_id "$revision" runner test_runner cuda)
[[ "$(input_id "$revision" provider)" != "$provider_id" && \
    "$changed_cpu_id" != "$cpu_id" && "$changed_cuda_id" != "$cuda_id" ]] ||
    fail 'shared input change did not alter every owning component ID'

write_fixture models/test_runner/runner/targets/cpu/requirements.lock $'cpu==2\n'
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
    $'models/test_runner/runner/Dockerfile.runner\nmodels/test_runner/runner/common.py\nmodels/test_runner/runner/targets/\nshared/protocol.py\n'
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

printf '%s\n' 'image build input identities and contexts are coherent'
