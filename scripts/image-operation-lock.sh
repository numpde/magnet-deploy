#!/usr/bin/env bash
# One canonical checkout coordinates its image consumers and retirement.
# Keep this descriptor separate from the deployment owner's fixed descriptor 9.
hold_image_operation_lock() {
    local root=$1 status=0
    exec {image_operation_lock_fd}< "$root"
    flock --shared --wait 60 "$image_operation_lock_fd" || status=$?
    if (( status != 0 )); then
        exec {image_operation_lock_fd}<&-
        printf '%s\n' 'Cannot begin image work: the checkout image lock could not be acquired. Check lock availability and retry after other image work finishes.' >&2
        return "$status"
    fi
}
