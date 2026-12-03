FROM python:3.11.4-slim-bookworm@sha256:17d62d681d9ecef20aae6c6605e9cf83b0ba3dc247013e2f43e1b5a045ad4901
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*
COPY requirements-runtime.lock ./
RUN python -m pip install --no-cache-dir -r requirements-runtime.lock && python -m pip check
COPY main.py ./
COPY src ./src
COPY config/pipeline.local.json ./config/pipeline.local.json
RUN mkdir -p data/raw/fpl_api data/processed/modelling data/pipeline \
    && python -m src.refresh_fpl_incremental --check-runtime
