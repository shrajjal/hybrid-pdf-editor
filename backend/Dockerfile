# One image serves the API and the worker (design Section 16.1). The command is set per service
# in docker-compose.yml.
#
# Stages:
#   base     system packages, pinned Python dependencies, the app, the non-root user
#   dev      base + test tools + tests/          (docker compose run --rm backend-test)
#   runtime  base, run as the non-root user      (default: last stage)

FROM python:3.12-slim-bookworm AS base

# Space-separated Tesseract language codes, e.g. "eng deu fra chi_sim".
ARG TESSERACT_LANGS="eng"
# UID/GID 1000 matches the usual host user, so the ./storage bind mount is writable on Linux hosts.
ARG APP_UID=1000
ARG APP_GID=1000

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app

# tesseract-ocr (+ language packs), ghostscript: ocrmypdf
# pngquant: ocrmypdf --optimize 2 and 3
# libpango-1.0-0, libpangoft2-1.0-0, libharfbuzz0b: WeasyPrint text layout
# fonts-liberation, fonts-dejavu-core: fonts available to WeasyPrint (no network font fetching)
# curl: API container healthcheck
RUN set -eux; \
    lang_pkgs=""; \
    for lang in ${TESSERACT_LANGS}; do \
        lang_pkgs="${lang_pkgs} tesseract-ocr-$(echo "${lang}" | tr '_' '-')"; \
    done; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        tesseract-ocr \
        ${lang_pkgs} \
        ghostscript \
        pngquant \
        libpango-1.0-0 \
        libpangoft2-1.0-0 \
        libharfbuzz0b \
        fonts-liberation \
        fonts-dejavu-core \
        curl; \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml requirements.lock ./
RUN pip install -r requirements.lock
COPY app ./app
RUN pip install -e . --no-deps

RUN groupadd --gid "${APP_GID}" app \
    && useradd --create-home --uid "${APP_UID}" --gid "${APP_GID}" app \
    && mkdir -p /app/storage \
    && chown -R app:app /app/storage

EXPOSE 8000


# ---------------------------------------------------------------- dev: tests in a Linux container
FROM base AS dev

# The [dev] extra from pyproject.toml. These are not in requirements.lock, so they are unpinned;
# psutil (used by the process tests) is already pinned in the lock via pymupdf.
RUN pip install ruff mypy pytest pytest-asyncio httpx "fakeredis[lua]"
COPY tests ./tests

USER app
# No cache provider: /app is root-owned, and the bind-mounted sources are read-only.
CMD ["pytest", "-q", "-p", "no:cacheprovider"]


# ---------------------------------------------------------------- runtime (default target)
FROM base AS runtime

USER app
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
