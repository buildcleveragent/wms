FROM python:3.12.15-slim-trixie@sha256:a0f57064cbdcd6285fa45f51237ab0b35ea8ebaed06a1f5973e89e19dfb86704 AS base
ARG DEBIAN_MIRROR=https://deb.debian.org
RUN sed -i "s|http://deb.debian.org/|${DEBIAN_MIRROR}/|g" /etc/apt/sources.list.d/debian.sources \
    && apt-get -o APT::Update::Error-Mode=any -o Acquire::Retries=2 \
        -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 update \
    && apt-get upgrade -y --no-install-recommends

FROM base AS builder

RUN apt-get install -y --no-install-recommends \
    build-essential default-libmysqlclient-dev pkg-config libffi-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build
COPY requirements/prod.txt requirements/prod.txt
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip wheel --index-url "$PIP_INDEX_URL" --require-hashes --no-cache-dir --wheel-dir /wheels -r requirements/prod.txt

FROM base AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH="/opt/venv/bin:$PATH"
RUN apt-get install -y --no-install-recommends \
    libmariadb3 libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz0b libharfbuzz-subset0 \
    libjpeg62-turbo libopenjp2-7 libffi8 fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/* \
    && python -m venv /opt/venv \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin wms
RUN --mount=type=bind,from=builder,source=/wheels,target=/wheels \
    pip install --no-cache-dir --no-index --find-links=/wheels /wheels/*

WORKDIR /app
COPY --chown=wms:wms . /app
RUN chmod +x /app/docker/start-web.sh /app/docker/start-scheduler.sh /app/docker/release.sh
RUN install -d -o 10001 -g 10001 -m 0755 /app/staticfiles /app/media \
    && install -d -o 10001 -g 10001 -m 0700 /app/private_close /app/private_exports /app/private_returns /app/private_arrivals
USER wms
EXPOSE 8000
CMD ["/app/docker/start-web.sh"]
