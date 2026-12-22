# syntax=docker/dockerfile:1
FROM --platform=linux/amd64 python:3.15-slim
WORKDIR /srv/coach
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
ADD --checksum=sha256:4e4eea994ca6eb684ac161b897e1871aa286d900b57cd7a0a813c96cdc394fb9 --chmod=755 \
    https://downloads.claude.ai/claude-code-releases/2.1.347/linux-x64/claude /usr/local/bin/claude
RUN HOME=/tmp claude --version
COPY requirements.txt .
RUN pip install --only-binary :all: -r requirements.txt
COPY app ./app
COPY static ./static
RUN useradd -r -u 10001 coach && mkdir -p data && chown coach data
USER coach
ENV COACH_DB=/srv/coach/data/coach.db
# The proxy in front reaches the container through Docker, which uses these addresses; only from there is X-Forwarded-For believed.
ENV FORWARDED_ALLOW_IPS=127.0.0.1,172.16.0.0/12
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--timeout-graceful-shutdown", "8"]
