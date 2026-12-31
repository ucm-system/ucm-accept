# syntax=docker/dockerfile:1.7
ARG PYTHON_VERSION=3.11
ARG WITH_PI=1
ARG WITH_VDBENCH=1

FROM python:${PYTHON_VERSION}-slim-bookworm AS builder

ARG OFFLINE=0
ARG WITH_PI=1
ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    VIRTUAL_ENV=/opt/venv

WORKDIR /build
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"

COPY pyproject.toml README.md ./
COPY ucm_accept ./ucm_accept
COPY wheelhouse ./wheelhouse
COPY scripts ./scripts

RUN if [ "${OFFLINE}" = "1" ]; then \
      pip install --no-index --find-links=/build/wheelhouse setuptools wheel; \
      pip install --no-build-isolation --no-index --find-links=/build/wheelhouse /build "evalscope[perf,eval,agentx]==1.15.0" "pyarrow==21.0.0"; \
    else \
      pip install /build "evalscope[perf,eval,agentx]==1.15.0" "pyarrow==21.0.0"; \
    fi && \
    python scripts/patch_evalscope_runtime.py

# 现网运维与排障常用 Python 库（仅在 WITH_PI=1 且非纯 wheelhouse 离线构建时安装）
RUN if [ "${WITH_PI}" = "1" ] && [ "${OFFLINE}" != "1" ]; then \
      pip install \
        requests urllib3 httpx simplejson click toml json5 tenacity sh \
        paramiko redis psutil prometheus-client docker kubernetes \
        rich beautifulsoup4 lxml pypdf openpyxl \
        openai mcp; \
    fi

# 可选阶段：离线预装 Node 22 + pi + pi-web（原生支持 amd64 & arm64；--build-arg WITH_PI=0 可打精简镜像）
FROM node:22-bookworm-slim AS pi-builder
ARG WITH_PI=1
ARG PI_PKG=@mariozechner/pi-coding-agent
ARG PI_WEB_PKG=@agegr/pi-web
RUN mkdir -p /opt/pi-toolbox/bin /opt/pi-node/bin
RUN if [ "${WITH_PI}" = "1" ]; then \
      cp /usr/local/bin/node /opt/pi-node/bin/node && \
      npm install --prefix /opt/pi-toolbox --no-audit --no-fund "${PI_PKG}" "${PI_WEB_PKG}" && \
      npm cache clean --force; \
    fi

# 可选阶段：解压 vdbench 50407 并在 ARM64 自动编译 aarch64.so 原生 JNI 库（amd64 直接使用内置 linux64.so）
FROM debian:bookworm-slim AS vdbench-builder
ARG WITH_VDBENCH=1
COPY packaging/vdbench /tmp/vdbench-pkg
RUN mkdir -p /opt/vdbench50407
RUN if [ "${WITH_VDBENCH}" = "1" ] && [ -f /tmp/vdbench-pkg/vdbench50407.zip ]; then \
      apt-get update && apt-get install -y --no-install-recommends unzip && \
      unzip -oq /tmp/vdbench-pkg/vdbench50407.zip -d /opt/vdbench50407 && \
      chmod +x /opt/vdbench50407/vdbench && \
      if [ "$(uname -m)" = "aarch64" ] && [ -f /tmp/vdbench-pkg/vdbench50407.src.zip ]; then \
        apt-get install -y --no-install-recommends gcc libc6-dev openjdk-17-jdk-headless && \
        mkdir -p /tmp/vdbsrc && unzip -oq /tmp/vdbench-pkg/vdbench50407.src.zip -d /tmp/vdbsrc && \
        SRC_DIR="$(find /tmp/vdbsrc -maxdepth 2 -type d -name src | head -1)" && \
        JNI_DIR="$(find "$SRC_DIR" -maxdepth 2 -type d -name Jni | head -1)" && \
        JAVA_HOME_DIR="$(dirname "$(dirname "$(readlink -f "$(command -v javac)")")")" && \
        mkdir -p "$SRC_DIR/linux" && \
        sed -i "s#vdb=\$mine/vdbench504#vdb=${SRC_DIR}#g" "$JNI_DIR/make.linux" && \
        sed -i "s#java=.*#java=${JAVA_HOME_DIR}#g" "$JNI_DIR/make.linux" && \
        sed -i 's/-m32//g; s/-m64//g' "$JNI_DIR/make.linux" && \
        for f in "$JNI_DIR/vdbjni.h" "$JNI_DIR/vdblinux.c"; do \
          [ -f "$f" ] && sed -i 's/^char ptod_txt\[256\]/extern char ptod_txt[256]/g' "$f"; \
        done && \
        grep -q '^char ptod_txt\[256\]' "$JNI_DIR/vdbjni.c" || printf '\nchar ptod_txt[256];\n' >> "$JNI_DIR/vdbjni.c" && \
        (cd "$JNI_DIR" && ./make.linux || true) && \
        SO_FILE="$(ls "$SRC_DIR/linux/linux64.so" "$SRC_DIR/linux/linux32.so" 2>/dev/null | head -1)" && \
        test -n "$SO_FILE" && cp "$SO_FILE" /opt/vdbench50407/linux/aarch64.so; \
      fi && \
      rm -rf /var/lib/apt/lists/* /tmp/vdbsrc; \
    fi

FROM python:${PYTHON_VERSION}-slim-bookworm

ARG WITH_PI=1
ARG WITH_VDBENCH=1

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    VDBENCH_HOME=/opt/vdbench50407 \
    PATH="/opt/venv/bin:/opt/pi-toolbox/node_modules/.bin:/opt/pi-node/bin:/opt/vdbench50407:${PATH}" \
    EVALSCOPE_CACHE=/opt/ucm-accept/assets/evalscope-cache \
    MODELSCOPE_CACHE=/opt/ucm-accept/assets/modelscope-cache \
    UCM_CONFIG=/etc/ucm-accept/config.yaml \
    UCM_OUTPUTS=/data/outputs \
    UCM_PI_SKILLS_DIR=/opt/ucm-accept/pi-skills \
    TZ=Asia/Shanghai

# 基础运行时 + OpenJDK 17 JRE（供 vdbench 使用）+ 现网网络/存储/进程/中间件排障工具集
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       ca-certificates tini libatomic1 openssl gnupg \
       git curl wget rsync \
       openssh-client telnet sshpass \
       net-tools iproute2 iputils-ping dnsutils traceroute netcat-openbsd socat nmap tcpdump \
       redis-tools postgresql-client sqlite3 \
       jq zip unzip tar gzip bzip2 xz-utils \
       vim less file procps htop lsof strace psmisc uuid-runtime \
       tmux bc diffutils patch expect \
    && if [ "${WITH_VDBENCH}" = "1" ]; then \
         apt-get install -y --no-install-recommends openjdk-17-jre-headless; \
       fi \
    && rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/* \
    && useradd --system --create-home --home-dir /data --shell /bin/bash ucm \
    && mkdir -p /opt/ucm-accept /etc/ucm-accept /data/outputs \
    && chown -R ucm:ucm /data

COPY --from=builder --chown=ucm:ucm /opt/venv /opt/venv
COPY --from=pi-builder --chown=ucm:ucm /opt/pi-toolbox /opt/pi-toolbox
COPY --from=pi-builder --chown=ucm:ucm /opt/pi-node /opt/pi-node
COPY --from=vdbench-builder --chown=ucm:ucm /opt/vdbench50407 /opt/vdbench50407
COPY --chown=ucm:ucm assets/ /opt/ucm-accept/assets/
COPY --chown=ucm:ucm packaging/pi-skills/ /opt/ucm-accept/pi-skills/
COPY packaging/config.offline.yaml /etc/ucm-accept/config.yaml
COPY packaging/entrypoint.sh /usr/local/bin/ucm-accept-entrypoint
RUN chmod +x /usr/local/bin/ucm-accept-entrypoint \
    && chown -R ucm:ucm /opt/ucm-accept

USER ucm
WORKDIR /data
VOLUME ["/data"]

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/ucm-accept-entrypoint"]
