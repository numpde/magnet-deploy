#!/usr/bin/env bash

# Shared operator interaction and runner-inventory selection. Callers retain
# authority for required inputs and domain or path validation before effects.

operator_input_error() {
    printf '%s\n' "$*" >&2
    return 2
}

resolve_operator_input() {
    [[ $# -ge 4 ]] || return 2
    local -n resolved_value=$1
    local name=$2 origin=$3 supplied_value=$4
    shift 4
    local -a choices=("$@")

    [[ "$name" =~ ^[A-Z][A-Z0-9_]*$ ]] || return 2
    if [[ "$origin" == 'command line' ]]; then
        resolved_value=$supplied_value
        return 0
    fi

    local answer index tty_fd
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
        printf 'Select %s:\n' "$name" >&"$tty_fd"
        for index in "${!choices[@]}"; do
            printf '  %d) %s\n' "$((index + 1))" "${choices[index]}" >&"$tty_fd"
        done
        printf 'Choice [1-%d]: ' "${#choices[@]}" >&"$tty_fd"
    else
        printf '%s: ' "$name" >&"$tty_fd"
    fi
    if ! IFS= read -r answer <&"$tty_fd"; then
        exec {tty_fd}>&-
        operator_input_error "$name input ended before a value was read"
        return
    fi
    exec {tty_fd}>&-
    if ((${#choices[@]} > 0)); then
        if [[ ! "$answer" =~ ^[1-9][0-9]*$ ]] || (( answer > ${#choices[@]} )); then
            operator_input_error "$name selection must be one listed number"
            return
        fi
        answer=${choices[answer - 1]}
    fi
    resolved_value=$answer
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
    local -a pairs=() pair_runners=() pair_targets=()
    local -a runner_choices=() target_choices=()
    mapfile -t pairs <<< "$inventory_text"
    for pair in "${pairs[@]}"; do
        [[ "$pair" =~ ^RUNNER=([a-z0-9][a-z0-9_]*)\ TARGET=([a-z0-9][a-z0-9_-]*)$ ]] || {
            operator_input_error 'runner inventory emitted a malformed declaration'
            return
        }
        pair_runners+=("${BASH_REMATCH[1]}")
        pair_targets+=("${BASH_REMATCH[2]}")
    done
    if [[ "$runner_origin" != 'command line' ]]; then
        declare -A seen_runners=()
        for index in "${!pairs[@]}"; do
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
            operator_input_error 'no declared runner matches the supplied TARGET'
            return
        }
        resolve_operator_input \
            runner_value RUNNER "$runner_origin" '' "${runner_choices[@]}" || return
    fi

    if [[ "$require_target" == 1 && "$target_origin" != 'command line' ]]; then
        for index in "${!pairs[@]}"; do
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
