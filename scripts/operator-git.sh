#!/usr/bin/env bash

# Shared networkless preflight for operator-selected Git checkouts. Callers own
# which repository/revision they require; this library owns actionable
# diagnostics for ordinary checkout/history precondition failures.

operator_git_error() {
    printf '%s\n' "$@" >&2
    return 2
}

require_git_checkout() {
    [[ $# -eq 2 ]] || return 2
    local label=$1 checkout=$2

    [[ -n "$label" && "$label" != *$'\n'* ]] || return 2
    [[ -n "$checkout" ]] || {
        operator_git_error \
            "$label checkout path is empty." \
            'Select an existing Git checkout and retry.'
        return
    }
    command -v git >/dev/null 2>&1 || {
        operator_git_error \
            "Git is required to inspect the $label checkout." \
            'Install Git or run this operation on a host with Git available.'
        return
    }
    [[ -d "$checkout" ]] || {
        operator_git_error \
            "$label checkout directory is unavailable." \
            "  checkout: $checkout" \
            'Select an existing Git checkout and retry.'
        return
    }
    GIT_NO_REPLACE_OBJECTS=1 \
        git -C "$checkout" rev-parse --git-dir >/dev/null 2>&1 || {
        operator_git_error \
            "$label source is not a Git checkout." \
            "  checkout: $checkout" \
            'This operation needs Git history because it reads an exact pinned revision, not only current worktree files.'
        return
    }
}

require_pinned_git_revision() {
    [[ $# -eq 3 || $# -eq 5 ]] || return 2
    local label=$1 checkout=$2 revision=$3
    local fetch_remote=${4:-} fetch_ref=${5:-}

    [[ "$revision" =~ ^[0-9a-f]{40}$ ]] || {
        operator_git_error \
            "Pinned $label revision is not one full lowercase Git commit ID." \
            "  revision: $revision" \
            'This is a repository configuration error; update the reviewed pin before retrying.'
        return
    }
    require_git_checkout "$label" "$checkout" || return

    if GIT_NO_REPLACE_OBJECTS=1 \
        git -C "$checkout" cat-file -e "$revision^{commit}" >/dev/null 2>&1; then
        return 0
    fi

    local checkout_q remote_q ref_q shallow=''
    printf -v checkout_q '%q' "$checkout"
    local -a diagnostic=(
        "Pinned $label revision is not available in the selected checkout."
        "  checkout: $checkout"
        "  revision: $revision"
        ''
        'This operation is intentionally networkless and will not fetch sibling repositories automatically.'
    )

    if [[ -n "$fetch_remote" && -n "$fetch_ref" ]]; then
        printf -v remote_q '%q' "$fetch_remote"
        printf -v ref_q '%q' "$fetch_ref"
        if GIT_NO_REPLACE_OBJECTS=1 \
            git -C "$checkout" remote get-url "$fetch_remote" >/dev/null 2>&1; then
            diagnostic+=(
                'Fetch the expected branch into that checkout, then retry:'
                "  git -C $checkout_q fetch $remote_q $ref_q"
            )
            shallow="$(
                GIT_NO_REPLACE_OBJECTS=1 \
                    git -C "$checkout" rev-parse --is-shallow-repository 2>/dev/null || true
            )"
            if [[ "$shallow" == true ]]; then
                diagnostic+=(
                    ''
                    'This checkout is shallow. If the revision is still unavailable after that fetch:'
                    "  git -C $checkout_q fetch --unshallow $remote_q"
                )
            fi
        else
            diagnostic+=(
                "The expected Git remote '$fetch_remote' is not configured in that checkout."
                'Inspect the configured remotes:'
                "  git -C $checkout_q remote -v"
                'Fetch the pinned revision from the appropriate remote, then retry.'
            )
        fi
    else
        diagnostic+=(
            'Fetch or otherwise make that exact commit available in the checkout, then retry.'
        )
    fi

    operator_git_error "${diagnostic[@]}"
}
