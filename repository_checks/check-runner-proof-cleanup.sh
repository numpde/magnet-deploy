#!/usr/bin/env bash
set -euo pipefail

source_root=$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
source_file="$source_root/scripts/provider-deployment.sh"

# Extract the actual cleanup owner; the fake engine models only its I/O.
sed -n '/^retire_runner_proof_resources() {/,/^}/p' "$source_file" > "$work/owner.sh"
[[ -s "$work/owner.sh" ]] || { printf '%s\n' 'Runner proof cleanup owner is missing.' >&2; exit 1; }

cat > "$work/case.sh" <<'SH'
set -euo pipefail
runner_check_runner_id=$(printf '%064d' 1)
runner_check_probe_id=$(printf '%064d' 2)
runner_check_runner_receipt='runner-receipt'
runner_check_probe_receipt='probe-receipt'
runner_check_volume=proof-volume
runner_check_volume_receipt='original-volume-receipt'
runner_check_unknown_effect=0
[[ "$SCENARIO" != unknown ]] || runner_check_unknown_effect=1
[[ "$SCENARIO" != invalid-id ]] || runner_check_runner_id=invalid
[[ "$SCENARIO" != empty-receipt ]] || runner_check_volume_receipt=''
run_bounded() {
    shift
    printf '%s\n' "$*" >> "$TRACE"
    case "$*" in
        'docker volume inspect '* )
            [[ "$SCENARIO" != volume-inspect-error ]] || return 1
            if [[ "$SCENARIO" == changed || ( "$SCENARIO" == changed-after && -n "$(grep '^docker rm ' "$TRACE" || :)" ) ]]; then
                printf 'changed\n'
            else printf '%s\n' "$runner_check_volume_receipt"; fi ;;
        'docker ps '* )
            [[ "$SCENARIO" != census-error ]] || return 1
            if ! grep -q '^docker rm ' "$TRACE"; then
                printf '%s\n' "$runner_check_runner_id"
                [[ "$SCENARIO" == missing ]] || printf '%s\n' "$runner_check_probe_id"
                [[ "$SCENARIO" != duplicate ]] || printf '%s\n' "$runner_check_runner_id"
                [[ "$SCENARIO" != borrower ]] || printf '%064d\n' 3
            elif [[ "$SCENARIO" == post-borrower ]]; then printf '%064d\n' 3
            elif [[ "$SCENARIO" == post-census-error ]]; then return 1; fi ;;
        'docker inspect '* )
            if [[ "$SCENARIO" == inspect-error ]]; then return 1
            elif [[ "$SCENARIO" == changed-container ]]; then printf 'changed\n'
            elif [[ "${!#}" == "$runner_check_runner_id" ]]; then printf '%s\n' "$runner_check_runner_receipt"
            else printf '%s\n' "$runner_check_probe_receipt"; fi ;;
        'docker rm '* )
            [[ "$SCENARIO" != removal-failed ]] || return 1
            [[ "$SCENARIO" != second-removal-failed || "${!#}" != "$runner_check_runner_id" ]] || return 1 ;;
        'docker volume rm '* ) [[ "$SCENARIO" != volume-removal-failed ]] || return 1 ;;
        'docker volume ls '* )
            [[ "$SCENARIO" != list-error ]] || return 1
            [[ "$SCENARIO" != volume-remains ]] || printf '%s\n' "$runner_check_volume" ;;
        *) return 99 ;;
    esac
}
compose_inventory_contains() { [[ $'\n'"$1"$'\n' == *$'\n'"$2"$'\n'* ]]; }
source "$OWNER"
retire_runner_proof_resources
SH

for scenario in success unknown invalid-id empty-receipt volume-inspect-error census-error changed \
    changed-container inspect-error borrower missing duplicate removal-failed second-removal-failed \
    post-borrower post-census-error changed-after volume-removal-failed list-error volume-remains; do
    : > "$work/trace"
    status=0
    SCENARIO=$scenario TRACE="$work/trace" OWNER="$work/owner.sh" \
        bash "$work/case.sh" > "$work/out" 2> "$work/err" || status=$?
    if [[ "$scenario" == success ]]; then
        [[ "$status" == 0 ]] || { cat "$work/err" >&2; exit 1; }
        [[ $(grep -c '^docker rm ' "$work/trace") == 2 ]]
        mapfile -t removals < <(grep '^docker rm ' "$work/trace")
        [[ "${removals[0]}" == "docker rm --force $(printf '%064d' 2)" ]]
        [[ "${removals[1]}" == "docker rm --force $(printf '%064d' 1)" ]]
        grep -q '^docker volume rm proof-volume$' "$work/trace"
        last_container=$(grep -n '^docker rm ' "$work/trace" | tail -1 | cut -d: -f1)
        volume_remove=$(grep -n '^docker volume rm ' "$work/trace" | cut -d: -f1)
        (( last_container < volume_remove ))
    else
        [[ "$status" != 0 ]] || { printf 'Unsafe cleanup accepted: %s\n' "$scenario" >&2; exit 1; }
        case "$scenario" in
            removal-failed) expected_removals=1 ;;
            second-removal-failed|post-borrower|post-census-error|changed-after|volume-removal-failed|list-error|volume-remains) expected_removals=2 ;;
            *) expected_removals=0 ;;
        esac
        [[ $(grep -c '^docker rm ' "$work/trace" || :) == "$expected_removals" ]] || {
            printf 'Unexpected container removal boundary: %s\n' "$scenario" >&2; exit 1;
        }
        [[ "$scenario" == volume-remains || "$scenario" == list-error || "$scenario" == volume-removal-failed ]] || ! grep -q '^docker volume rm ' "$work/trace"
        if [[ "$scenario" == volume-remains || "$scenario" == list-error || "$scenario" == volume-removal-failed ]]; then
            [[ $(grep -c '^docker volume rm proof-volume$' "$work/trace") == 1 ]]
            last_container=$(grep -n '^docker rm ' "$work/trace" | tail -1 | cut -d: -f1)
            volume_remove=$(grep -n '^docker volume rm ' "$work/trace" | cut -d: -f1)
            (( last_container < volume_remove ))
        fi
        if [[ "$scenario" == unknown || "$scenario" == invalid-id || "$scenario" == empty-receipt || \
              "$scenario" == volume-inspect-error || "$scenario" == census-error || "$scenario" == changed || "$scenario" == missing || \
              "$scenario" == duplicate || "$scenario" == changed-container || "$scenario" == inspect-error || "$scenario" == borrower ]]; then
            ! grep -q '^docker rm ' "$work/trace"
        fi
    fi
done
printf '%s\n' 'Runner proof cleanup preserves resources when ownership or retirement is uncertain.'

sed -n '/^select_runner_proof_volume() {/,/^}/p' "$source_file" > "$work/plan-owner.sh"
[[ -s "$work/plan-owner.sh" ]] || { printf '%s\n' 'Runner proof volume admission is missing.' >&2; exit 1; }
for scenario in success foreign-name multiple network restart mount; do
    plan=$(python3 - "$scenario" <<'PY'
import json, sys
scenario = sys.argv[1]
volume = {'name': 'proof_runner-session', 'driver': 'local',
          'driver_opts': {'type': 'tmpfs', 'device': 'tmpfs', 'o': 'size=1m,uid=65532'}}
mount = {'type': 'volume', 'source': 'runner-session'}
plan = {'volumes': {'runner-session': volume}, 'services': {
    'runner': {'network_mode': 'none', 'restart': 'no', 'volumes': [mount.copy()]},
    'provider-check': {'network_mode': 'none', 'volumes': [mount.copy()]}}}
if scenario == 'foreign-name': volume['name'] = 'foreign'
if scenario == 'multiple': plan['volumes']['other'] = volume.copy()
if scenario == 'network': plan['services']['runner']['network_mode'] = 'host'
if scenario == 'restart': plan['services']['runner']['restart'] = 'always'
if scenario == 'mount': plan['services']['provider-check']['volumes'][0]['source'] = 'other'
print(json.dumps(plan))
PY
)
    status=0
    bash -c 'source "$1"; select_runner_proof_volume "$2" proof runner' _ \
        "$work/plan-owner.sh" "$plan" > "$work/out" || status=$?
    if [[ "$scenario" == success ]]; then
        [[ "$status" == 0 && "$(<"$work/out")" == $'runner-session\nproof_runner-session\nsize=1m,uid=65532' ]]
    else
        [[ "$status" != 0 ]] || { printf 'Unsafe proof volume plan accepted: %s\n' "$scenario" >&2; exit 1; }
    fi
done
printf '%s\n' 'Runner proof volume admission requires the frozen shared tmpfs plan.'
