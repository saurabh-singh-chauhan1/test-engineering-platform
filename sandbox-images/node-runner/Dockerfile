# Sandbox image for the JS/TS track. The repo's own dependencies (Jest, StrykerJS, ts-jest) are installed into each
# run's workspace with `npm ci --ignore-scripts`; this image holds no project code.
FROM node:24-slim

# StrykerJS stops its test runners with tree-kill, which calls `ps --ppid`; the slim image has no procps (and no
# CA certificates for an HTTPS apt mirror), so a tiny /proc-based shim stands in for it.
COPY --chmod=755 ps /usr/local/bin/ps

USER 1000:1000
WORKDIR /work
