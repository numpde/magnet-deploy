#!/usr/bin/env bash

# Shared operator interaction, inventory selection and selected-engine identity
# admission. Callers retain authority for action-specific paths and effects.

operator_input_error() {
    printf '%s\n' "$@" >&2
    return 2
}

# The pinned acquisition release carries linux-idmap. Use its positively retired
# selected-engine probe for wheel selection, composition proofs and deployment
# input capture.
selected_engine_identity_map() {
    [[ $# -eq 7 ]] || return 2
    local output_name=$1 image=$2 operation=$3 host_uid=$4 host_gid=$5 target_uid=$6 target_gid=$7
    [[ "${MAGNET_DOCKER_ENDPOINT:-}" == unix:///* ]] || {
        printf 'Cannot determine %s identities: no local Docker endpoint was selected by Make.\n' "$operation" >&2
        return 2
    }
    python3 -I -S -B "$repo_root/bootstrap/acquisition/acquisition_tool/source_update.py" verify --source-dir "$repo_root/bootstrap/acquisition" || {
        printf 'Cannot determine %s identities: the pinned linux-idmap release snapshot failed verification; no probe was started.\n' "$operation" >&2
        return 2
    }
    local identity_dir identity_status=0
    local -a identity_values=()
    identity_dir=$(umask 077; mktemp -d /tmp/magnet-identity.XXXXXXXX) || return 2
    source "$repo_root/bootstrap/acquisition/acquisition_tool/owner.sh"
    acquisition_project_ids identity_values 4 "$MAGNET_DOCKER_ENDPOINT" "$image" "$identity_dir/retired" \
        --interpreter /usr/local/bin/python3 --user-uid 0 --user-gid 0 \
        --memory-bytes 67108864 --pids-limit 16 --nano-cpus 1000000000 \
        --map uid inverse "$host_uid" --map gid inverse "$host_gid" \
        --map uid forward "$target_uid" --map gid forward "$target_gid" || identity_status=$?
    if ! cmp -s "$identity_dir/retired" <(printf 'retired\n'); then
        if ! rmdir -- "$identity_dir"; then
            printf 'Cannot remove identity receipt directory %s; inspect its contents.\n' "$identity_dir" >&2
        fi
        printf 'Cannot determine %s identities: probe retirement is unconfirmed; inspect any preceding probe diagnostic.\n' "$operation" >&2
        [[ $identity_status != 0 ]] || identity_status=2
        return "$identity_status"
    fi
    if ! rm -rf -- "$identity_dir"; then
        [[ $identity_status != 0 ]] || identity_status=2
    fi
    [[ $identity_status == 0 ]] || return "$identity_status"
    local -n identity_output=$output_name
    identity_output=("${identity_values[@]}")
}

resolve_wheelhouse_input() {
    local -n wheelhouse_output=$1
    local wheelhouse_value=''
    resolve_operator_input wheelhouse_value WHEELHOUSE \
        "${WHEELHOUSE_INPUT_ORIGIN:-undefined}" "${WHEELHOUSE_INPUT:-}" || return
    [[ -n "$wheelhouse_value" ]] || {
        operator_input_error 'Cannot select WHEELHOUSE: supply a cache directory path.'
        return
    }
    wheelhouse_output=$(realpath -m -- "$wheelhouse_value")
}

resolve_network_interface() {
    local -n network_output=$1
    local -a network_choices=(system)
    local network_path network_name
    for network_path in /sys/class/net/*; do
        [[ -e "$network_path" ]] || continue
        network_name=${network_path##*/}
        [[ "$network_name" == system || "$network_name" == lo ]] || network_choices+=("$network_name")
    done
    resolve_operator_input network_output NETWORK_INTERFACE \
        "${NETWORK_INTERFACE_INPUT_ORIGIN:-undefined}" "${NETWORK_INTERFACE_INPUT:-}" "${network_choices[@]}" || return
    [[ "$network_output" == system || \
        ( "$network_output" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,14}$ && -e "/sys/class/net/$network_output" ) ]] || {
        operator_input_error 'Cannot select network routing: choose system or an available host interface.'
        return
    }
}

validate_deployment_name() {
    [[ $# -eq 1 ]] || return 2
    [[ "$1" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || {
        operator_input_error 'DEPLOYMENT must match ^[a-z0-9][a-z0-9_-]*$'
        return
    }
}

resolve_operator_input() {
    [[ $# -ge 4 ]] || return 2
    local -n resolved_output=$1
    local name=$2 origin=$3 supplied_value=$4
    shift 4
    local -a choices=("$@")

    [[ "$name" =~ ^[A-Z][A-Z0-9_]*$ ]] || return 2
    if [[ "$origin" == 'command line' ]]; then
        resolved_output=$supplied_value
        return 0
    fi

    local answer selected_choice tty_fd
    # A controlling terminal keeps prompts out of piped command data and makes
    # missing automation inputs fail instead of hanging on standard input.
    if ! { exec {tty_fd}<>/dev/tty; } 2>/dev/null; then
        printf '%s\n' \
            "$name must be set on the make command line when no interactive terminal is available." >&2
        if ((${#choices[@]} > 0)); then
            for answer in "${choices[@]}"; do
                printf '  %s=%s\n' "$name" "$answer" >&2
            done
        fi
        return 2
    fi

    if ((${#choices[@]} > 0)); then
        selected_choice="$(
            read_operator_choice "$name" "$tty_fd" "${choices[@]}"
        )" || {
            exec {tty_fd}>&-
            return
        }
        exec {tty_fd}>&-
        resolved_output=$selected_choice
        return
    else
        printf '%s: ' "$name" >&"$tty_fd"
    fi
    if ! IFS= read -r answer <&"$tty_fd"; then
        exec {tty_fd}>&-
        operator_input_error "$name input ended before a value was read"
        return
    fi
    exec {tty_fd}>&-
    resolved_output=$answer
}

# Emit the selected value instead of nesting another nameref. Bash resolves
# nameref targets dynamically across function scopes, where a helper local can
# otherwise capture the caller's output reference.
read_operator_choice() {
    [[ $# -ge 3 ]] || return 2
    local label=$1 tty_fd=$2
    shift 2
    local -a choices=("$@")
    local selection index

    printf 'Select %s:\n' "$label" >&"$tty_fd"
    for index in "${!choices[@]}"; do
        printf '  %d) %s\n' "$((index + 1))" "${choices[index]}" >&"$tty_fd"
    done
    printf 'Choice [1-%d]: ' "${#choices[@]}" >&"$tty_fd"
    IFS= read -r selection <&"$tty_fd" || {
        operator_input_error "$label input ended before a value was read"
        return
    }
    if [[ ! "$selection" =~ ^[1-9][0-9]*$ ]] || (( selection > ${#choices[@]} )); then
        operator_input_error "$label selection must be one listed number"
        return
    fi
    printf '%s\n' "${choices[selection - 1]}"
}

# provider.toml is the inventory marker, not proof that every action-specific
# configuration or secret path is ready.
require_initialized_deployment() {
    [[ $# -eq 2 ]] || return 2
    local inventory_repo_root=$1 deployment=$2
    validate_deployment_name "$deployment" || return
    local deployment_root="$inventory_repo_root/config/deployments"
    local deployment_directory="$deployment_root/$deployment"
    local marker="$deployment_directory/provider.toml"
    [[ -d "$deployment_root" && ! -L "$deployment_root" && \
        -d "$deployment_directory" && ! -L "$deployment_directory" && \
        -f "$marker" && ! -L "$marker" ]] || {
        operator_input_error \
            "Deployment $deployment is not initialized." \
            "Run: make provider/deployment/init DEPLOYMENT=$deployment" \
            'If initialization reports a conflicting path, reconcile that path first.'
        return
    }
}

list_initialized_deployments() {
    [[ $# -eq 1 ]] || return 2
    local inventory_repo_root=$1 deployment_root path name inventory
    deployment_root="$inventory_repo_root/config/deployments"
    [[ -e "$deployment_root" || -L "$deployment_root" ]] || return 0
    [[ -d "$deployment_root" && ! -L "$deployment_root" ]] || {
        operator_input_error "deployment inventory is not a regular directory: $deployment_root"
        return
    }
    inventory="$(
        find -P "$deployment_root" -mindepth 2 -maxdepth 2 \
            -type f -name provider.toml -print | sort
    )" || {
        operator_input_error "could not read deployment inventory: $deployment_root"
        return
    }
    local -a names=()
    while IFS= read -r path; do
        [[ -n "$path" ]] || continue
        name=${path%/provider.toml}
        name=${name##*/}
        validate_deployment_name "$name" || return
        names+=("$name")
    done <<< "$inventory"
    ((${#names[@]} == 0)) || printf '%s\n' "${names[@]}"
}

resolve_runner_inputs() {
    [[ $# -eq 3 ]] || return 2
    local -n resolved_runner=$1 resolved_target=$2
    local require_target=$3
    [[ "$require_target" == 0 || "$require_target" == 1 ]] || return 2

    local runner_origin=${RUNNER_INPUT_ORIGIN:-}
    local target_origin=${TARGET_INPUT_ORIGIN:-}
    local runner_value='' target_value=''
    [[ "$runner_origin" != 'command line' ]] || runner_value=${RUNNER_INPUT:-}
    [[ "$target_origin" != 'command line' ]] || target_value=${TARGET_INPUT:-}
    if [[ "$runner_origin" == 'command line' && \
        ! "$runner_value" =~ ^[a-z0-9][a-z0-9_]*$ ]]; then
        operator_input_error 'RUNNER must match ^[a-z0-9][a-z0-9_]*$'
        return
    fi
    if [[ "$require_target" == 1 && "$target_origin" == 'command line' && \
        ! "$target_value" =~ ^[a-z0-9][a-z0-9_-]*$ ]]; then
        operator_input_error 'TARGET must match ^[a-z0-9][a-z0-9_-]*$'
        return
    fi

    # Explicit automation inputs need no global discovery. The operation still
    # validates the selected runner paths that it actually consumes.
    if [[ "$runner_origin" == 'command line' && \
        ("$require_target" == 0 || "$target_origin" == 'command line') ]]; then
        resolved_runner=$runner_value
        resolved_target=$target_value
        return
    fi

    local inventory_command
    inventory_command="$(dirname -- "${BASH_SOURCE[0]}")/list-runner-targets.sh"
    [[ -f "$inventory_command" && ! -L "$inventory_command" && -x "$inventory_command" ]] || {
        operator_input_error "expected an executable non-symlink runner inventory: $inventory_command"
        return
    }
    local inventory_text pair pair_runner pair_target index
    inventory_text="$("$inventory_command")" || return
    local -a pair_runners=() pair_targets=()
    local -a runner_choices=() target_choices=()
    while IFS= read -r pair; do
        [[ "$pair" =~ ^RUNNER=([a-z0-9][a-z0-9_]*)\ TARGET=([a-z0-9][a-z0-9_-]*)$ ]] || {
            operator_input_error 'runner inventory emitted a malformed declaration'
            return
        }
        pair_runners+=("${BASH_REMATCH[1]}")
        pair_targets+=("${BASH_REMATCH[2]}")
    done <<< "$inventory_text"
    if [[ "$runner_origin" != 'command line' ]]; then
        declare -A seen_runners=()
        for index in "${!pair_runners[@]}"; do
            pair_runner=${pair_runners[index]}
            pair_target=${pair_targets[index]}
            if [[ "$require_target" == 1 && "$target_origin" == 'command line' && \
                "$target_value" != "$pair_target" ]]; then
                continue
            fi
            if [[ ! -v "seen_runners[$pair_runner]" ]]; then
                seen_runners[$pair_runner]=1
                runner_choices+=("$pair_runner")
            fi
        done
        ((${#runner_choices[@]} > 0)) || {
            operator_input_error "no declared runner matches TARGET=$target_value"
            return
        }
        resolve_operator_input \
            runner_value RUNNER "$runner_origin" '' "${runner_choices[@]}" || return
    fi

    if [[ "$require_target" == 1 && "$target_origin" != 'command line' ]]; then
        for index in "${!pair_runners[@]}"; do
            [[ "$runner_value" != "${pair_runners[index]}" ]] ||
                target_choices+=("${pair_targets[index]}")
        done
        ((${#target_choices[@]} > 0)) || {
            operator_input_error "no declared target matches RUNNER=$runner_value"
            return
        }
        resolve_operator_input \
            target_value TARGET "$target_origin" '' "${target_choices[@]}" || return
    fi

    resolved_runner=$runner_value
    resolved_target=$target_value
}
