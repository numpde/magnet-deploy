#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

[[ $# -eq 3 ]] ||
    fail "usage: $0 <image-role> <local-image-reference> <source-revision>"
readonly role=$1
readonly reference=$2
readonly expected_revision=$3

[[ "$role" =~ ^[a-z][a-z-]*$ ]] ||
    fail 'image role must contain lowercase letters and hyphens'
[[ -n "$reference" && ${#reference} -le 512 && \
    "$reference" != *[[:cntrl:]]* ]] ||
    fail 'local image reference must be 1-512 characters with no control characters'
[[ "$expected_revision" =~ ^[0-9a-f]{40}$ ]] ||
    fail 'source revision must be one full lowercase Git commit id'

inspection="$(
    timeout --foreground --kill-after=5s 60s docker image inspect \
        --format '{{.Id}}|{{index .Config.Labels "org.opencontainers.image.revision"}}' \
        "$reference"
)" || fail \
    "Cannot select the $role image: $reference is not available locally or could not be inspected."

[[ "$inspection" == *'|'* && "${inspection#*|}" != *'|'* && \
    "$inspection" != *$'\n'* ]] ||
    fail "Cannot select the $role image: Docker returned malformed image metadata for $reference."
readonly image_id=${inspection%%|*}
readonly observed_revision=${inspection#*|}
[[ "$image_id" =~ ^sha256:[0-9a-f]{64}$ ]] ||
    fail "Cannot select the $role image: Docker returned a malformed image identity for $reference."
[[ "$observed_revision" =~ ^[0-9a-f]{40}$ ]] ||
    fail "Cannot select the $role image: $reference source-revision label is missing or malformed."
[[ "$observed_revision" == "$expected_revision" ]] ||
    fail "Cannot select the $role image: the checkout requires $expected_revision, but $reference records $observed_revision."

printf '%s\n' "$image_id"
