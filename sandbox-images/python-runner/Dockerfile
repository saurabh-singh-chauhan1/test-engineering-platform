# Test runner image for TESTENG_SANDBOX=docker. Holds only the test tooling; the repo is mounted at /work.
FROM python:3.12-slim

RUN pip install --no-cache-dir "pytest>=9" "coverage>=7.10" "hypothesis>=6.140" \
    && useradd --uid 1000 --create-home runner

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 1000:1000
WORKDIR /work
