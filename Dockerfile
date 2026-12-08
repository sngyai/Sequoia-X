FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    PATH="/app/.venv/bin:${PATH}"

WORKDIR /app

ARG TARGETARCH
RUN if [ "$TARGETARCH" != "amd64" ]; then \
        echo "Use --platform linux/amd64 for the locked AkShare dependencies." >&2; \
        exit 1; \
    fi

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir uv==0.13.12
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

RUN curl -fsSL https://github.com/aptible/supercronic/releases/download/v0.2.52/supercronic-linux-amd64 \
    -o /usr/local/bin/supercronic \
    && echo "e618162b8c48b42027460defcfebf68349011c99c65e263a9965623a035be48f  /usr/local/bin/supercronic" \
        | sha256sum -c - \
    && chmod 0755 /usr/local/bin/supercronic

COPY main.py crontab ./
COPY sequoia_x/ ./sequoia_x/

CMD ["supercronic", "/app/crontab"]
