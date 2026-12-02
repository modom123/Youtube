FROM python:3.12-slim

# Prevent Python from writing .pyc files and enable unbuffered output
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    espeak-ng \
    libsm6 \
    libxext6 \
    fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

# Create non-root user
RUN groupadd --gid 1000 appuser \
    && useradd --uid 1000 --gid 1000 --create-home appuser

# Create persistent data directory
RUN mkdir -p /data && chown appuser:appuser /data

WORKDIR /app

# Install Python dependencies first (layer caching)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY . .

# Ensure ownership
RUN chown -R appuser:appuser /app

# The container starts as root only long enough for docker-entrypoint.sh to make
# the data volume writable (Railway mounts volumes owned by root), then the app
# runs as appuser via setpriv.
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod 755 /usr/local/bin/docker-entrypoint.sh
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]

EXPOSE 5000

# One image, two sites. APP_MODULE selects which app this service runs:
#   app:app         → Social Optimize (default)
#   iff.server:app  → Investing For Your Future (investing4thefuture.com)
ENV APP_MODULE=app:app
CMD ["sh", "-c", "exec gunicorn -c gunicorn.conf.py \"$APP_MODULE\""]
