#!/usr/bin/env bash

# Resolve product ownership from repository declarations and saved targets.
# Callers source operator-input.sh first and retain action-specific effects;
# this library never chooses a default for missing or damaged deployment data.

admit_provider_product() {
    local product__root=$1 product__id=$2 product__declaration product__declared
    [[ "$product__id" =~ ^[a-z][a-z0-9]*(_[a-z0-9]+)*$ && ${#product__id} -le 128 ]] || {
        operator_input_error 'Cannot select a provider product: product_id must use 1-128 lowercase ASCII letters, digits and single separating underscores, starting with a letter.'
        return 2
    }
    product__declaration="$product__root/products/$product__id/provider-deployment.toml"
    [[ -f "$product__declaration" && ! -L "$product__declaration" && \
        "$(realpath -e -- "$product__declaration")" == "$product__declaration" ]] || {
        operator_input_error "Cannot select provider product $product__id: its repository declaration is not a regular non-symlink file."
        return 2
    }
    product__declared="$(python3 -B -P "$product__root/scripts/toml-to-bash.py" string \
        "$product__declaration" product_id)" || return
    [[ "$product__declared" == "$product__id" ]] || {
        operator_input_error "Cannot select provider product $product__id: its declaration names a different product_id."
        return 2
    }
    printf '%s\n' "$product__id"
}

read_provider_product_targets() {
    local product__root=$1 product__targets=$2 product__schema product__id
    [[ -f "$product__targets" && ! -L "$product__targets" && \
        "$(realpath -e -- "$product__targets")" == "$product__targets" ]] || {
        operator_input_error "Cannot read provider product targets: the selection is not a regular non-symlink file: $product__targets"
        return 2
    }
    product__schema="$(python3 -B -P "$product__root/scripts/toml-to-bash.py" string \
        "$product__targets" schema_id)" || return
    [[ "$product__schema" == magnet.provider.deployment.targets.v1 ]] || {
        operator_input_error "Cannot read provider product targets: schema_id must be magnet.provider.deployment.targets.v1: $product__targets"
        return 2
    }
    product__id="$(python3 -B -P "$product__root/scripts/toml-to-bash.py" string \
        "$product__targets" product_id)" || return
    admit_provider_product "$product__root" "$product__id"
}

read_deployment_product() {
    local product__root=$1 product__deployment=$2
    validate_deployment_name "$product__deployment" || return
    read_provider_product_targets "$product__root" \
        "$product__root/config/deployments/$product__deployment/deployment.toml"
}
