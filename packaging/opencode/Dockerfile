# Official OpenCode 1.18.30 linux/amd64 distribution; immutable published digest.
FROM ghcr.io/anomalyco/opencode:1.18.30@sha256:faf5244565f468728acfb8086d0a285f4f49a2b638f0d42dabc5d5d76409ef8b
RUN apk add --no-cache bash git python3 py3-pip \
    && python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir pytest==8.4.2 ruff==0.12.0
ENV PATH="/opt/venv/bin:${PATH}" HOME=/home/opencode
WORKDIR /workspace
USER 1000:1000
ENTRYPOINT ["opencode"]
CMD ["serve", "--hostname", "0.0.0.0", "--port", "4096"]
