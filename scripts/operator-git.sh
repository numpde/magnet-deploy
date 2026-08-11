#!/usr/bin/env bash

# Shared networkless preflight for operator-selected Git checkouts. Callers own
# which repository/revision they require; this library owns actionable
# diagnostics for ordinary checkout/history precondition failures.
#
# The functions are sourced into arbitrary operator scripts. Prefix every local
# to avoid Bash dynamic-scope collisions with caller variables, including
# caller-owned readonly names.

operator_git_error() {
    printf '%s\n' "$@" >&2
    return 2
}

require_git_checkout() {
    [[ $# -eq 2 ]] || return 2
    local operator_git__label=$1 operator_git__checkout=$2

    [[ -n "$operator_git__label" && "$operator_git__label" != *$'\n'* ]] || return 2
    [[ -n "$operator_git__checkout" ]] || {
        operator_git_error \
            "$operator_git__label checkout path is empty." \
            'Select an existing Git checkout and retry.'
        return
    }
    command -v git >/dev/null 2>&1 || {
        operator_git_error \
            "Git is required to inspect the $operator_git__label checkout." \
            'Install Git or run this operation on a host with Git available.'
        return
    }
    [[ -d "$operator_git__checkout" ]] || {
        operator_git_error \
            "$operator_git__label checkout directory is unavailable." \
            "  checkout: $operator_git__checkout" \
            'Select an existing Git checkout and retry.'
        return
    }
    GIT_NO_REPLACE_OBJECTS=1 \
        git -C "$operator_git__checkout" rev-parse --git-dir >/dev/null 2>&1 || {
        operator_git_error \
            "$operator_git__label source is not a Git checkout." \
            "  checkout: $operator_git__checkout" \
            'This operation needs Git history because it reads an exact revision, not only current worktree files.'
        return
    }
}

require_pinned_git_revision() {
    [[ $# -eq 3 || $# -eq 5 ]] || return 2
    local operator_git__label=$1 operator_git__checkout=$2 operator_git__revision=$3
    local operator_git__fetch_remote=${4:-} operator_git__fetch_ref=${5:-}

    [[ "$operator_git__revision" =~ ^[0-9a-f]{40}$ ]] || {
        operator_git_error \
            "Pinned $operator_git__label revision is not one full lowercase Git commit ID." \
            "  revision: $operator_git__revision" \
            'This is a repository configuration error; update the reviewed pin before retrying.'
        return
    }
    operator_git_require_revision_available \
        "$operator_git__label" "$operator_git__checkout" \
        "$operator_git__revision" Pinned \
        "$operator_git__fetch_remote" "$operator_git__fetch_ref"
}

require_selected_git_revision() {
    [[ $# -eq 3 || $# -eq 5 ]] || return 2
    local operator_git__label=$1 operator_git__checkout=$2 operator_git__revision=$3
    local operator_git__fetch_remote=${4:-} operator_git__fetch_ref=${5:-}

    [[ "$operator_git__revision" =~ ^[0-9a-f]{40}$ ]] || {
        operator_git_error \
            "Selected $operator_git__label revision is not one full lowercase Git commit ID." \
            "  revision: $operator_git__revision" \
            'Select one exact candidate commit before retrying.'
        return
    }
    operator_git_require_revision_available \
        "$operator_git__label" "$operator_git__checkout" \
        "$operator_git__revision" Selected \
        "$operator_git__fetch_remote" "$operator_git__fetch_ref"
}

operator_git_require_revision_available() {
    [[ $# -eq 6 ]] || return 2
    local operator_git__label=$1 operator_git__checkout=$2 operator_git__revision=$3
    local operator_git__ownership=$4 operator_git__fetch_remote=$5 operator_git__fetch_ref=$6

    require_git_checkout "$operator_git__label" "$operator_git__checkout" || return

    if GIT_NO_REPLACE_OBJECTS=1 \
        git -C "$operator_git__checkout" cat-file -e "$operator_git__revision^{commit}" >/dev/null 2>&1; then
        return 0
    fi

    local operator_git__checkout_q operator_git__remote_q operator_git__ref_q
    local operator_git__shallow=''
    printf -v operator_git__checkout_q '%q' "$operator_git__checkout"
    local -a operator_git__diagnostic=(
        "$operator_git__ownership $operator_git__label revision is not available in the selected checkout."
        "  checkout: $operator_git__checkout"
        "  revision: $operator_git__revision"
        ''
        'This operation is intentionally networkless and will not fetch sibling repositories automatically.'
    )

    if [[ -n "$operator_git__fetch_remote" && -n "$operator_git__fetch_ref" ]]; then
        printf -v operator_git__remote_q '%q' "$operator_git__fetch_remote"
        printf -v operator_git__ref_q '%q' "$operator_git__fetch_ref"
        if GIT_NO_REPLACE_OBJECTS=1 \
            git -C "$operator_git__checkout" remote get-url "$operator_git__fetch_remote" >/dev/null 2>&1; then
            operator_git__diagnostic+=(
                'Fetch the expected branch into that checkout, then retry:'
                "  git -C $operator_git__checkout_q fetch $operator_git__remote_q $operator_git__ref_q"
            )
            operator_git__shallow="$(
                GIT_NO_REPLACE_OBJECTS=1 \
                    git -C "$operator_git__checkout" rev-parse --is-shallow-repository 2>/dev/null || true
            )"
            if [[ "$operator_git__shallow" == true ]]; then
                operator_git__diagnostic+=(
                    ''
                    'This checkout is shallow. If the revision is still unavailable after that fetch:'
                    "  git -C $operator_git__checkout_q fetch --unshallow $operator_git__remote_q"
                )
            fi
        else
            operator_git__diagnostic+=(
                "The expected Git remote '$operator_git__fetch_remote' is not configured in that checkout."
                'Inspect the configured remotes:'
                "  git -C $operator_git__checkout_q remote -v"
                'Fetch the exact revision from the appropriate remote, then retry.'
            )
        fi
    else
        operator_git__diagnostic+=(
            'Fetch or otherwise make that exact commit available in the checkout, then retry.'
        )
    fi

    operator_git_error "${operator_git__diagnostic[@]}"
}
