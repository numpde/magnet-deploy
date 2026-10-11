#!/bin/sh
# Adapt E02's pre-load source/release verification to the G01 image root.
set -eu

readonly component_root=/opt/g01
readonly artifact_manifest="$component_root/runner/release/artifacts.sha256"
readonly source_manifest="$component_root/magnet-closure.sha256"

fail() {
    printf 'Cannot start G01 runner: %s\n' "$*" >&2
    exit 2
}

[ -d "$component_root" ] && [ ! -L "$component_root" ] ||
    fail "$component_root must be a directory, not a symlink."
[ -f "$artifact_manifest" ] && [ ! -L "$artifact_manifest" ] ||
    fail "the release manifest must be a regular file, not a symlink: $artifact_manifest"
[ -f "$source_manifest" ] && [ ! -L "$source_manifest" ] ||
    fail "the source manifest must be a regular file, not a symlink: $source_manifest"

# sha256sum follows symlinks. Reject every non-file/non-directory object first;
# the read-only, non-root container then keeps verified paths stable until load.
unexpected="$(find "$component_root" -xdev ! -type d ! -type f -print -quit)"
[ -z "$unexpected" ] ||
    fail "the component must contain only regular files and directories; found: $unexpected"

cd "$component_root"
# Successful verification is one lifecycle fact, not one log line per file.
# sha256sum still identifies the exact failing path when either check fails.
if ! sha256sum --check --strict --quiet -- "$source_manifest" ||
    ! sha256sum --check --strict --quiet -- "$artifact_manifest"; then
    printf '%s\n' \
        'ERROR magnet_runner.entrypoint event=component_verification_failed: source or release verification failed; model loading was not attempted.' >&2
    exit 2
fi
printf '%s\n' 'INFO magnet_runner.entrypoint event=component_verified'

[ "$#" -gt 0 ] || fail 'an explicit command is required after component verification.'
exec "$@"
