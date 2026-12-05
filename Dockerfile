FROM python:3.12-slim

# Keep in step with the desktop Anki version (sync refuses clients that are too old)
ARG ANKI_VERSION=26.9.4
RUN pip install --no-cache-dir "anki==${ANKI_VERSION}" tzdata

RUN useradd --uid 1000 --create-home mirror
USER mirror
WORKDIR /app
COPY mirror.py .

ENV DATA_DIR=/data PYTHONUNBUFFERED=1
EXPOSE 8080
HEALTHCHECK --interval=5m --timeout=10s --start-period=30s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=5)"
CMD ["python", "mirror.py", "run"]
