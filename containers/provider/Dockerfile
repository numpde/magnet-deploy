# syntax=docker/dockerfile:1.7@sha256:a57df69d0ea827fb7266491f2813635de6f17269be881f696fbfdf2d83dda33e
FROM docker.io/library/python:3.11-slim-bookworm@sha256:721dc13fd1be0a771e54b72097634291d628d0007dee9da777e2ce676a9c998f

RUN printf '%s\n' 'magnet:x:65532:' >> /etc/group \
    && printf '%s\n' 'magnet:x:65532:65532:magnet provider:/nonexistent:/usr/sbin/nologin' >> /etc/passwd \
    && install -d -o 65532 -g 65532 -m 0700 /var/lib/magnet-provider

WORKDIR /build
COPY requirements.lock /build/
# Locked third-party dependencies change independently of provider source.
# Keep their networked installation reusable across ordinary application edits.
RUN python -m pip install --no-cache-dir --require-hashes --only-binary=:all: \
        --requirement requirements.lock

COPY pyproject.toml /build/
COPY magnet_provider /build/magnet_provider
# DESIGN-SMELL: The repository-global provider image hard-codes E01 source
# inputs. A second provider product or a multi-kind product must edit this
# central image rather than supplying its model binding at build composition.
COPY models/e_01_jvae_nmrexp/provider/magnet_provider_bindings \
    /build/models/e_01_jvae_nmrexp/provider/magnet_provider_bindings
COPY products/default/provider /build/products/default/provider
# The provider needs only the dependency-light typed E01 input. Model code and
# artifacts remain exclusively in the runner image and trust boundary.
COPY models/e_01_jvae_nmrexp/magnet/stairway/e_01_jvae_nmrexp/client_input \
    /build/models/e_01_jvae_nmrexp/magnet/stairway/e_01_jvae_nmrexp/client_input
RUN python -m pip install --no-cache-dir --no-index --no-deps \
        --no-build-isolation . \
    && python -m pip check \
    && rm -rf /build

ARG SOURCE_REVISION
ARG IMAGE_INPUT_ID
ARG PROVIDER_CONTRACT_INVENTORY
RUN printf '%s\n' "$SOURCE_REVISION" | grep -Eq '^[0-9a-f]{40}$' \
    && printf '%s\n' "$IMAGE_INPUT_ID" | grep -Eq '^sha256:[0-9a-f]{64}$' \
    && test "$(python -P -c \
        'from magnet_provider.provider_product import provider_contract_inventory; from magnet_provider_products.default import PRODUCT; print(provider_contract_inventory(PRODUCT).decode("ascii"))')" = \
        "$PROVIDER_CONTRACT_INVENTORY"
LABEL org.opencontainers.image.revision="$SOURCE_REVISION"
LABEL io.magnet.image.input-id="$IMAGE_INPUT_ID"
LABEL io.magnet.provider.contract-inventory.v1="$PROVIDER_CONTRACT_INVENTORY"

ENV HOME=/tmp \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONSAFEPATH=1 \
    PYTHONUNBUFFERED=1

USER 65532:65532
WORKDIR /tmp
ENTRYPOINT ["python", "-P", "-m", "magnet_provider_products.default"]
# Production Compose supplies the deployment-owned shutdown-drain maximum.
