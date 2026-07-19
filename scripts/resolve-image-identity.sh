#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

[[ $# -ge 1 ]] ||
    fail "usage: $0 provider <local-image-reference> <source-revision> | runner <local-image-reference> <source-revision> <runner-target>"
readonly role=$1
case "$role" in
    provider)
        [[ $# -eq 3 ]] ||
            fail "usage: $0 provider <local-image-reference> <source-revision>"
        ;;
    runner)
        [[ $# -eq 4 ]] ||
            fail "usage: $0 runner <local-image-reference> <source-revision> <runner-target>"
        ;;
    *)
        fail 'image role must be provider or runner'
        ;;
esac
readonly reference=$2
readonly expected_revision=$3
readonly expected_target=${4:-}

[[ -n "$reference" && ${#reference} -le 512 && \
    "$reference" != *[[:cntrl:]]* ]] ||
    fail 'local image reference must be 1-512 characters with no control characters'
[[ "$expected_revision" =~ ^[0-9a-f]{40}$ ]] ||
    fail 'source revision must be one full lowercase Git commit id'
if [[ "$role" == runner ]]; then
    [[ "$expected_target" =~ ^[a-z0-9][a-z0-9_-]*$ ]] ||
        fail 'runner target must start with a lowercase letter or digit and contain only lowercase letters, digits, underscores, and hyphens'
fi

inspection="$(
    timeout --foreground --kill-after=5s 60s docker image inspect \
        --format '{{.Id}}|{{index .Config.Labels "org.opencontainers.image.revision"}}|{{index .Config.Labels "io.magnet.runner.target"}}' \
        "$reference"
)" || fail \
    "Cannot select the $role image: $reference is not available locally or could not be inspected."

[[ "$inspection" == *'|'*'|'* && "${inspection#*|*|}" != *'|'* && \
    "$inspection" != *$'\n'* ]] ||
    fail "Cannot select the $role image: Docker returned malformed image metadata for $reference."
readonly image_id=${inspection%%|*}
readonly remaining_metadata=${inspection#*|}
readonly observed_revision=${remaining_metadata%%|*}
readonly observed_target=${remaining_metadata#*|}
[[ "$image_id" =~ ^sha256:[0-9a-f]{64}$ ]] ||
    fail "Cannot select the $role image: Docker returned a malformed image identity for $reference."
[[ "$observed_revision" =~ ^[0-9a-f]{40}$ ]] ||
    fail "Cannot select the $role image: $reference source-revision label is missing or malformed."
[[ "$observed_revision" == "$expected_revision" ]] ||
    fail "Cannot select the $role image: the checkout requires $expected_revision, but $reference records $observed_revision."
if [[ "$role" == runner && "$observed_target" != "$expected_target" ]]; then
    fail "Cannot select the runner image: this operation requires target $expected_target, but $reference records ${observed_target:-no runner target}."
fi

printf '%s\n' "$image_id"
