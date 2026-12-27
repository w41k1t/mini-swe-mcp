FROM python:3.12-slim-bookworm

ARG UID=1000
ARG GID=1000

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
        procps \
        python3 \
        python3-pip \
        python3-venv \
        ripgrep \
        sed \
        unzip \
        util-linux \
        xz-utils \
    && ln -s /usr/bin/fdfind /usr/local/bin/fd \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid "${GID}" dev \
    && useradd --uid "${UID}" --gid "${GID}" --create-home --shell /bin/bash dev \
    && mkdir -p /workspace /tmp/mini-swe-logs /tmp/mini-swe-pids \
    && chown "${UID}:${GID}" /workspace \
    && chmod 1777 /tmp

USER dev
WORKDIR /workspace
RUN git config --global --add safe.directory '*'

CMD ["sleep", "infinity"]
