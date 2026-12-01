# syntax=docker/dockerfile:1.7@sha256:a57df69d0ea827fb7266491f2813635de6f17269be881f696fbfdf2d83dda33e
FROM ghcr.io/astral-sh/uv@sha256:9f130421e930bfbdc563c00740466603f8723158e90297d07957c2294640262b AS uv

# uv needs a real target interpreter/libc to resolve platform-specific wheels.
# Reuse the verification image's exact Python base instead of downloading a
# managed interpreter or deriving platform facts from the host.
FROM docker.io/library/python:3.14.10-slim-bookworm@sha256:59f6892d5620527923071f2ae8c374f90a9208728b70ff6e72e80d75ae2dc8ff AS lock_renderer
COPY --from=uv /uv /usr/local/bin/uv
COPY --chmod=0555 containers/lock/seed-and-compile.sh /usr/local/bin/provider-lock-compile
ENTRYPOINT ["provider-lock-compile"]
