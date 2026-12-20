# Sidus: a web UI for Claude Code sessions, backed by tmux.
FROM python:3.12-slim-bookworm

ARG UID=1000
ARG GID=1000
# Claude Code version to install: stable, latest, or a version number like 2.1.310.
ARG CLAUDE_VERSION=stable
# Extra Debian packages your sessions need (compilers, language runtimes, ...), space separated.
ARG EXTRA_PACKAGES=""
# Let Claude install packages with sudo (each sudo command still asks you first). Set to false to turn off.
ARG ALLOW_SUDO=true

ENV LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DISABLE_AUTOUPDATER=1 \
    SHELL=/bin/bash \
    SIDUS_DATA_DIR=/data \
    SIDUS_PORT=7878 \
    SIDUS_SANDBOX=off

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      tmux git curl ca-certificates ripgrep jq less nano procps openssh-client tini zstd unzip sudo \
      $EXTRA_PACKAGES \
 && rm -rf /var/lib/apt/lists/*

# GitHub CLI: links GitHub in Settings so sessions can clone, pull, and push over HTTPS without SSH keys.
RUN install -d -m 755 /etc/apt/keyrings \
 && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg -o /etc/apt/keyrings/githubcli-archive-keyring.gpg \
 && chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/github-cli.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends gh \
 && rm -rf /var/lib/apt/lists/*

# Claude Code native build, installed system-wide. Rebuild the image to update it.
RUN mkdir -p /tmp/ci \
 && HOME=/tmp/ci bash -c "curl -fsSL https://claude.ai/install.sh | bash -s ${CLAUDE_VERSION}" \
 && cp -L /tmp/ci/.local/bin/claude /usr/local/bin/claude \
 && rm -rf /tmp/ci \
 && claude --version

RUN groupadd -g ${GID} sidus 2>/dev/null || true \
 && useradd -m -u ${UID} -g ${GID} -s /bin/bash sidus \
 && mkdir -p /data /etc/sidus && chown ${UID}:${GID} /data \
 && install -d -o ${UID} -g ${GID} /home/sidus/.claude /home/sidus/.codex \
 && apt-mark showmanual > /etc/sidus/base-packages.txt \
 && if [ "$ALLOW_SUDO" = "true" ]; then \
      echo 'sidus ALL=(ALL) NOPASSWD: ALL' > /etc/sudoers.d/sidus && chmod 440 /etc/sudoers.d/sidus; \
    fi

# Claude asks before every sudo command, and knows it's in a container where it can install packages.
COPY docker/claude-settings.json docker/container-prompt.md /etc/sidus/
COPY docker/apt-remember /etc/apt/apt.conf.d/99sidus-remember
RUN if [ "$ALLOW_SUDO" != "true" ]; then \
      printf '# Running inside Sidus\n\nThis session runs in a Docker container without sudo. If a task needs a missing system tool, tell the user to add it to EXTRA_PACKAGES in .env and rebuild.\n' > /etc/sidus/container-prompt.md; \
    fi
ENV SIDUS_CLAUDE_BASE_ARGS="--settings /etc/sidus/claude-settings.json --append-system-prompt-file /etc/sidus/container-prompt.md"

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY sidus ./sidus
COPY docker/entrypoint.sh /usr/local/bin/sidus-entrypoint
# A Windows checkout can turn line endings into CRLF, which breaks the scripts. Strip any stray CRs.
RUN sed -i 's/\r$//' /usr/local/bin/sidus-entrypoint /etc/apt/apt.conf.d/99sidus-remember \
      /etc/sidus/container-prompt.md /app/sidus/tmux.conf \
 && chmod +x /usr/local/bin/sidus-entrypoint

USER sidus
EXPOSE 7878
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s CMD curl -fs http://127.0.0.1:7878/api/me -o /dev/null -w '%{http_code}' | grep -qE '200|401' || exit 1
ENTRYPOINT ["/usr/bin/tini", "--", "sidus-entrypoint"]
