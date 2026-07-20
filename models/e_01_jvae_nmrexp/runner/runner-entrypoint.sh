#!/bin/sh
set -eu

readonly component_root=/opt/e01
readonly artifact_manifest="$component_root/runner/checkpoint-artifacts.sha256"
readonly source_manifest="$component_root/runner/magnet-closure.sha256"

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

[ -d "$component_root" ] && [ ! -L "$component_root" ] ||
    fail "expected a non-symlink component root: $component_root"
[ -f "$artifact_manifest" ] && [ ! -L "$artifact_manifest" ] ||
    fail "expected regular non-symlink checkpoint artifacts: $artifact_manifest"
[ -f "$source_manifest" ] && [ ! -L "$source_manifest" ] ||
    fail "expected a regular non-symlink source manifest: $source_manifest"

# sha256sum follows symlinks. Reject every non-file/non-directory object first;
# the read-only, non-root container then keeps verified paths stable until load.
unexpected="$(find "$component_root" -xdev ! -type d ! -type f -print -quit)"
[ -z "$unexpected" ] ||
    fail "unexpected filesystem object in the component image: $unexpected"

cd "$component_root"
# Successful verification is one lifecycle fact, not one log line per file.
# sha256sum still identifies the exact failing path when either check fails.
if ! sha256sum --check --strict --quiet -- "$source_manifest" ||
    ! sha256sum --check --strict --quiet -- "$artifact_manifest"; then
    printf '%s\n' \
        'ERROR magnet_runner.entrypoint event=component_verification_failed' >&2
    exit 2
fi
printf '%s\n' 'INFO magnet_runner.entrypoint event=component_verified'

[ "$#" -gt 0 ] || fail 'runner image requires an explicit command'
exec "$@"
