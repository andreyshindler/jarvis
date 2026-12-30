# JARVIS — web chat UI + bridge + Claude Code, supervised by tmux.
FROM node:22-bookworm-slim

ARG CLAUDE_CODE_VERSION=latest
ARG UID=1000
ARG GID=1000

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      python3 python3-venv tmux tini ca-certificates curl git less procps ripgrep tzdata \
 && rm -rf /var/lib/apt/lists/*

RUN npm install -g @anthropic-ai/claude-code@${CLAUDE_CODE_VERSION} && npm cache clean --force

RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir aiohttp==3.* 'edge-tts>=7.2,<8'
ENV PATH="/opt/venv/bin:${PATH}"

# Reuse the image's uid-1000 "node" user as "jarvis" so bind-mounted ./data matches the VPS user.
RUN groupmod -n jarvis node && usermod -l jarvis -d /home/jarvis -m node \
 && if [ "$(id -g jarvis)" != "${GID}" ]; then groupmod -g ${GID} jarvis; fi \
 && if [ "$(id -u jarvis)" != "${UID}" ]; then usermod -u ${UID} -g ${GID} jarvis; fi \
 && mkdir -p /data /agent /app && chown -R jarvis:jarvis /data /agent /app /home/jarvis

COPY docker/tmux.conf /etc/tmux.conf
COPY docker/start.sh docker/jarvis-claude /usr/local/bin/
COPY --chown=jarvis:jarvis agent/ /agent/
COPY --chown=jarvis:jarvis app/ /app/
RUN chmod +x /usr/local/bin/start.sh /usr/local/bin/jarvis-claude

USER jarvis
WORKDIR /agent
ENV JARVIS_DATA=/data \
    JARVIS_AGENT_DIR=/agent \
    JARVIS_HTML=/app/jarvis.html \
    CLAUDE_CONFIG_DIR=/home/jarvis/.claude \
    DISABLE_AUTOUPDATER=1 \
    TERM=xterm-256color \
    LANG=C.UTF-8 \
    TZ=Asia/Jerusalem

EXPOSE 18788
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s \
  CMD curl -fsS http://127.0.0.1:18788/health || exit 1

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["/usr/local/bin/start.sh"]
