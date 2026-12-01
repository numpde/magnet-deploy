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

image_operation_handoff_active() {
    local root=$1 fd=${IMAGE_OPERATION_HANDOFF_FD:-}
    [[ "$fd" =~ ^[0-9]+$ && "/proc/self/fd/$fd" -ef "$root" ]]
}

retire_images_after_build() {
    local root=$1 outcome=${2:-The image was prepared}
    if image_operation_handoff_active "$root"; then return 0; fi
    if python3 -B -P "$root/scripts/retire-images.py"; then :; else
        printf '%s, but obsolete-image retirement did not complete. Retry make packages/images/retire.\n' "$outcome" >&2
    fi
}

# Both wheel selection and final assembly consume this Dockerfile-owned stage.
# Stream only its fixed inputs; BuildKit never borrows the host capture tree.
prepare_installer_image() {
    local context=$1 dockerfile=$2 installer_sources=$3 receipt=$4 platform=$5
    if tar -C "$context" -cf - "$dockerfile" "$installer_sources" "${installer_sources%/acquisition_tool/installer}/type_requirements.py" | \
        timeout --foreground --kill-after=30s 10m docker --host "$MAGNET_DOCKER_ENDPOINT" build \
            --pull=false --network none --platform "$platform" --target installer \
            --iidfile "$receipt" --file "$dockerfile" -; then :; else
        return "$?"
    fi
    installer_image=$(cat -- "$receipt") || return "$?"
    if [[ ! $installer_image =~ ^sha256:[0-9a-f]{64}$ ]]; then
        printf '%s\n' 'Cannot admit the installer image: Docker did not identify the completed installer stage.' >&2
        return 2
    fi
}
