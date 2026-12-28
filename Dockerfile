ARG NODE_IMAGE=node:24-bookworm-slim

FROM python:3.12-slim-bookworm AS base

ARG UID=1000
ARG GID=1000
ARG EXTRA_APT_PACKAGES=""

ENV DEBIAN_FRONTEND=noninteractive \
    HOME=/home/dev \
    XDG_CACHE_HOME=/tmp/.cache \
    PIP_CACHE_DIR=/tmp/.cache/pip \
    NPM_CONFIG_CACHE=/tmp/.cache/npm \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash \
        build-essential \
        ca-certificates \
        coreutils \
        curl \
        fd-find \
        file \
        findutils \
        git \
        jq \
        less \
        libatomic1 \
        procps \
        python3 \
        python3-pip \
        python3-venv \
        ripgrep \
        sed \
        unzip \
        util-linux \
        xz-utils \
        ${EXTRA_APT_PACKAGES} \
    && ln -s /usr/bin/fdfind /usr/local/bin/fd \
    && rm -rf /var/lib/apt/lists/* \
    && (getent group "${GID}" >/dev/null || groupadd --gid "${GID}" dev) \
    && (getent passwd "${UID}" >/dev/null || useradd --uid "${UID}" --gid "${GID}" --create-home --shell /bin/bash dev) \
    && mkdir -p /workspace /tmp/mini-swe-logs /tmp/mini-swe-pids /home/dev \
    && chown "${UID}:${GID}" /workspace /home/dev \
    && chmod 1777 /tmp

USER ${UID}:${GID}
WORKDIR /workspace
RUN git config --global --add safe.directory '*'

# Optional Node.js 24 runtime target: docker compose -f docker-compose.yml -f docker-compose.node.yml ...
FROM ${NODE_IMAGE} AS node-runtime

FROM base AS sandbox-node
ARG UID=1000
ARG GID=1000
USER root
COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=node-runtime /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && ln -sf /usr/local/lib/node_modules/corepack/dist/corepack.js /usr/local/bin/corepack \
    && node --version \
    && npm --version
USER ${UID}:${GID}
CMD ["sleep", "infinity"]

# Default generic target (kept last so plain `docker build .` stays lightweight).
FROM base AS sandbox
CMD ["sleep", "infinity"]
