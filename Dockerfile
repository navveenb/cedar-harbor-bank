FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY services ./services
COPY scripts ./scripts
COPY telemetry ./telemetry

# Do not run as root inside the container. /srv/traces belongs to that user, so
# the shared "traces" volume (V7) starts out writable for it.
RUN useradd --create-home --uid 10001 bank && mkdir -p /srv/traces && chown bank /srv/traces
USER bank

EXPOSE 8000
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
