ARG BUILDKIT_CONTEXT_KEEP_GIT_DIR=1

# Stage 1: Build Vue 3 + Vite + Tailwind frontend (Debian Bookworm glibc matches runtime stage)
FROM node:22-bookworm-slim AS web-builder
ARG BUILDKIT_CONTEXT_KEEP_GIT_DIR=1
WORKDIR /build/web

COPY web/package.json web/package-lock.json* ./
RUN npm ci || npm install

COPY plugins/ ../plugins/
COPY web/ ./
RUN npm run build

# Stage 2: Python 3.12 FastAPI + Playwright + NumPy + Git/Node runtime serving API, WS & static web/dist on :8080
FROM python:3.12-slim-bookworm AS runtime
ARG BUILDKIT_CONTEXT_KEEP_GIT_DIR=1
ARG GIT_REPO_URL=https://github.com/vipulul/STANCE-HRZN-LINK.git
ARG GIT_BRANCH=main
WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Europe/Bucharest \
    HRZN_PORT=8080 \
    HRZN_DATA_DIR=/app/data

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates tzdata libatomic1 libstdc++6 fonts-jetbrains-mono \
    && rm -rf /var/lib/apt/lists/*

COPY --from=web-builder /usr/local/bin/node /usr/local/bin/node
COPY --from=web-builder /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && git --version && node --version && npm --version

RUN git config --system --add safe.directory /app \
    && git config --system core.fileMode false

COPY server/requirements.txt ./server/requirements.txt
RUN pip install --no-cache-dir -r server/requirements.txt \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

COPY . .
RUN mkdir -p /opt/hrzn-builtin-plugins && cp -a ./plugins/. /opt/hrzn-builtin-plugins/

RUN if [ ! -d .git ]; then \
      git init -b "${GIT_BRANCH}" \
      && git remote add origin "${GIT_REPO_URL}" \
      && git fetch --depth=20 origin "${GIT_BRANCH}" \
      && git reset --mixed "origin/${GIT_BRANCH}"; \
    else \
      rm -f ".git/refs/tags/${GIT_BRANCH}" ".git/refs/remotes/${GIT_BRANCH}"; \
      git remote set-url origin "${GIT_REPO_URL}" 2>/dev/null || git remote add origin "${GIT_REPO_URL}"; \
      git config --replace-all remote.origin.fetch "+refs/heads/*:refs/remotes/origin/*"; \
      git checkout -B "${GIT_BRANCH}"; \
    fi \
    && git update-ref "refs/remotes/origin/${GIT_BRANCH}" HEAD \
    && (git branch --set-upstream-to="origin/${GIT_BRANCH}" "${GIT_BRANCH}" || true)

COPY --from=web-builder /build/web/node_modules ./web/node_modules
COPY --from=web-builder /build/web/dist ./web/dist

RUN mkdir -p /app/data

EXPOSE 8080

CMD ["uvicorn", "server.main:app", "--host", "0.0.0.0", "--port", "8080"]
