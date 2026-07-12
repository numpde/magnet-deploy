# syntax=docker/dockerfile:1.7@sha256:a57df69d0ea827fb7266491f2813635de6f17269be881f696fbfdf2d83dda33e
FROM ghcr.io/astral-sh/uv@sha256:440fd6477af86a2f1b38080c539f1672cd22acb1b1a47e321dba5158ab08864d AS uv

# uv needs a real target interpreter/libc to resolve platform-specific wheels.
# Reuse the verification image's exact Python base instead of downloading a
# managed interpreter or deriving platform facts from the host.
FROM docker.io/library/python:3.11-slim-bookworm@sha256:721dc13fd1be0a771e54b72097634291d628d0007dee9da777e2ce676a9c998f AS lock_renderer
COPY --from=uv /uv /usr/local/bin/uv
ENTRYPOINT ["uv"]
