FROM public.ecr.aws/docker/library/python:3.11-slim

WORKDIR /app

RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends curl \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py .
COPY bridge/ bridge/

ARG BUILD_REF
ENV BUILD_REF=${BUILD_REF:-unknown}

RUN useradd --create-home --no-log-init --uid 10001 app
USER app

EXPOSE 8080 8443
HEALTHCHECK --interval=30s --timeout=5s CMD curl -fsSk "$( [ "$BRIDGE_PLAIN_HTTP" = "true" ] && echo http://127.0.0.1:8080 || echo https://127.0.0.1:8443 )/healthz" || exit 1
CMD ["python", "main.py"]
