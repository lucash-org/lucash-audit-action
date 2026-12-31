# syntax=docker/dockerfile:1
FROM debian:bookworm-slim@sha256:8fc23199a66929a35c183c2592c022cd5a99f07fd512fc0e1b9cee4b7329fe2c
ARG TARGETARCH
LABEL org.opencontainers.image.source="https://github.com/lucash-org/lucash-audit-action" \
      org.opencontainers.image.description="Lucash static analysis, ShellCheck and Z3" \
      io.lucash.checker.version="v0.11.0" \
      io.lucash.checker.revision="48895cbbc71652c8f7d4c3e40a4b93eda864f19e"
RUN apt-get update -qq \
 && apt-get install -y --no-install-recommends ca-certificates git python3 shellcheck z3 \
 && rm -rf /var/lib/apt/lists/*
COPY --chmod=0755 .image-inputs/lsc-${TARGETARCH} /usr/local/bin/lsc
COPY .image-inputs/scanner/ /opt/lucash-audit/
RUN test "$(lsc --version)" = 'lsc 0.11.0' \
 && shellcheck --version \
 && test "$(printf '(check-sat)\n' | z3 -in -smt2)" = sat
# No ENTRYPOINT or USER: GitLab's Docker executor must control job startup.
# The GitHub wrapper additionally isolates its read-only audit container.
