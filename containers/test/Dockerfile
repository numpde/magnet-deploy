# The image installs the package, then runs tests from a separate directory so
# source-tree imports cannot make an uninstalled package appear healthy.
ARG TEST_BASE_IMAGE=magnet-deploy/python-test-base:must-be-set-by-make
FROM ${TEST_BASE_IMAGE} AS python_unit_runner
LABEL io.magnet.image.role="test"

WORKDIR /build
COPY pyproject.toml /build/pyproject.toml
COPY magnet_provider /build/magnet_provider
COPY scripts/toml-to-bash.py /build/scripts/toml-to-bash.py
COPY products/default/provider-deployment.toml /build/products/default/provider-deployment.toml
COPY products/default/provider /build/products/default/provider
COPY products/proart/provider /build/products/proart/provider
COPY repository_checks/fixtures/provider-products/runnerless.toml /build/test-products/runnerless.toml
COPY models /build/models
# Install the default product from its membership declaration. Stage the
# runnerless acceptance product from only its implementation manifest and
# provider image-input declarations, then remove its original source tree.
# Install the three-binding ProArt product for offline tests, then install
# default separately so its shared console-script name remains the test default.
# Neither installation changes either product's declared membership.
RUN python -B -P scripts/toml-to-bash.py strings \
        products/default/provider-deployment.toml implementation_manifests \
        > .default-implementation-manifests \
    && python -B -P scripts/toml-to-bash.py strings \
        test-products/runnerless.toml implementation_manifests \
        > .runnerless-implementation-manifests \
    && test -s .runnerless-implementation-manifests \
    && test "$(wc -l < .runnerless-implementation-manifests)" -eq 1 \
    && grep -Eq '[^[:space:]]' .runnerless-implementation-manifests \
    && set -- /build \
    && while IFS= read -r manifest; do \
        project="${manifest%/provider/deployment.toml}"; \
        model="${project#models/}"; \
        case "$model" in [a-z0-9]*) ;; *) exit 2 ;; esac; \
        case "$model" in *[!a-z0-9_]*) exit 2 ;; esac; \
        test -f "$project/pyproject.toml"; \
        set -- "$@" "/build/$project"; \
    done < .default-implementation-manifests \
    && stage=/fixture-stage \
    && mkdir -p "$stage" \
    && : > .staged-implementation-manifests \
    && while IFS= read -r manifest; do \
        case "$manifest" in \
            ""|/*|.|..|./*|../*|*/.|*/..|*/./*|*/../*|*//*) exit 2 ;; \
        esac; \
        grep -Fqx -- "$manifest" .staged-implementation-manifests \
            && exit 2; \
        grep -Fqx -- "$manifest" .default-implementation-manifests \
            && exit 2; \
        printf '%s\n' "$manifest" >> .staged-implementation-manifests; \
        project="${manifest%/provider/deployment.toml}"; \
        test "$project" != "$manifest"; \
        inputs="$project/provider/image-inputs.txt"; \
        test -f "$manifest"; \
        test ! -L "$manifest"; \
        test -f "$inputs"; \
        test ! -L "$inputs"; \
        LC_ALL=C sort -C -u -- "$inputs"; \
        mkdir -p "$stage/${manifest%/*}"; \
        cp -p "$manifest" "$stage/$manifest"; \
        : > .staged-provider-inputs; \
        while IFS= read -r declared || test -n "$declared"; do \
            normalized="${declared%/}"; \
            case "$normalized" in \
                ""|/*|.|..|./*|../*|*/.|*/..|*/./*|*/../*|*//*) exit 2 ;; \
            esac; \
            test "$normalized" != "$manifest"; \
            grep -Fqx -- "$normalized" .staged-provider-inputs && exit 2; \
            printf '%s\n' "$normalized" >> .staged-provider-inputs; \
            source="/build/$normalized"; \
            target="$stage/$normalized"; \
            test ! -L "$source"; \
            mkdir -p "${target%/*}"; \
            if test -f "$source"; then \
                cp -p "$source" "$target"; \
            elif test -d "$source"; then \
                test -z "$(find "$source" -type l -print -quit)"; \
                cp -a "$source" "$target"; \
            else \
                exit 2; \
            fi; \
        done < "$inputs"; \
        test -f "$stage/$project/pyproject.toml"; \
        rm -rf "$project"; \
        set -- "$@" "$stage/$project"; \
    done < .runnerless-implementation-manifests \
    && set -- "$@" /build/models/g_01_nmr_forward \
        /build/products/proart/provider \
    && cd /tmp \
    && python -m pip install --no-index --no-deps --no-build-isolation \
        "$@" \
    && python -m pip install --no-index --no-deps --no-build-isolation \
        /build/products/default/provider \
    && python -m pip check \
    && rm -rf /build "$stage"

COPY --chown=65532:65532 tests/unit /test-suites/unit
COPY --chown=65532:65532 tests/contract /test-suites/contract
COPY --chown=65532:65532 tests/integration /test-suites/integration
COPY --chown=65532:65532 tests/unit/provider_policy_fixture.py /test-suites/integration/provider_policy_fixture.py
COPY --chown=65532:65532 tests/model_behavior /test-suites/model_behavior
COPY --chown=65532:65532 contracts/vectors/attempt_keys.v1.json /contracts/vectors/attempt_keys.v1.json
COPY --chown=65532:65532 contracts/vectors/run_generations.v1.json /contracts/vectors/run_generations.v1.json
COPY --chown=65532:65532 contracts/upstream/nmr_api_v1 /contracts/upstream/nmr_api_v1
# Contract projection tests require every reviewed JSON artifact to have a
# stable non-executable publication mode, independent of checkout umask.
RUN test -z "$(find /contracts/upstream/nmr_api_v1 -type l -print -quit)" \
    && find /contracts/upstream/nmr_api_v1 \
        -type f -name '*.json' -exec chmod 0644 {} +
COPY --chown=65532:65532 repository_checks /test-suites/repository
# This executable lives in the image because the runtime's writable filesystems
# are deliberately noexec. It lets repository tests exercise publication and
# cleanup semantics without granting them a Docker daemon.
COPY --chmod=755 repository_checks/fixtures/fake-docker.sh /test-tools/docker
# Keep the declarative mode for builders that honor COPY metadata, then apply
# it explicitly as well: this helper must execute from the image layer because
# the test container's writable /tmp mount is deliberately noexec.
RUN chmod 755 /test-tools/docker
COPY --chown=65532:65532 .dockerignore Makefile pyproject.toml requirements.lock /reviewed-root/
COPY --chown=65532:65532 compose/test.yml /reviewed-root/compose/test.yml
COPY --chown=65532:65532 compose/lock.yml /reviewed-root/compose/lock.yml
COPY --chown=65532:65532 compose/runner-lock.yml /reviewed-root/compose/runner-lock.yml
COPY --chown=65532:65532 compose/provider.yml /reviewed-root/compose/provider.yml
COPY --chown=65532:65532 compose/provider-deployment.yml /reviewed-root/compose/provider-deployment.yml
COPY --chown=65532:65532 compose/provider-teardown.yml /reviewed-root/compose/provider-teardown.yml
COPY --chown=65532:65532 compose/provider-check.yml /reviewed-root/compose/provider-check.yml
COPY --chown=65532:65532 containers/test/Dockerfile /reviewed-root/containers/test/Dockerfile
COPY --chown=65532:65532 containers/test/Dockerfile.base /reviewed-root/containers/test/Dockerfile.base
COPY --chown=65532:65532 scripts/image-operation-lock.sh scripts/retire-images.py /reviewed-root/scripts/
COPY --chown=65532:65532 scripts/test-base-image.sh /reviewed-root/scripts/
COPY --chown=65532:65532 containers/lock/Dockerfile /reviewed-root/containers/lock/Dockerfile
COPY --chown=65532:65532 containers/lock/Dockerfile.dockerignore /reviewed-root/containers/lock/Dockerfile.dockerignore
COPY --chown=65532:65532 containers/lock/seed-and-compile.sh /reviewed-root/containers/lock/seed-and-compile.sh
COPY --chown=65532:65532 containers/runner-lock/seed-and-compile.sh /reviewed-root/containers/runner-lock/seed-and-compile.sh
COPY --chown=65532:65532 containers/runner-lock/torch-sources.json /reviewed-root/containers/runner-lock/torch-sources.json
COPY --chown=65532:65532 containers/provider/Dockerfile /reviewed-root/containers/provider/Dockerfile
COPY --chown=65532:65532 config/provider.toml.example /reviewed-root/config/provider.toml.example
# Accept the reviewed image only when its explicit script COPYs and
# deny-by-default build-context admissions agree.
RUN python -P /test-suites/repository/verify_test_image_build_context.py
COPY --chown=65532:65532 scripts/dependency-lock.sh /reviewed-root/scripts/dependency-lock.sh
COPY --chown=65532:65532 scripts/stage-wheels.py /reviewed-root/scripts/stage-wheels.py
COPY --chown=65532:65532 scripts/download-wheels.py /reviewed-root/scripts/download-wheels.py
COPY --chown=65532:65532 scripts/download-wheels.sh /reviewed-root/scripts/download-wheels.sh
COPY --chown=65532:65532 scripts/acquire-wheelhouse-tool.py /reviewed-root/scripts/acquire-wheelhouse-tool.py
COPY --chown=65532:65532 scripts/provider-wheel-report.py /reviewed-root/scripts/provider-wheel-report.py
COPY --chown=65532:65532 scripts/runner-wheel-report.py /reviewed-root/scripts/runner-wheel-report.py
COPY --chown=65532:65532 scripts/install-native-sdk.py /reviewed-root/scripts/install-native-sdk.py
COPY --chown=65532:65532 provider-core-release.json provider-core-install.lock provider-core-native-install.lock /reviewed-root/
COPY --chown=65532:65532 wheelhouse-tool-release.json /reviewed-root/
COPY --chown=65532:65532 scripts/list-runner-targets.sh /reviewed-root/scripts/list-runner-targets.sh
COPY --chown=65532:65532 scripts/check-product-runner-inputs.sh /reviewed-root/scripts/check-product-runner-inputs.sh
COPY --chown=65532:65532 scripts/operator-input.sh /reviewed-root/scripts/operator-input.sh
COPY --chown=65532:65532 scripts/operator-git.sh /reviewed-root/scripts/operator-git.sh
COPY --chown=65532:65532 scripts/render-checkpoint-release.sh /reviewed-root/scripts/render-checkpoint-release.sh
COPY --chown=65532:65532 models/e_01_jvae_nmrexp/render_release.sh /reviewed-root/models/e_01_jvae_nmrexp/render_release.sh
COPY --chown=65532:65532 models/e_02_ch_nmrexp/render_release.sh /reviewed-root/models/e_02_ch_nmrexp/render_release.sh
COPY --chown=65532:65532 models/g_01_nmr_forward/render_release.sh /reviewed-root/models/g_01_nmr_forward/render_release.sh
COPY --chown=65532:65532 scripts/render-magnet-closure.sh /reviewed-root/scripts/render-magnet-closure.sh
COPY --chown=65532:65532 scripts/provider-secret-access.sh /reviewed-root/scripts/provider-secret-access.sh
COPY --chown=65532:65532 scripts/local-image-reference.sh /reviewed-root/scripts/local-image-reference.sh
COPY --chown=65532:65532 scripts/resolve-image-identity.sh /reviewed-root/scripts/resolve-image-identity.sh
COPY --chown=65532:65532 scripts/runner-lock.sh /reviewed-root/scripts/runner-lock.sh
COPY --chown=65532:65532 scripts/provider-deployment.sh /reviewed-root/scripts/provider-deployment.sh
COPY --chown=65532:65532 scripts/container-identity-probe.sh /reviewed-root/scripts/container-identity-probe.sh
COPY --chown=65532:65532 scripts/provider-container-id-map.py /reviewed-root/scripts/provider-container-id-map.py
COPY --chown=65532:65532 scripts/provider-product-admission.sh /reviewed-root/scripts/provider-product-admission.sh
COPY --chown=65532:65532 scripts/acquisition-bootstrap.py /reviewed-root/scripts/acquisition-bootstrap.py
COPY --chown=65532:65532 bootstrap/acquisition /reviewed-root/bootstrap/acquisition
COPY --chown=65532:65532 dependencies/provider-core-release.json /reviewed-root/dependencies/provider-core-release.json
COPY --chown=65532:65532 scripts/provider-implementation-manifest.py /reviewed-root/scripts/provider-implementation-manifest.py
COPY --chown=65532:65532 scripts/toml-to-bash.py /reviewed-root/scripts/toml-to-bash.py
COPY --chown=65532:65532 products/default/provider-deployment.toml /reviewed-root/products/default/provider-deployment.toml
COPY --chown=65532:65532 products/default/provider/pyproject.toml /reviewed-root/products/default/provider/pyproject.toml
COPY --chown=65532:65532 products/default/provider/proof /reviewed-root/products/default/provider/proof
COPY --chown=65532:65532 products/default/deployment.toml.example /reviewed-root/products/default/deployment.toml.example
COPY --chown=65532:65532 products/g01_local/provider-deployment.toml /reviewed-root/products/g01_local/provider-deployment.toml
COPY --chown=65532:65532 products/g01_local/provider/magnet_provider_products/g01_local/__init__.py /reviewed-root/products/g01_local/provider/magnet_provider_products/g01_local/__init__.py
COPY --chown=65532:65532 products/g01_local/deployment.toml.example /reviewed-root/products/g01_local/deployment.toml.example
COPY --chown=65532:65532 products/g01_local/provider.toml.example /reviewed-root/products/g01_local/provider.toml.example
COPY --chown=65532:65532 products/g01_local/provider/proof /reviewed-root/products/g01_local/provider/proof
COPY --chown=65532:65532 products/proart/provider-deployment.toml /reviewed-root/products/proart/provider-deployment.toml
COPY --chown=65532:65532 products/proart/deployment.toml.example /reviewed-root/products/proart/deployment.toml.example
COPY --chown=65532:65532 products/proart/provider.toml.example /reviewed-root/products/proart/provider.toml.example
COPY --chown=65532:65532 products/proart/provider/proof /reviewed-root/products/proart/provider/proof
COPY --chown=65532:65532 models /reviewed-root/models

RUN mkdir -p /run/provider-delivery \
    && chown 65532:65531 /run/provider-delivery \
    && chmod 0710 /run/provider-delivery

USER 65532:65532
# Exercise the helper under the final image identity. Runtime posture tests
# separately verify the container mount flags, including /tmp noexec.
RUN test -x /test-tools/docker \
    && /test-tools/docker image inspect \
        magnet-deploy/python-unit-test:local >/dev/null
WORKDIR /tmp
ENTRYPOINT ["python", "-P", "/test-suites/repository/run_unittest.py"]
