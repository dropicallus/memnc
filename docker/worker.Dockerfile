# Base image pinned by digest: resolved
# via the Docker Hub registry API (docker manifest inspect equivalent),
# multi-arch index for tag 3.12-slim.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    HOME=/tmp

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir . pytest pytest-asyncio \
    && groupadd -g 10001 mesh \
    && useradd -u 10001 -g 10001 -s /usr/sbin/nologin mesh \
    && mkdir -p /workspace \
    && chown -R mesh:mesh /workspace

# Coding harnesses are a user choice, not an image default: ship BOTH
# opencode and pi. Pi is a Node bundle (bin.pi -> dist/bundle/cli.js), so the
# runtime needs Node >= 22.19. Node goes to /usr/local (rootfs is read_only,
# /tmp is tmpfs) and npm's global prefix stays there, like opencode above.
ARG NODE_VERSION=v22.24.0
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates openssh-client git xz-utils \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL https://nodejs.org/dist/${NODE_VERSION}/node-${NODE_VERSION}-linux-x64.tar.xz \
       | tar -xJ -C /usr/local --strip-components=1 \
    && HOME=/usr/local npm install -g --no-fund --no-audit @earendil-works/pi-coding-agent \
    && test -x /usr/local/bin/pi && pi --version

# Review F10: pin the opencode installer (opencode-installer==1.19.5) by
# version and checksum instead of piping the live script into a shell. The
# script is fetched to a file, its sha256 checksum is verified against the
# recorded value, and only then executed with the pinned version. Bump both
# ARGs together on upgrade; a changed or missing checksum fails the build.
ARG OPENCODE_VERSION=1.19.6
# sha256 of the install script recorded for OPENCODE_VERSION; the build
# aborts until the value is filled in, so a missing pin never installs
# silently. Record it with: sha256sum <(curl -fsSL https://opencode.ai/install)
ARG OPENCODE_INSTALL_SHA256=63662e2a1afe320ec3eda1a52b3ce9dad20af7fe6eb8a5779da8eb3878298f5e
RUN curl -fsSL https://opencode.ai/install -o /tmp/opencode-install.sh \
    && if [ -n "${OPENCODE_INSTALL_SHA256}" ]; then \
         echo "${OPENCODE_INSTALL_SHA256}  /tmp/opencode-install.sh" | sha256sum -c -; \
       else \
         echo "OPENCODE_INSTALL_SHA256 is not set: refusing to run an unpinned installer" >&2; \
         exit 1; \
       fi \
    && HOME=/usr/local bash /tmp/opencode-install.sh --version "${OPENCODE_VERSION}" \
    && rm -f /tmp/opencode-install.sh \
    && ln -s /usr/local/.opencode/bin/opencode /usr/local/bin/opencode \
    && chmod -R a+rX /usr/local/.opencode \
    && test "$(opencode --version)" = "${OPENCODE_VERSION}"

# The compose stack runs as ${UID:-1000}:${GID:-1000} (host user). ssh(1)
# refuses to start without a passwd entry for that uid, so give it one.
RUN groupadd -g 1000 hostuser \
    && useradd -u 1000 -g 1000 -M -s /usr/sbin/nologin hostuser

USER 10001:10001

ENV WORKSPACE_ROOT=/workspace

CMD ["python", "-m", "memnc.worker"]
