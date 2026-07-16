# syntax=docker/dockerfile:1.7@sha256:a57df69d0ea827fb7266491f2813635de6f17269be881f696fbfdf2d83dda33e
# The image installs the package, then runs tests from a separate directory so
# source-tree imports cannot make an uninstalled package appear healthy.
FROM docker.io/library/python:3.11-slim-bookworm@sha256:721dc13fd1be0a771e54b72097634291d628d0007dee9da777e2ce676a9c998f AS python_unit_runner

ENV HOME=/tmp \
    PYTHONHASHSEED=0 \
    PYTHONSAFEPATH=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN printf '%s\n' 'magnet:x:65532:' >> /etc/group \
    && printf '%s\n' 'magnet:x:65532:65532:magnet-deploy checks:/nonexistent:/usr/sbin/nologin' >> /etc/passwd

WORKDIR /build
COPY requirements.lock /build/requirements.lock
RUN python -m pip install --require-hashes --only-binary=:all: \
    --force-reinstall --requirement /build/requirements.lock

COPY pyproject.toml /build/pyproject.toml
COPY magnet_provider /build/magnet_provider
# Package the one dependency-light E01 semantic value under its authoritative
# module name.  The installed-wheel tests therefore exercise the same import
# boundary as production without acquiring the heavy runner closure.
COPY models/e_01_jvae_nmrexp/magnet/stairway/e_01_jvae_nmrexp/client_input \
    /build/models/e_01_jvae_nmrexp/magnet/stairway/e_01_jvae_nmrexp/client_input
RUN python -m pip install --no-index --no-deps --no-build-isolation . \
    && python -m pip check \
    && rm -rf /build

# This whole-context assertion intentionally follows dependency installation:
# ordinary source/test edits must not invalidate the networked wheel layer.
RUN --mount=type=bind,source=.,target=/context,ro \
    test -n "$(find /context/models -mindepth 2 -maxdepth 2 -type d -name runner -print -quit)" \
    && test -z "$(find /context/models -mindepth 2 -maxdepth 2 \
        ! -name runner \
        ! -path /context/models/e_01_jvae_nmrexp/magnet -print -quit)"

COPY --chown=65532:65532 tests/unit /test-suites/unit
COPY --chown=65532:65532 tests/contract /test-suites/contract
COPY --chown=65532:65532 tests/integration /test-suites/integration
COPY --chown=65532:65532 contracts/vectors/attempt_keys.v1.json /contracts/vectors/attempt_keys.v1.json
COPY --chown=65532:65532 contracts/vectors/run_generations.v1.json /contracts/vectors/run_generations.v1.json
COPY --chown=65532:65532 contracts/upstream/nmr_api_v1 /contracts/upstream/nmr_api_v1
COPY --chown=65532:65532 repository_checks /test-suites/repository
# This executable lives in the image because the runtime's writable filesystems
# are deliberately noexec. It lets repository tests exercise publication and
# cleanup semantics without granting them a Docker daemon.
COPY --chmod=755 repository_checks/fixtures/fake-docker.sh /test-tools/docker
COPY --chown=65532:65532 .dockerignore Makefile pyproject.toml requirements.lock /reviewed-root/
COPY --chown=65532:65532 compose/test.yml /reviewed-root/compose/test.yml
COPY --chown=65532:65532 compose/lock.yml /reviewed-root/compose/lock.yml
COPY --chown=65532:65532 compose/runner-lock.yml /reviewed-root/compose/runner-lock.yml
COPY --chown=65532:65532 containers/test/Dockerfile /reviewed-root/containers/test/Dockerfile
COPY --chown=65532:65532 containers/lock/Dockerfile /reviewed-root/containers/lock/Dockerfile
COPY --chown=65532:65532 containers/lock/Dockerfile.dockerignore /reviewed-root/containers/lock/Dockerfile.dockerignore
COPY --chown=65532:65532 containers/runner-lock/seed-and-compile.sh /reviewed-root/containers/runner-lock/seed-and-compile.sh
COPY --chown=65532:65532 scripts/dependency-lock.sh /reviewed-root/scripts/dependency-lock.sh
COPY --chown=65532:65532 scripts/list-runner-targets.sh /reviewed-root/scripts/list-runner-targets.sh
COPY --chown=65532:65532 scripts/runner-lock.sh /reviewed-root/scripts/runner-lock.sh
COPY --chown=65532:65532 models /reviewed-root/models

USER 65532:65532
WORKDIR /tmp
ENTRYPOINT ["python", "-P", "/test-suites/repository/run_unittest.py"]
