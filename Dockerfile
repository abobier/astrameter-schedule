FROM python:3.12-slim

LABEL org.opencontainers.image.source="https://github.com/abobier/astrameter-schedule" \
      org.opencontainers.image.description="Programmable seasonal and time-of-use scheduler with web UI for AstraMeter" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Europe/Brussels

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin appuser

WORKDIR /app
COPY app/ /app/app/

RUN mkdir -p /data && chown -R appuser:appuser /app /data

USER appuser

EXPOSE 52500

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:52500/api/schedule/health', timeout=3)" || exit 1

CMD ["python3", "-m", "app.main"]
