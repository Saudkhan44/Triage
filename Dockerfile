FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    ENVIRONMENT=prod

WORKDIR /app

# Install dependencies first: this layer is reused when only the code changes.
COPY requirements.txt .
RUN pip install -r requirements.txt

# Only the application is copied in (see .dockerignore): no .env, tests or data.
COPY app ./app

RUN useradd --create-home appuser
USER appuser

EXPOSE 8000

# Hosts set PORT; locally it falls back to 8000. `exec` lets the server receive
# the stop signal so it can close the AI client cleanly.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]