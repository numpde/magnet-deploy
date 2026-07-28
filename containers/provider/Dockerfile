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

# The Git-backed materializer supplies only generic core, selected product,
# and selected binding files. Docker therefore consumes the already-closed
# source set instead of maintaining another package inventory here.
COPY . /build
RUN for project in models/* products/*/provider; do \
        test -f "$project/pyproject.toml"; \
    done \
    && python -m pip install --no-cache-dir --no-index --no-deps \
        --no-build-isolation . models/* products/*/provider \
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
