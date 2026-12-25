# =============================================================================
# WHartTest 3.0 Production Dockerfile (Platform Base: Control Plane + Web UI)
# =============================================================================
# 前端产物在镜像内构建：不依赖构建机先跑 `pnpm -C apps/web run build`，也就不会出现
# 「镜像里没有 apps/web/dist、前端整片失效」的静默缺陷；构建末尾校验 app.html 存在，缺失即失败。
# 预置插件前端（test-cases / requirements / ui-automation / voice-input）的 dist 同样在 web 阶段构建，不再随源码入库。
#
# 构建参数都有默认值，不传即上游官方镜像与官方源；CI / 内网构建访问不了 Docker Hub 或外网源时再换：
#   NODE_IMAGE / PYTHON_IMAGE  基础镜像（仓库里的同版本镜像）
#   NPM_REGISTRY / PYPI_INDEX  依赖下载源
ARG NODE_IMAGE=node:22-slim
ARG PYTHON_IMAGE=python:3.12-slim
ARG NPM_REGISTRY=https://registry.npmjs.org
ARG PYPI_INDEX=https://pypi.org/simple

FROM ${NODE_IMAGE} AS web
ARG NPM_REGISTRY

WORKDIR /build

RUN npm install --global --registry="$NPM_REGISTRY" pnpm@11.7.0
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
COPY apps/web/package.json ./apps/web/package.json
COPY packages/ui-kit/package.json ./packages/ui-kit/package.json
COPY packages/ui-plugin-sdk/package.json ./packages/ui-plugin-sdk/package.json
COPY packages/plugin-frontend-kit/package.json ./packages/plugin-frontend-kit/package.json
COPY bundled-plugins/test-cases/frontend/package.json ./bundled-plugins/test-cases/frontend/package.json
COPY bundled-plugins/api-testing/frontend/package.json ./bundled-plugins/api-testing/frontend/package.json
COPY bundled-plugins/requirements/frontend/package.json ./bundled-plugins/requirements/frontend/package.json
COPY bundled-plugins/ui-automation/frontend/package.json ./bundled-plugins/ui-automation/frontend/package.json
COPY bundled-plugins/voice-input/frontend/package.json ./bundled-plugins/voice-input/frontend/package.json
RUN pnpm install --frozen-lockfile --registry="$NPM_REGISTRY"
COPY packages/ui-kit ./packages/ui-kit
COPY packages/ui-plugin-sdk ./packages/ui-plugin-sdk
COPY packages/plugin-frontend-kit ./packages/plugin-frontend-kit
COPY apps/web ./apps/web
COPY bundled-plugins/test-cases/frontend ./bundled-plugins/test-cases/frontend
COPY bundled-plugins/api-testing/frontend ./bundled-plugins/api-testing/frontend
COPY bundled-plugins/requirements/frontend ./bundled-plugins/requirements/frontend
COPY bundled-plugins/ui-automation/frontend ./bundled-plugins/ui-automation/frontend
COPY bundled-plugins/voice-input/frontend ./bundled-plugins/voice-input/frontend
# 6 个前端包构建期互不依赖：并发构建以显著压缩镜像构建耗时，随后逐一校验入口产物
RUN pnpm --workspace-concurrency=4 --parallel \
      --filter wharttest-test-cases-ui \
      --filter wharttest-api-testing-ui \
      --filter wharttest-requirements-ui \
      --filter wharttest-ui-automation-ui \
      --filter wharttest-voice-input-ui \
      --filter @wharttest/web run build && \
    test -f apps/web/dist/app.html && \
    test -f bundled-plugins/test-cases/frontend/dist/index.html && \
    test -f bundled-plugins/api-testing/frontend/dist/index.html && \
    test -f bundled-plugins/requirements/frontend/dist/index.html && \
    test -f bundled-plugins/ui-automation/frontend/dist/index.html && \
    test -f bundled-plugins/voice-input/frontend/dist/index.html

FROM ${PYTHON_IMAGE} AS base
ARG PYPI_INDEX

# WHARTTEST_ROOT 是镜像内的显式根：packs / docs / apps/web/dist 都在 /app 下，
# wharttest_contracts.paths 以它为准。非 editable 安装（下面的 uv pip install --system）
# 会把包装进 site-packages，靠「相对包文件数父目录」推根会落到 /usr/local 上。
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    WHARTTEST_ROOT=/app \
    WHARTTEST_STORAGE_DIR=/var/lib/wharttest/storage \
    WHARTTEST_BUNDLED_PLUGINS_DIR=/app/bundled-plugins

WORKDIR /app

# Install uv for deterministic workspace installation
RUN pip install --no-cache-dir --index-url "$PYPI_INDEX" uv

# Copy workspace manifests & packages
COPY pyproject.toml ./
COPY packages ./packages
COPY apps ./apps
COPY plugin-devkit/backend-sdk ./plugin-devkit/backend-sdk
COPY packs ./packs
COPY bundled-plugins ./bundled-plugins
COPY examples ./examples
COPY docs ./docs
COPY migrations ./migrations
COPY alembic.ini ./

# 前端只认镜像内构建的产物（构建机上的 apps/web/dist 与插件前端 dist、node_modules 已被 .dockerignore 排除）。
COPY --from=web /build/apps/web/dist ./apps/web/dist
COPY --from=web /build/bundled-plugins/test-cases/frontend/dist ./bundled-plugins/test-cases/frontend/dist
COPY --from=web /build/bundled-plugins/api-testing/frontend/dist ./bundled-plugins/api-testing/frontend/dist
COPY --from=web /build/bundled-plugins/requirements/frontend/dist ./bundled-plugins/requirements/frontend/dist
COPY --from=web /build/bundled-plugins/ui-automation/frontend/dist ./bundled-plugins/ui-automation/frontend/dist
COPY --from=web /build/bundled-plugins/voice-input/frontend/dist ./bundled-plugins/voice-input/frontend/dist

RUN mkdir -p /var/lib/wharttest/storage && \
    uv pip install --system --no-cache --index-url "$PYPI_INDEX" \
      ./packages/contracts \
      ./packages/kernel \
      ./packages/licensing \
      ./packages/services \
      ./packages/plugins \
      ./packages/ai \
      ./plugin-devkit/backend-sdk \
      ./apps/server

EXPOSE 8080

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=3)"

CMD ["wharttest", "server", "--host", "0.0.0.0", "--port", "8080"]
