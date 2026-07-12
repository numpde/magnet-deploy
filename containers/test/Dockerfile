# syntax=docker/dockerfile:1.7@sha256:a57df69d0ea827fb7266491f2813635de6f17269be881f696fbfdf2d83dda33e
# This first image owns repository-posture checks only. Product dependencies and
# package installation enter when the first product test consumes them.
FROM docker.io/library/python:3.11-slim-bookworm@sha256:721dc13fd1be0a771e54b72097634291d628d0007dee9da777e2ce676a9c998f AS repository_posture

ENV HOME=/tmp \
    PYTHONHASHSEED=0 \
    PYTHONSAFEPATH=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN printf '%s\n' 'magnet:x:65532:' >> /etc/group \
    && printf '%s\n' 'magnet:x:65532:65532:magnet-deploy checks:/nonexistent:/usr/sbin/nologin' >> /etc/passwd

COPY --chown=65532:65532 repository_checks /checks/repository_checks
COPY --chown=65532:65532 .dockerignore Makefile /reviewed-root/
COPY --chown=65532:65532 compose/test.yml /reviewed-root/compose/test.yml
COPY --chown=65532:65532 containers/test/Dockerfile /reviewed-root/containers/test/Dockerfile

USER 65532:65532
WORKDIR /tmp
ENTRYPOINT ["python", "-P", "-m", "unittest", "discover", "-s", "/checks", "-p", "test_*.py", "-v"]
