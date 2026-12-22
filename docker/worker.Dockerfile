FROM python:3.12-slim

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

# Review F10: pin opencode by version and checksum instead of piping the live
# installer into a shell. The vendor's install script is mutable and its hash
# changes whenever upstream edits it, breaking reproducible builds. The npm
# release tarball is immutable; fetch it, verify sha256, then extract the
# binary. Bump both ARGs together on upgrade; a changed checksum fails the
# build and a missing pin never installs silently.
ARG OPENCODE_VERSION=1.19.6
ARG OPENCODE_TARBALL_SHA256=378f7ba827c63e61390e35b9b26336c56b202bfe71a531cd10b488da771321ff
RUN test -n "${OPENCODE_TARBALL_SHA256}" \
    && curl -fsSL --retry 3 "https://registry.npmjs.org/opencode-linux-x64/-/opencode-linux-x64-${OPENCODE_VERSION}.tgz" \
       -o /tmp/opencode.tgz \
    && echo "${OPENCODE_TARBALL_SHA256}  /tmp/opencode.tgz" | sha256sum -c - \
    && mkdir -p /tmp/opencode \
    && tar -xzf /tmp/opencode.tgz -C /tmp/opencode --strip-components=2 package/bin/opencode \
    && install -m 0755 /tmp/opencode/opencode /usr/local/bin/opencode \
    && rm -rf /tmp/opencode.tgz /tmp/opencode \
    && test "$(opencode --version)" = "${OPENCODE_VERSION}"

# The compose stack runs as ${UID:-1000}:${GID:-1000} (host user). ssh(1)
# refuses to start without a passwd entry for that uid, so give it one.
RUN groupadd -g 1000 hostuser \
    && useradd -u 1000 -g 1000 -M -s /usr/sbin/nologin hostuser

USER 10001:10001

ENV WORKSPACE_ROOT=/workspace

CMD ["python", "-m", "memnc.worker"]
