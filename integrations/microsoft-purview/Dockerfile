FROM public.ecr.aws/docker/library/python:3.11-slim

WORKDIR /app

RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

RUN apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && apt-get install -y --no-install-recommends curl bash \
 && rm -rf /var/lib/apt/lists/*

# setuptools is install-time tooling with its own CVEs (vendored wheel, jaraco.context); nothing imports it at runtime.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && pip uninstall -y setuptools \
 && /usr/local/bin/python3 -m pip uninstall -y setuptools

COPY . .

# Build stamp for /debug/loaded-config and the User-Agent sent to Graph
ARG BUILD_REF
ENV BUILD_REF=${BUILD_REF:-unknown}

RUN useradd --create-home --no-log-init --uid 10001 app
USER app

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD curl -fsS http://127.0.0.1:8000/health || exit 1
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
