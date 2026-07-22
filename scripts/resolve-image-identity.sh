#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

# Validate a content-selected local tag, then return Docker's immutable image
# ID so later Compose work cannot be redirected by a concurrent retag.

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

[[ $# -ge 1 ]] ||
    fail "usage: $0 provider <local-image-reference> <image-input-id> | runner <local-image-reference> <image-input-id> <runner-target>"
readonly role=$1
case "$role" in
    provider)
        [[ $# -eq 3 ]] ||
            fail "usage: $0 provider <local-image-reference> <image-input-id>"
        ;;
    runner)
        [[ $# -eq 4 ]] ||
            fail "usage: $0 runner <local-image-reference> <image-input-id> <runner-target>"
        ;;
    *)
        fail 'image role must be provider or runner'
        ;;
esac
readonly reference=$2
readonly expected_input_id=$3
readonly expected_target=${4:-}

[[ -n "$reference" && ${#reference} -le 512 && \
    "$reference" != *[[:cntrl:]]* ]] ||
    fail 'local image reference must be 1-512 characters with no control characters'
[[ "$expected_input_id" =~ ^sha256:[0-9a-f]{64}$ ]] ||
    fail 'image input id must be sha256 followed by one full lowercase digest'
if [[ "$role" == runner ]]; then
    [[ "$expected_target" =~ ^[a-z0-9][a-z0-9_-]*$ ]] ||
        fail 'runner target must start with a lowercase letter or digit and contain only lowercase letters, digits, underscores, and hyphens'
fi

inspection_status=0
inspection="$(
    timeout --foreground --kill-after=5s 60s docker image inspect \
        --format '{{.Id}}|{{index .Config.Labels "io.magnet.image.input-id"}}|{{index .Config.Labels "org.opencontainers.image.revision"}}|{{index .Config.Labels "io.magnet.runner.target"}}' \
        "$reference"
)" || inspection_status=$?
case "$inspection_status" in
    0) ;;
    124) printf 'Cannot select the %s image: inspection timed out for %s.\n' \
            "$role" "$reference" >&2; exit 124 ;;
    137) printf 'Cannot select the %s image: inspection exceeded its deadline and was killed for %s.\n' \
            "$role" "$reference" >&2; exit 137 ;;
    130|143) exit "$inspection_status" ;;
    *) fail \
        "Cannot select the $role image: $reference is not available locally or could not be inspected." ;;
esac

[[ "$inspection" == *'|'*'|'*'|'* && "${inspection#*|*|*|}" != *'|'* && \
    "$inspection" != *$'\n'* ]] ||
    fail "Cannot select the $role image: Docker returned malformed image metadata for $reference."
readonly image_id=${inspection%%|*}
readonly remaining_metadata=${inspection#*|}
readonly observed_input_id=${remaining_metadata%%|*}
readonly provenance_and_target=${remaining_metadata#*|}
readonly observed_revision=${provenance_and_target%%|*}
readonly observed_target=${provenance_and_target#*|}
[[ "$image_id" =~ ^sha256:[0-9a-f]{64}$ ]] ||
    fail "Cannot select the $role image: Docker returned a malformed image identity for $reference."
[[ "$observed_input_id" =~ ^sha256:[0-9a-f]{64}$ ]] ||
    fail "Cannot select the $role image: $reference image-input label is missing or malformed."
[[ "$observed_input_id" == "$expected_input_id" ]] ||
    fail "Cannot select the $role image: this checkout requires inputs $expected_input_id, but $reference records $observed_input_id."
[[ "$observed_revision" =~ ^[0-9a-f]{40}$ ]] ||
    fail "Cannot select the $role image: $reference source-revision label is missing or malformed."
if [[ "$role" == runner && "$observed_target" != "$expected_target" ]]; then
    fail "Cannot select the runner image: this operation requires target $expected_target, but $reference records ${observed_target:-no runner target}."
fi

printf '%s\n' "$image_id"
