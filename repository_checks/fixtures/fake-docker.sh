#!/bin/sh
set -eu

if [ -n "${FAKE_DOCKER_MARKER:-}" ]; then
    : > "$FAKE_DOCKER_MARKER"
fi
if [ -n "${FAKE_DOCKER_LOG:-}" ]; then
    printf '%s\n' "$*" >> "$FAKE_DOCKER_LOG"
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

# The installed helper is opaque here; this fixture observes the real host
# grants and supplies its output contract without importing product code.
if [ "${1:-}" = run ]; then
    helper_action=
    previous_argument=
    runtime_bundle=
    for argument in "$@"; do
        [ "$previous_argument" != provider-inputs ] || helper_action=$argument
        previous_argument=$argument
        runtime_bundle=$argument
    done
    if [ -n "$helper_action" ]; then
        definition_source= policy_source= config_output= secrets_output=
        credential_source= ca_source= capture_output=
        for argument in "$@"; do
            case "$argument" in
                type=bind,src=*,dst=*)
                    source=${argument#type=bind,src=}
                    source=${source%%,dst=*}
                    target=${argument#*,dst=}
                    target=${target%%,*}
                    case "$target" in
                        /input/delivery-bindings.toml|/input/live-bindings.toml) definition_source=$source ;;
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
        [ -n "$definition_source" ] || exit 95
        [ "$(cat "$definition_source")" = 'definition = "captured"' ] || exit 94
        if [ "$helper_action" = capture ]; then
            [ -n "$policy_source$capture_output" ] || exit 93
            [ -z "$credential_source$ca_source$config_output$secrets_output" ] || exit 93
            cp "$policy_source" "$capture_output/provider-policy.toml"
            cp "$definition_source" "$capture_output/delivery-bindings.toml"
            chmod 0600 "$capture_output/provider-policy.toml" "$capture_output/delivery-bindings.toml"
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
            printf '{"services":{"provider":{"group_add":["65531"],"volumes":[{"type":"volume","source":"shared-delivery","target":"/run/provider-delivery","read_only":true},{"type":"bind","source":"%s/config/server-a-ca.crt","target":"/run/config/magnet-provider/server-a-ca.crt","read_only":true}]}},"volumes":{"shared-delivery":{"external":true,"name":"fixture-delivery-ipc"}}}\n' "$runtime_bundle" > "$config_output/delivery.compose.json"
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
    if ! lookup_fake_fact \
        "$inspected_container" "$FAKE_DOCKER_CONTAINER_IMAGES"; then
        printf '%s\n' "unexpected fake container identity: $inspected_container" >&2
        exit 97
    fi
    exit "${FAKE_DOCKER_INSPECT_STATUS:-0}"
fi

if [ "${1:-}" = build ]; then
    if [ -n "${FAKE_MUTATE_PATH:-}" ]; then
        printf '\n# concurrent drift\n' >> "$FAKE_MUTATE_PATH"
    fi
    exit "${FAKE_DOCKER_BUILD_STATUS:-0}"
fi

if [ "${1:-}" = ps ]; then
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
    printf '%s' "${FAKE_DOCKER_VOLUME_OUTPUT:-}"
    exit 0
fi

if [ "${1:-}" = volume ] && [ "${2:-}" = rm ]; then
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
        *" ps -q runner "*)
            printf '%s\n' "${FAKE_DOCKER_RUNNER_CONTAINER_ID:-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa}"
            exit "${FAKE_DOCKER_COMPOSE_PS_STATUS:-0}"
            ;;
        *" ps -q --no-trunc --status running "*)
            service=
            for argument in "$@"; do
                service=$argument
            done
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
            # The dependency-lock renderer publishes through its mounted /out
            # directory. Its failure knob remains FAKE_DOCKER_RUN_STATUS for
            # compatibility with the existing lock-fixture contract.
            [ "${FAKE_DOCKER_RUN_STATUS:-0}" -eq 0 ] ||
                exit "$FAKE_DOCKER_RUN_STATUS"
            output_root=
            for argument in "$@"; do
                case "$argument" in
                    *:/out) output_root=${argument%:/out} ;;
                esac
            done
            [ -n "$output_root" ] || exit 8
            if [ -n "${FAKE_REQUIREMENTS_CAPTURE:-}" ]; then
                cp "$DEPENDENCY_LOCK_REQUIREMENTS" "$FAKE_REQUIREMENTS_CAPTURE"
            fi
            if [ -n "${FAKE_MUTATE_PATH:-}" ]; then
                printf '\n# concurrent drift\n' >> "$FAKE_MUTATE_PATH"
            fi
            {
                printf '%s\n' '# This file was autogenerated by the fixture:'
                printf '%s\n' '#    make provider/lock/write'
                printf '%s' "${FAKE_LOCK:-}"
            } > "$output_root/requirements.lock"
            exit 0
            ;;
        runner-lock-renderer)
            # The runner-lock renderer owns stdout. The seed and expected-lock
            # checks model the renderer's input contract before publication.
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
            up) exit "${FAKE_DOCKER_COMPOSE_UP_STATUS:-0}" ;;
            stop) exit "${FAKE_DOCKER_STOP_STATUS:-0}" ;;
            down) exit "${FAKE_DOCKER_DOWN_STATUS:-0}" ;;
        esac
    done
fi


printf '%s\n' "unexpected fake docker invocation: $*" >&2
exit "${FAKE_DOCKER_UNEXPECTED_STATUS:-97}"
