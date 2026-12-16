# Styx harness image: Node wrapper + stdlib-only Python core.
# Build: docker build -t styx-harness .
# Run:   docker run --rm -v "$PWD:/workspace" styx-harness doctor --workspace /workspace
FROM node:22-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 git ca-certificates \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/styx
COPY package.json bin ./bin/
COPY src ./src/
COPY README.md LICENSE ./
RUN ln -s /opt/styx/bin/styx.js /usr/local/bin/styx && chmod +x bin/styx.js
WORKDIR /workspace
ENTRYPOINT ["styx"]
CMD ["--help"]
