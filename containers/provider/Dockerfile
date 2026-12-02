# syntax=docker/dockerfile:1.7@sha256:a57df69d0ea827fb7266491f2813635de6f17269be881f696fbfdf2d83dda33e
FROM scratch AS wheelhouse
COPY .wheelhouse /wheels

FROM docker.io/library/python:3.14.10-slim-bookworm@sha256:59f6892d5620527923071f2ae8c374f90a9208728b70ff6e72e80d75ae2dc8ff AS installer
LABEL io.magnet.image.role="installer"
COPY source/bootstrap/acquisition/acquisition_tool/installer/tools/ /usr/local/lib/python3.14/site-packages/acquisition_tool/installer/tools/
COPY source/bootstrap/acquisition/type_requirements.py /usr/local/lib/python3.14/site-packages/type_requirements.py
COPY source/bootstrap/acquisition/acquisition_tool/installer/requirements/installer-release.json /opt/provider-tools/installer/release.json
COPY source/bootstrap/acquisition/acquisition_tool/installer/wheels/ /opt/provider-tools/installer/wheels/
ENV NMR_PROVIDER_TOOLS_IN_CONTAINER=1
RUN --network=none python -I -B -m acquisition_tool.installer.tools.installer \
    --record /opt/provider-tools/installer/release.json --pool /opt/provider-tools/installer/wheels

FROM installer AS provider
LABEL io.magnet.image.role="provider"

RUN printf '%s\n' 'magnet:x:65532:' >> /etc/group \
    && printf '%s\n' 'magnet:x:65532:65532:magnet provider:/nonexistent:/usr/sbin/nologin' >> /etc/passwd \
    && install -d -o 65532 -g 65532 -m 0700 /run/interpreter

WORKDIR /build
ENV PROVIDER_CORE_IN_CONTAINER=1
COPY source/requirements.lock /build/
COPY source/dependencies/provider-core-api.lock /build/dependencies/
RUN --network=none --mount=type=bind,from=wheelhouse,source=/wheels,target=/build/.wheelhouse \
    python -m pip install --no-cache-dir --no-index \
        --find-links=/build/.wheelhouse --require-hashes --only-binary=:all: \
        --requirement requirements.lock --requirement dependencies/provider-core-api.lock

# The Git-backed materializer supplies only generic core, selected product,
# and selected binding files. Docker therefore consumes the already-closed
# source set instead of maintaining another package inventory here.
COPY source/ /build/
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
ARG WHEEL_SELECTION_ID
RUN printf '%s\n' "$SOURCE_REVISION" | grep -Eq '^[0-9a-f]{40}$' \
    && printf '%s\n' "$IMAGE_INPUT_ID" | grep -Eq '^sha256:[0-9a-f]{64}$' \
    && printf '%s\n' "$WHEEL_SELECTION_ID" | grep -Eq '^sha256:[0-9a-f]{64}$' \
    && test "$(magnet-provider-product contract-inventory)" = \
        "$PROVIDER_CONTRACT_INVENTORY"
LABEL org.opencontainers.image.revision="$SOURCE_REVISION"
LABEL io.magnet.image.input-id="$IMAGE_INPUT_ID"
LABEL io.magnet.image.wheel-selection-id="$WHEEL_SELECTION_ID"
LABEL io.magnet.provider.contract-inventory.v2="$PROVIDER_CONTRACT_INVENTORY"

ENV HOME=/tmp \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONSAFEPATH=1 \
    PYTHONUNBUFFERED=1

USER 65532:65532
WORKDIR /tmp
ENTRYPOINT ["magnet-provider-product"]
# Compose supplies the selected checked-in provider configuration.
