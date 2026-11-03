#!/bin/sh
set -eu

if [ -n "${FAKE_DOCKER_MARKER:-}" ]; then
    : > "$FAKE_DOCKER_MARKER"
fi
if [ -n "${FAKE_DOCKER_LOG:-}" ]; then
    printf '%s\n' "$*" >> "$FAKE_DOCKER_LOG"
fi
if [ "${FAKE_RUNNER_PROOF_MODE:-0}" = 1 ]; then
    proof_status=0
    python3 "$FAKE_RUNNER_PROOF_ENGINE" "$@" || proof_status=$?
    [ "$proof_status" -eq 90 ] || exit "$proof_status"
fi

lookup_fake_fact() {
    key=$1
    while IFS='=' read -r name value; do
        [ "$name" != "$key" ] || {
            printf '%s\n' "$value"
            return 0
        }
    done <<EOF
$2
EOF
    return 1
}

# Model only the bounded host identity probe used while freezing deployment
# inputs. The sleeping process is real so the production /proc map reader sees
# a live PID carrying the exact per-invocation token.
if [ "${1:-}" = run ] && [ -n "${FAKE_DOCKER_STATE_DIR:-}" ]; then
    probe_name= token= project= service= oneoff= checkout= deployment= operation=
    previous_argument=
    for argument in "$@"; do
        if [ "$previous_argument" = --name ]; then probe_name=$argument; fi
        case "$argument" in
            com.docker.compose.project=*) project=${argument#*=} ;;
            com.docker.compose.service=*) service=${argument#*=} ;;
            com.docker.compose.oneoff=*) oneoff=${argument#*=} ;;
            com.docker.compose.project.working_dir=*) checkout=${argument#*=} ;;
            io.magnet.deployment=*) deployment=${argument#*=} ;;
            io.magnet.operation=*) operation=${argument#*=} ;;
        esac
        token=$argument
        previous_argument=$argument
    done
    case "$probe_name" in
        *-input-identity)
            case "$*" in *' --detach '*) ;; *) exit 98 ;; esac
            [ -n "$project$service$oneoff$checkout$deployment$operation" ] || exit 98
            [ "${#token}" -eq 48 ] || exit 98
            case "$token" in *[!0-9a-f]*) exit 98 ;; esac
            [ "${FAKE_DOCKER_IDENTITY_RUN_STATUS:-0}" -eq 0 ] ||
                exit "$FAKE_DOCKER_IDENTITY_RUN_STATUS"
            probe_id=$(printf '%s' "$token" | sha256sum | cut -d ' ' -f 1)
            probe_dir="$FAKE_DOCKER_STATE_DIR/$probe_id"
            mkdir -m 0700 "$probe_dir"
            python3 -c 'import time; time.sleep(120)' "$token" \
                >/dev/null 2>&1 </dev/null &
            probe_pid=$!
            printf '%s\n' "$probe_name" > "$probe_dir/name"
            printf '%s\n' "$project" > "$probe_dir/project"
            printf '%s\n' "$service" > "$probe_dir/service"
            printf '%s\n' "$oneoff" > "$probe_dir/oneoff"
            printf '%s\n' "$checkout" > "$probe_dir/checkout"
            printf '%s\n' "$deployment" > "$probe_dir/deployment"
            printf '%s\n' "$operation" > "$probe_dir/operation"
            printf '%s\n' "$probe_pid" > "$probe_dir/pid"
            printf '%s\n' "$probe_id"
            exit 0
            ;;
    esac
fi

if [ "${1:-}" = inspect ] && [ "${3:-}" = '{{.Id}} {{.State.Status}} {{.State.Pid}}' ] && \
   [ -n "${FAKE_DOCKER_STATE_DIR:-}" ]; then
    probe_dir="$FAKE_DOCKER_STATE_DIR/${4:-}"
    [ -d "$probe_dir" ] || exit 1
    printf '%s running %s\n' "${4:-}" "$(cat "$probe_dir/pid")"
    exit 0
fi

if [ "${1:-}" = ps ] && [ -n "${FAKE_DOCKER_STATE_DIR:-}" ]; then
    probe_name=
    ps_format=
    previous_argument=
    for argument in "$@"; do
        if [ "$previous_argument" = --filter ]; then
            case "$argument" in name=^/*\$) probe_name=${argument#name=^/}; probe_name=${probe_name%\$} ;; esac
        elif [ "$previous_argument" = --format ]; then
            ps_format=$argument
        fi
        previous_argument=$argument
    done
    if [ -n "$probe_name" ]; then
        for probe_dir in "$FAKE_DOCKER_STATE_DIR"/*; do
            [ -d "$probe_dir" ] || continue
            [ "$(cat "$probe_dir/name")" = "$probe_name" ] || continue
            if [ "$ps_format" = '{{.ID}}\t{{.Names}}\t{{.Label "com.docker.compose.project"}}\t{{.Label "com.docker.compose.service"}}\t{{.Label "com.docker.compose.oneoff"}}\t{{.Label "com.docker.compose.project.working_dir"}}\t{{.Label "io.magnet.deployment"}}\t{{.Label "io.magnet.operation"}}' ]; then
                printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
                    "${probe_dir##*/}" "$(cat "$probe_dir/name")" \
                    "$(cat "$probe_dir/project")" "$(cat "$probe_dir/service")" \
                    "$(cat "$probe_dir/oneoff")" "$(cat "$probe_dir/checkout")" \
                    "$(cat "$probe_dir/deployment")" "$(cat "$probe_dir/operation")"
            elif [ "${2:-}" = -aq ]; then
                printf '%s\n' "${probe_dir##*/}"
            fi
            exit 0
        done
        exit 0
    fi
fi

if [ "${1:-}" = rm ] && [ "${2:-}" = -f ] && [ -n "${FAKE_DOCKER_STATE_DIR:-}" ]; then
    probe_dir="$FAKE_DOCKER_STATE_DIR/${3:-}"
    if [ -d "$probe_dir" ]; then
        probe_pid=$(cat "$probe_dir/pid")
        kill "$probe_pid" 2>/dev/null || true
        wait "$probe_pid" 2>/dev/null || true
        rm -rf "$probe_dir"
    fi
    exit 0
fi

# The installed helper is opaque here; this fixture observes the real host
# grants and supplies its output contract without importing product code.
if [ "${1:-}" = run ]; then
    case " $* " in
        *' /input/report.py '*)
            case " $* " in
                *runner-wheel-report.py*) printf '{"build":{},"science":{},"sdk":{}}\n' ;;
                *) printf '{}\n' ;;
            esac
            exit "${FAKE_PROVIDER_REPORT_STATUS:-0}"
            ;;
        *'/provider_process_fixture.py init /out '*)
            proof_output=
            for argument in "$@"; do
                case "$argument" in *:/out) proof_output=${argument%:/out} ;; esac
            done
            [ -n "$proof_output" ] || exit 88
            mkdir -p "$proof_output/provider/implementations" "$proof_output/provider/secrets" "$proof_output/peer"
            for path in provider/provider.toml provider/provider.signing.private.json provider/server-a-ca.crt provider/implementations/e01.toml peer/server.crt peer/server.key; do
                printf 'fixture\n' > "$proof_output/$path"
            done
            exit 0
            ;;
        *'/provider_route_fixture.py '*)
            [ "${FAKE_PROOF_HELPER_STATUS:-0}" -eq 0 ] || exit "$FAKE_PROOF_HELPER_STATUS"
            proof_output=
            for argument in "$@"; do
                case "$argument" in *:/out) proof_output=${argument%:/out} ;; esac
            done
            [ -n "$proof_output" ] || exit 88
            printf 'fixture route policy\n' > "$proof_output/provider/provider.route.toml"
            printf '{"services":{}}\n' > "$proof_output/route.compose.json"
            exit 0
            ;;
    esac
    helper_action=
    previous_argument=
    runtime_bundle=
    freeze_index=0
    for argument in "$@"; do
        [ "$previous_argument" != provider-inputs ] || helper_action=$argument
        if [ "$helper_action" = freeze ]; then
            freeze_index=$((freeze_index + 1))
            [ "$freeze_index" -ne 6 ] || runtime_bundle=$argument
        fi
        previous_argument=$argument
    done
    if [ -n "$helper_action" ]; then
        api_source= policy_source= config_output= secrets_output=
        credential_source= ca_source= capture_output=
        for argument in "$@"; do
            case "$argument" in
                type=bind,src=*,dst=*)
                    source=${argument#type=bind,src=}
                    source=${source%%,dst=*}
                    target=${argument#*,dst=}
                    target=${target%%,*}
                    case "$target" in
                        /input/provider-api.toml) api_source=$source ;;
                        /input/provider-policy.toml) policy_source=$source ;;
                        /output/config) config_output=$source ;;
                        /output/secrets) secrets_output=$source ;;
                        /output) capture_output=$source ;;
                        "/grants${FAKE_DELIVERY_CREDENTIAL:-}") credential_source=$source ;;
                        "/grants${FAKE_DELIVERY_CA:-}") ca_source=$source ;;
                        *) printf '%s\n' 'unexpected helper mount destination' >&2; exit 96 ;;
                    esac
                    ;;
            esac
        done
        if [ "$helper_action" != finalize ]; then
            [ -n "$api_source" ] || exit 95
            [ "$(cat "$api_source")" = 'definition = "captured"' ] || exit 94
        fi
        if [ "$helper_action" = capture ]; then
            [ -n "$policy_source" ] && [ -n "$capture_output" ] || exit 93
            [ -z "$credential_source$ca_source$config_output$secrets_output" ] || exit 93
            cp "$policy_source" "$capture_output/provider-policy.toml"
            cp "$api_source" "$capture_output/provider-api.toml"
            chmod 0600 "$capture_output/provider-policy.toml" "$capture_output/provider-api.toml"
        elif [ "$helper_action" = paths ]; then
            [ -z "$credential_source$ca_source$config_output$secrets_output$policy_source" ] || exit 93
            printf '%s\0%s\0' "$FAKE_DELIVERY_CA" "$FAKE_DELIVERY_CREDENTIAL"
            if [ "${FAKE_DELIVERY_MUTATE_DEFINITION:-0}" = 1 ]; then
                printf '%s\n' 'definition = "changed"' > "$FAKE_DELIVERY_DEFINITION"
            fi
        elif [ "$helper_action" = freeze ]; then
            [ "$credential_source" = "$FAKE_DELIVERY_CREDENTIAL" ] || exit 92
            [ "$ca_source" = "$FAKE_DELIVERY_CA" ] || exit 91
            [ "${FAKE_DELIVERY_FREEZE_STATUS:-0}" = 0 ] || exit "$FAKE_DELIVERY_FREEZE_STATUS"
            cp "$policy_source" "$config_output/provider.toml"
            cp "$credential_source" "$secrets_output/provider.signing.private.json"
            cp "$ca_source" "$config_output/server-a-ca.crt"
            printf '{"services":{"provider":{"group_add":["65531"],"volumes":[{"type":"volume","source":"fixture-proxy-socket","target":"/run/nmr-api-proxy","read_only":true,"volume":{"nocopy":true}},{"type":"volume","source":"fixture-outbox-socket","target":"/run/nmr-api-outbox","read_only":true,"volume":{"nocopy":true}},{"type":"bind","source":"%s/config/server-a-ca.crt","target":"/run/config/magnet-provider/server-a-ca.crt","read_only":true}]}},"volumes":{"fixture-proxy-socket":{"external":true,"name":"fixture-proxy-socket"},"fixture-outbox-socket":{"external":true,"name":"fixture-outbox-socket"}}}\n' "$runtime_bundle" > "$config_output/delivery.compose.json"
            cp "$config_output/delivery.compose.json" "$config_output/validation-route.compose.json"
        elif [ "$helper_action" = finalize ]; then
            [ -n "$config_output$secrets_output" ] || exit 93
            [ -f "$config_output/provider.toml" ] && [ -f "$secrets_output/provider.signing.private.json" ] || exit 93
            chmod 0400 "$config_output/provider.toml" "$secrets_output/provider.signing.private.json"
            [ ! -f "$config_output/server-a-ca.crt" ] || chmod 0400 "$config_output/server-a-ca.crt"
            if [ -d "$config_output/implementations" ]; then
                find "$config_output/implementations" -maxdepth 1 -type f -name '*.toml' -exec chmod 0400 {} +
            fi
            find "$secrets_output" -type f -exec chmod 0400 {} +
        else
            exit 90
        fi
        exit 0
    fi
fi

if [ "${1:-}" = image ] && [ "${2:-}" = inspect ]; then
    if [ "${FAKE_DOCKER_IMAGE_INSPECT_STATUS:-0}" -ne 0 ]; then
        exit "$FAKE_DOCKER_IMAGE_INSPECT_STATUS"
    fi
    inspected_reference=
    for argument in "$@"; do
        inspected_reference=$argument
    done
    case " $* " in
        *'io.magnet.image.wheel-selection-id'*)
            printf 'sha256:%064d\n' 0
            exit 0
            ;;
        *'io.magnet.provider.contract-inventory.v2'*)
            printf '%s__end__\n' \
                "${FAKE_DOCKER_PROVIDER_CONTRACT_INVENTORY:-}"
            exit 0
            ;;
    esac
    if [ "${FAKE_DOCKER_PROBE_IMAGE_REFERENCE:-magnet-deploy/python-unit-test:local}" = "$inspected_reference" ]; then
        printf '%s\n' "${FAKE_DOCKER_PROBE_IMAGE_ID:-sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb}"
        exit 0
    fi
    printf '%s|%s|%s|%s|%s|%s\n' \
        "${FAKE_DOCKER_IMAGE_ID-sha256:0000000000000000000000000000000000000000000000000000000000000001}" \
        "${FAKE_DOCKER_IMAGE_INPUT_ID-sha256:0000000000000000000000000000000000000000000000000000000000000003}" \
        "${FAKE_DOCKER_IMAGE_REVISION-0000000000000000000000000000000000000002}" \
        "${FAKE_DOCKER_RUNNER_REF-}" \
        "${FAKE_DOCKER_RUNNER_CONTRACT_ID-}" \
        "${FAKE_DOCKER_RUNNER_TARGET-}"
    exit 0
fi

if [ "${1:-}" = inspect ] && [ "${FAKE_ROUTE_INSPECTION+set}" = set ]; then
    case "${3:-}" in
        *'org.nmr-provider-tools.route-role'*)
            [ "${FAKE_ROUTE_INSPECTION_STATUS:-0}" -eq 0 ] || exit "$FAKE_ROUTE_INSPECTION_STATUS"
            case "${3:-}" in *'\t'*) exit 86 ;; esac
            tab=$(printf '\t')
            case "${3:-}" in *"$tab"*) ;; *) exit 86 ;; esac
            printf '%s\n' "$FAKE_ROUTE_INSPECTION"
            exit 0
            ;;
    esac
fi

if [ "${1:-}" = network ] && [ "${2:-}" = inspect ]; then
    case "${4:-}" in *'\t'*) exit 86 ;; esac
    tab=$(printf '\t')
    case "${4:-}" in *"$tab"*) ;; *) exit 86 ;; esac
    [ "${FAKE_PROOF_NETWORK_STATUS:-0}" -eq 0 ] || exit "$FAKE_PROOF_NETWORK_STATUS"
    printf '%s\t%s\t%s\t%s\n' \
        'cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc' \
        "${FAKE_PROOF_NETWORK_INTERNAL:-true}" "$(cat "$FAKE_PROOF_PROJECT_PATH")" default
    exit 0
fi

if [ "${1:-}" = inspect ]; then
    case "${3:-}" in
        '{{.Image}}')
            if [ "${FAKE_PROOF_MODE:-0}" = 1 ] && [ "${4:-}" = aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa ]; then
                printf '%s\n' "${FAKE_DOCKER_PROBE_IMAGE_ID:-sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb}"
                exit 0
            fi
            ;;
        *'.NetworkSettings.Networks'*)
            printf '%s\n' "${FAKE_PROOF_FIXTURE_IP:-172.19.0.2}"
            exit 0
            ;;
        *'.State.ExitCode'*)
            if [ "${4:-}" = ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff ]; then
                printf '%s\texited\t0\tfalse\n' "$FAKE_PROVIDER_IMAGE_ID"
                exit 0
            fi
            ;;
    esac
fi

stop_state_format=$(printf '{{.State.Status}}\t{{.State.ExitCode}}\t{{.State.OOMKilled}}')
if [ "${1:-}" = inspect ] && [ "${3:-}" = "$stop_state_format" ]; then
    if [ "${FAKE_DOCKER_STOPPED_STATE_BY_ID+set}" = set ]; then
        lookup_fake_fact "${4:-}" "$FAKE_DOCKER_STOPPED_STATE_BY_ID"
    elif [ "${FAKE_DOCKER_STOPPED_STATE_OUTPUT+set}" = set ]; then
        printf '%s\n' "$FAKE_DOCKER_STOPPED_STATE_OUTPUT"
    else
        printf 'exited\t0\tfalse\n'
    fi
    exit "${FAKE_DOCKER_INSPECT_STATUS:-0}"
fi

if [ "${1:-}" = inspect ] && [ "${FAKE_DOCKER_CONTAINER_IMAGES+set}" = set ]; then
    inspected_container=
    for argument in "$@"; do
        inspected_container=$argument
    done
    if [ "$inspected_container" = dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd ]; then
        printf '%s\n' "${FAKE_PROVIDER_IMAGE_ID:-sha256:0000000000000000000000000000000000000000000000000000000000000001}"
        exit "${FAKE_DOCKER_INSPECT_STATUS:-0}"
    fi
    if ! lookup_fake_fact \
        "$inspected_container" "$FAKE_DOCKER_CONTAINER_IMAGES"; then
        printf '%s\n' "unexpected fake container identity: $inspected_container" >&2
        exit 97
    fi
    exit "${FAKE_DOCKER_INSPECT_STATUS:-0}"
fi

if [ "${1:-}" = build ]; then
    previous=
    for argument in "$@"; do
        if [ "$previous" = --iidfile ]; then
            printf '%s' "${FAKE_DOCKER_IMAGE_ID:-sha256:0000000000000000000000000000000000000000000000000000000000000001}" > "$argument"
            cat >/dev/null
        fi
        previous=$argument
    done
    if [ -n "${FAKE_MUTATE_PATH:-}" ]; then
        printf '\n# concurrent drift\n' >> "$FAKE_MUTATE_PATH"
    fi
    exit "${FAKE_DOCKER_BUILD_STATUS:-0}"
fi

if [ "${1:-}" = tag ]; then
    exit "${FAKE_DOCKER_TAG_STATUS:-0}"
fi

if [ "${1:-}" = ps ]; then
    case " $* " in
        *" --filter volume=${FAKE_OLD_API_VOLUME:-__absent__} "*)
            [ "${FAKE_OLD_API_BORROWER:-0}" != 1 ] || printf '%064d\n' 1
            exit "${FAKE_OLD_API_BORROWER_STATUS:-0}"
            ;;
    esac
    ps_format=
    previous_argument=
    for argument in "$@"; do
        if [ "$previous_argument" = --format ]; then
            ps_format=$argument
            break
        fi
        previous_argument=$argument
    done
    case " $* " in
        *'label=com.docker.compose.project='*)
            if [ "${FAKE_PROOF_MODE:-0}" = 1 ] && [ -f "${FAKE_PROOF_FIXTURE_STARTED_PATH:-/nonexistent}" ]; then
                case "$ps_format" in
                    '{{.ID}}\t{{.Label "com.docker.compose.service"}}\t{{.Label "com.docker.compose.project"}}\t{{.Label "com.docker.compose.project.working_dir"}}\t{{.Label "io.magnet.deployment"}}\t{{.Label "com.docker.compose.oneoff"}}')
                        project=$(cat "$FAKE_PROOF_PROJECT_PATH")
                        service=fixture
                        [ "${FAKE_PROOF_FOREIGN_CONTAINER:-0}" != 1 ] || service=foreign
                        printf '%s\t%s\t%s\t%s\t%s\tFalse\n' \
                            'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa' \
                            "$service" "$project" "$FAKE_ROUTE_CHECKOUT" "$project"
                        if [ "${FAKE_PROOF_DUPLICATE_CONTAINER:-0}" = 1 ]; then
                            printf '%s\tfixture\t%s\t%s\t%s\tFalse\n' \
                                'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee' \
                                "$project" "$FAKE_ROUTE_CHECKOUT" "$project"
                        fi
                        exit 0
                        ;;
                esac
            fi
            ;;
    esac
    case " $* " in
        *'label=com.docker.compose.project=magnet-deploy-provider-test-67656e65726174696f6e2d'*)
            case " $* " in
                *'67656e65726174696f6e2d6f727068616e'*)
                    [ "${FAKE_VALIDATION_INSPECTION_STATUS:-0}" -eq 0 ] || exit "$FAKE_VALIDATION_INSPECTION_STATUS"
                    if [ "${FAKE_VALIDATION_ORPHAN:-0}" = 1 ]; then
                        printf '%s\n' 'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee'
                        exit 0
                    fi
                    ;;
            esac
            if [ "${FAKE_VALIDATION_FOREIGN:-0}" = 1 ]; then
                case "$ps_format" in
                    '') printf '%s\n' 'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee' ;;
                    '{{.Label "com.docker.compose.service"}}\t{{.Label "com.docker.compose.oneoff"}}\t{{.ID}}\t{{.Label "com.docker.compose.project.working_dir"}}\t{{.Label "io.magnet.deployment"}}')
                        printf 'foreign\tFalse\t%s\t%s\ttest\n' 'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee' "$FAKE_ROUTE_CHECKOUT"
                        ;;
                    '{{.ID}}\t{{.Label "com.docker.compose.service"}}\t{{.Label "org.nmr-provider-tools.route-role"}}\t{{.Label "org.nmr-provider-tools.binding"}}')
                        printf '%s\tforeign\tunexpected\tfixture\n' 'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee'
                        ;;
                esac
            fi
            exit 0
            ;;
        *" label=com.docker.compose.service=provider "*)
            if [ "$ps_format" = '{{.ID}}\t{{.State}}' ]; then
                printf '%s' "${FAKE_DOCKER_PROVIDER_STATE_OUTPUT:-}"
                exit 0
            fi
            ;;
    esac
    case " $* " in
        *" label=com.docker.compose.project="*)
            [ "${FAKE_DOCKER_PS_STATUS:-0}" -eq 0 ] ||
                exit "$FAKE_DOCKER_PS_STATUS"
            printf '%s' "${FAKE_DOCKER_PS_OUTPUT:-}"
            ;;
        *)
            [ "${FAKE_DOCKER_CANDIDATE_STATUS:-0}" -eq 0 ] ||
                exit "$FAKE_DOCKER_CANDIDATE_STATUS"
            printf '%s' "${FAKE_DOCKER_CANDIDATE_OUTPUT:-}"
            ;;
    esac
    exit 0
fi

if [ "${1:-}" = volume ] && [ "${2:-}" = ls ]; then
    [ "${FAKE_DOCKER_VOLUME_STATUS:-0}" -eq 0 ] ||
        exit "$FAKE_DOCKER_VOLUME_STATUS"
    if [ -n "${FAKE_OLD_API_VOLUME:-}" ] && [ "${4:-}" = '{{.Name}}' ]; then
        case " $* " in
            *'label=com.docker.compose.project='*) ;;
            *)
                [ -e "$FAKE_OLD_API_REMOVED" ] || printf '%s\n' "$FAKE_OLD_API_VOLUME"
                exit 0
                ;;
        esac
    fi
    case " $* " in
        *'label=com.docker.compose.project=magnet-deploy-provider-test-67656e65726174696f6e2d'*) exit 0 ;;
    esac
    if [ "${FAKE_FOREIGN_VOLUME_MODE:-}" != '' ] && [ "${4:-}" = '{{.Name}}' ]; then
        selected=$(cat "$FAKE_VOLUME_SELECTED_PATH")
        case "${FAKE_FOREIGN_VOLUME_MODE}:$selected" in
            validation:*-67656e65726174696f6e2d*|production:magnet-deploy-provider-test|proof:*)
                printf '%s-route-fixture\n' "$selected"
                ;;
            proof-inspect-fail:*) printf '%s-route-fixture\n' "$selected" ;;
            proof-after-start:*)
                [ ! -f "$FAKE_PROOF_ROUTE_STARTED_PATH" ] || printf '%s-route-fixture\n' "$selected"
                ;;
        esac
        exit 0
    fi
    printf '%s' "${FAKE_DOCKER_VOLUME_OUTPUT:-}"
    exit 0
fi

if [ "${1:-}" = volume ] && [ "${2:-}" = inspect ]; then
    if [ "${4:-}" = '{{.Name}}' ]; then
        [ "${FAKE_SHARED_VOLUME_MISSING:-}" != "${5:-}" ] || exit 1
        if [ "${FAKE_SHARED_VOLUME_DISAPPEARS:-}" = "${5:-}" ] && \
            grep -q ' validate-startup ' "$FAKE_DOCKER_LOG"; then exit 1; fi
        printf '%s\n' "${5:-}"
        exit 0
    fi
    if [ -n "${FAKE_OLD_API_VOLUME:-}" ] && [ "${5:-}" = "$FAKE_OLD_API_VOLUME" ]; then
        [ "${FAKE_OLD_API_INSPECT_STATUS:-0}" -eq 0 ] || exit "$FAKE_OLD_API_INSPECT_STATUS"
        created=fixture-created
        if [ "${FAKE_OLD_API_SWAP:-0}" = 1 ]; then
            if [ -e "$FAKE_OLD_API_INSPECTED" ]; then
                created=fixture-replaced
            else
                : > "$FAKE_OLD_API_INSPECTED"
            fi
        fi
        printf '%s\troute\ttest\tlocal\t{}\t%s\n' "${FAKE_OLD_API_OWNER:-magnet-deploy-provider-test}" "$created"
        exit 0
    fi
    case "${4:-}" in *'\t'*) exit 86 ;; esac
    tab=$(printf '\t')
    case "${4:-}" in *"$tab"*) ;; *) exit 86 ;; esac
    [ "${FAKE_FOREIGN_VOLUME_MODE:-}" != proof-inspect-fail ] || exit 7
    printf 'foreign-project\tforeign-volume\tforeign\n'
    exit 0
fi

if [ "${1:-}" = volume ] && [ "${2:-}" = rm ]; then
    if [ -n "${FAKE_OLD_API_VOLUME:-}" ] && [ "${3:-}" = "$FAKE_OLD_API_VOLUME" ]; then
        if [ "${FAKE_DOCKER_VOLUME_RM_STATUS:-0}" -ne 0 ] && [ "${FAKE_OLD_API_REMOVE_AFTER:-0}" != 1 ]; then
            exit "$FAKE_DOCKER_VOLUME_RM_STATUS"
        fi
        : > "$FAKE_OLD_API_REMOVED"
    fi
    exit "${FAKE_DOCKER_VOLUME_RM_STATUS:-0}"
fi

if [ "${1:-}" = exec ]; then
    [ "${FAKE_DOCKER_EXEC_STATUS:-0}" -eq 0 ] ||
        exit "$FAKE_DOCKER_EXEC_STATUS"
    printf '%s' "${FAKE_DOCKER_EXEC_OUTPUT:-}"
    exit 0
fi

if [ "${1:-}" = logs ]; then
    printf '%s' "${FAKE_DOCKER_LOGS_OUTPUT:-}"
    exit "${FAKE_DOCKER_LOGS_STATUS:-0}"
fi

if [ "${1:-}" = wait ]; then
    printf '%s\n' "${FAKE_DOCKER_WAIT_OUTPUT:-72}"
    exit "${FAKE_DOCKER_WAIT_STATUS:-0}"
fi

if [ "${1:-}" = compose ]; then
    case " $* " in
        *' ps -q --no-trunc --all fixture'*)
            count=0
            [ ! -f "$FAKE_PROOF_COUNT_PATH" ] || count=$(cat "$FAKE_PROOF_COUNT_PATH")
            count=$((count + 1))
            printf '%s' "$count" > "$FAKE_PROOF_COUNT_PATH"
            if { [ "${FAKE_PROOF_FIXTURE_CHANGE:-0}" = 1 ] && [ "$count" -gt 1 ]; } || \
               { [ "${FAKE_PROOF_FIXTURE_CHANGE_AFTER_ROUTE:-0}" = 1 ] && [ "$count" -gt 2 ]; }; then
                printf '%s\n' 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'
            else
                printf '%s\n' 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
            fi
            exit 0
            ;;
        *' ps -q --no-trunc --all api-init'*)
            printf '%s\n' 'ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff'
            exit 0
            ;;
        *" ps -q runner "*)
            printf '%s\n' "${FAKE_DOCKER_RUNNER_CONTAINER_ID:-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa}"
            exit "${FAKE_DOCKER_COMPOSE_PS_STATUS:-0}"
            ;;
        *" ps -q --no-trunc --status running "*)
            service=
            for argument in "$@"; do
                service=$argument
            done
            if [ "$service" = api ]; then
                printf '%s\n' dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd
                exit "${FAKE_DOCKER_COMPOSE_PS_STATUS:-0}"
            fi
            lookup_fake_fact "$service" "${FAKE_DOCKER_RUNNING_CONTAINERS:-}" || exit 97
            exit "${FAKE_DOCKER_COMPOSE_PS_STATUS:-0}"
            ;;
        *" config --variables "*)
            printf '%s' "${FAKE_DOCKER_COMPOSE_VARIABLES_OUTPUT:-}"
            exit "${FAKE_DOCKER_COMPOSE_VARIABLES_STATUS:-0}"
            ;;
        *" config --services "*)
            printf '%s' "${FAKE_DOCKER_COMPOSE_SERVICES_OUTPUT:-}"
            exit "${FAKE_DOCKER_COMPOSE_SERVICES_STATUS:-0}"
            ;;
        *" config --volumes "*)
            printf '%s' "${FAKE_DOCKER_COMPOSE_VOLUMES_OUTPUT:-}"
            exit "${FAKE_DOCKER_COMPOSE_VOLUMES_STATUS:-0}"
            ;;
        *" config --format json "*)
            [ "${FAKE_DOCKER_COMPOSE_CONFIG_JSON_STATUS:-0}" -eq 0 ] || exit "$FAKE_DOCKER_COMPOSE_CONFIG_JSON_STATUS"
            case " $* " in
                *'/generation-retire/compose.yml '* )
                    if [ -n "${FAKE_OLD_API_VOLUME:-}" ]; then
                        printf '{"services":{"api":{"image":"%s","depends_on":{"api-init":{"condition":"service_completed_successfully"}},"labels":{"org.nmr-provider-tools.route":"magnet-deploy-provider-test","org.nmr-provider-tools.route-role":"proxy","org.nmr-provider-tools.binding":"old","io.magnet.deployment":"test"},"volumes":[{"type":"volume","source":"route","target":"/route"}]},"api-init":{"image":"%s","labels":{"org.nmr-provider-tools.route":"magnet-deploy-provider-test","org.nmr-provider-tools.route-role":"initializer","org.nmr-provider-tools.binding":"old","io.magnet.deployment":"test"},"volumes":[{"type":"volume","source":"route","target":"/route"}]}},"volumes":{"route":{"name":"%s","labels":{"io.magnet.deployment":"test"}}}}\n' "$FAKE_PROVIDER_IMAGE_ID" "$FAKE_PROVIDER_IMAGE_ID" "$FAKE_OLD_API_VOLUME"
                        exit 0
                    fi
                    ;;
            esac
            project= previous=
            for argument in "$@"; do
                [ "$previous" != -p ] || project=$argument
                previous=$argument
            done
            [ -z "${FAKE_VOLUME_SELECTED_PATH:-}" ] || printf '%s' "$project" > "$FAKE_VOLUME_SELECTED_PATH"
            [ -z "${FAKE_PROOF_PROJECT_PATH:-}" ] || printf '%s' "$project" > "$FAKE_PROOF_PROJECT_PATH"
            condition=service_completed_successfully
            [ "${FAKE_ROUTE_BAD_DEPENDENCY:-0}" != 1 ] || condition=service_started
            deployment=test
            [ "${FAKE_PROOF_MODE:-0}" != 1 ] || deployment=$project
            case " $* " in
                *'/generation-status/compose.yml '*) ;;
                *)
                    if [ "${FAKE_PROOF_MODE:-0}" != 1 ]; then
                        retained=
                        [ -z "${FAKE_CURRENT_EXTERNAL_VOLUME:-}" ] || retained="\"retained\":{\"name\":\"$FAKE_CURRENT_EXTERNAL_VOLUME\",\"external\":true},"
                        printf '{"services":{"provider":{}},"volumes":{%s"proxy":{"name":"fixture-proxy-socket","external":true},"outbox":{"name":"fixture-outbox-socket","external":true}}}\n' "$retained"
                        exit 0
                    fi
                    ;;
            esac
            proof_services=
            if [ "${FAKE_PROOF_MODE:-0}" = 1 ]; then
                proof_services='"fixture":{"image":"sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"},'
            fi
            volumes="\"route\":{\"name\":\"$project-route-fixture\",\"labels\":{\"io.magnet.deployment\":\"$deployment\"}},"
            if [ "${FAKE_PROOF_MODE:-0}" = 1 ]; then
                case " $* " in *'/compose-route.yml '*|*'/compose-fault.yml '*) ;; *) volumes= ;; esac
            fi
            printf '{"networks":{"default":{"name":"fixture-proof-default"}},"services":{%s"%s":{"image":"%s","depends_on":{"api-init":{"condition":"%s"}},"labels":{"org.nmr-provider-tools.route":"%s","org.nmr-provider-tools.route-role":"proxy","org.nmr-provider-tools.binding":"fixture","io.magnet.deployment":"%s"},"volumes":[{"type":"volume","source":"route","target":"/route"}]},"api-init":{"image":"%s","labels":{"org.nmr-provider-tools.route":"%s","org.nmr-provider-tools.route-role":"initializer","org.nmr-provider-tools.binding":"fixture","io.magnet.deployment":"%s"},"volumes":[{"type":"volume","source":"route","target":"/route"}]}},"volumes":{%s"shared-delivery":{"name":"fixture-delivery-ipc","external":true}}}\n' \
                "$proof_services" "${FAKE_ROUTE_SERVICE_NAME:-api}" "$FAKE_PROVIDER_IMAGE_ID" "$condition" "$project" "$deployment" "$FAKE_PROVIDER_IMAGE_ID" "$project" "$deployment" "$volumes"
            exit 0
            ;;
        *" config "*)
            if [ -n "${FAKE_DOCKER_COMPOSE_CONFIG_MUTATE_PATH:-}" ]; then
                printf '\n# concurrent composition drift\n' >> \
                    "$FAKE_DOCKER_COMPOSE_CONFIG_MUTATE_PATH"
            fi
            if [ -n "${FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES:-}" ]; then
                for name in $FAKE_DOCKER_COMPOSE_CONFIG_ECHO_NAMES; do
                    value=$(printenv "$name" 2>/dev/null || :)
                    printf '%s=%s\n' "$name" "$value"
                done
            else
                printf '%s' "${FAKE_DOCKER_COMPOSE_CONFIG_OUTPUT:-}"
            fi
            exit "${FAKE_DOCKER_COMPOSE_CONFIG_STATUS:-0}"
            ;;
    esac

    compose_service=
    compose_run=0
    for argument in "$@"; do
        case "$argument" in
            run) compose_run=1 ;;
            dependency-lock-renderer|runner-lock-renderer)
                compose_service=$argument
                ;;
        esac
    done
    if [ "$compose_run" -eq 1 ]; then
        case "$compose_service" in
        dependency-lock-renderer)
            # The renderer writes its bounded result to stdout.
            [ "${FAKE_DOCKER_RUN_STATUS:-0}" -eq 0 ] ||
                exit "$FAKE_DOCKER_RUN_STATUS"
            if [ "${FAKE_REQUIRE_PUBLIC_LOCK_INPUTS:-0}" -eq 1 ]; then
                for input in "$DEPENDENCY_LOCK_REQUIREMENTS" "$DEPENDENCY_LOCK_CONSTRAINTS" "$DEPENDENCY_LOCK_SEED"; do
                    [ "$(stat -c %a "$input")" = 644 ] || exit 8
                done
            fi
            if [ -n "${FAKE_EXPECT_PROVIDER_LOCK:-}" ] &&
                [ "$(tail -n 1 "$DEPENDENCY_LOCK_SEED")" != "$FAKE_EXPECT_PROVIDER_LOCK" ]; then
                exit 8
            fi
            if [ -n "${FAKE_REQUIREMENTS_CAPTURE:-}" ]; then
                cp "$DEPENDENCY_LOCK_REQUIREMENTS" "$FAKE_REQUIREMENTS_CAPTURE"
            fi
            if [ -n "${FAKE_MUTATE_PATH:-}" ]; then
                printf '\n# concurrent drift\n' >> "$FAKE_MUTATE_PATH"
            fi
            if [ -n "${FAKE_LOCK_BYTES:-}" ]; then
                head -c "$FAKE_LOCK_BYTES" /dev/zero | tr '\0' x
                exit 0
            fi
            {
                printf '%s\n' '# This file was autogenerated by the fixture:'
                printf '%s\n' '#    make provider/lock/write'
                printf '%s' "${FAKE_LOCK:-}"
            }
            exit 0
            ;;
        runner-lock-renderer)
            # The runner-lock renderer owns stdout. The seed and expected-lock
            # checks model the renderer's input contract before publication.
            if [ -n "${FAKE_EXPECT_LOCK_FORMAT:-}" ] &&
                [ "$RUNNER_LOCK_FORMAT" != "$FAKE_EXPECT_LOCK_FORMAT" ]; then
                exit 8
            fi
            if [ "${FAKE_EXPECT_LOCK_ABSENT:-0}" -eq 1 ] &&
                [ -s "$RUNNER_LOCK_SEED" ]; then
                exit 8
            fi
            if [ -n "${FAKE_EXPECT_LOCK:-}" ] &&
                [ "$(tail -n 1 "$RUNNER_LOCK_SEED")" != "$FAKE_EXPECT_LOCK" ]; then
                exit 8
            fi
            [ "${FAKE_DOCKER_RUN_STATUS:-0}" -eq 0 ] ||
                exit "$FAKE_DOCKER_RUN_STATUS"
            if [ -n "${FAKE_MUTATE_PATH:-}" ]; then
                printf '\n# concurrent drift\n' >> "$FAKE_MUTATE_PATH"
            fi
            if [ -n "${FAKE_LOCK_BYTES:-}" ]; then
                head -c "$FAKE_LOCK_BYTES" /dev/zero | tr '\0' x
            else
                printf '%s\n' '# This file was autogenerated by the fixture:'
                printf '#    %s\n' "$RUNNER_LOCK_COMMAND"
                printf '%s' "${FAKE_LOCK:-}"
            fi
            exit 0
            ;;
        esac
    fi

    for argument in "$@"; do
        case "$argument" in
            build) exit "${FAKE_DOCKER_BUILD_STATUS:-0}" ;;
            run)
                if [ -n "${FAKE_DOCKER_COMPOSE_RUN_MUTATE_PATH:-}" ]; then
                    printf '\n# changed after composition\n' >> \
                        "$FAKE_DOCKER_COMPOSE_RUN_MUTATE_PATH"
                fi
                exit "${FAKE_DOCKER_COMPOSE_RUN_STATUS:-0}"
                ;;
            up)
                case " $* " in
                    *' fixture '*)
                        [ -z "${FAKE_PROOF_FIXTURE_STARTED_PATH:-}" ] || : > "$FAKE_PROOF_FIXTURE_STARTED_PATH"
                        ;;
                    *' api '*)
                        [ -z "${FAKE_PROOF_ROUTE_STARTED_PATH:-}" ] || : > "$FAKE_PROOF_ROUTE_STARTED_PATH"
                        ;;
                esac
                exit "${FAKE_DOCKER_COMPOSE_UP_STATUS:-0}"
                ;;
            stop) exit "${FAKE_DOCKER_STOP_STATUS:-0}" ;;
            down) exit "${FAKE_DOCKER_DOWN_STATUS:-0}" ;;
        esac
    done
fi


printf '%s\n' "unexpected fake docker invocation: $*" >&2
exit "${FAKE_DOCKER_UNEXPECTED_STATUS:-97}"
