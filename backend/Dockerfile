FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app

# tesseract-ocr, ghostscript: ocrmypdf
# libpango-1.0-0, libpangoft2-1.0-0, libharfbuzz0b: WeasyPrint text layout
# fonts-liberation, fonts-dejavu-core: fonts available to WeasyPrint (no network font fetching)
# curl: container healthcheck
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        tesseract-ocr \
        tesseract-ocr-eng \
        ghostscript \
        libpango-1.0-0 \
        libpangoft2-1.0-0 \
        libharfbuzz0b \
        fonts-liberation \
        fonts-dejavu-core \
        curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml requirements.lock ./
RUN pip install -r requirements.lock
COPY app ./app
RUN pip install -e . --no-deps

# Non-root user. UID 1000 matches the common host user so the ./storage bind mount is writable.
RUN useradd --create-home --uid 1000 app \
    && mkdir -p /app/storage \
    && chown -R app:app /app/storage
USER app

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
