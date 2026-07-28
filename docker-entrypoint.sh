#!/bin/sh
set -eu

port=${PORT:-8080}
workers=${WEB_CONCURRENCY:-1}

exec uvicorn fastgpt_middleware_fixed:app \
  --host 0.0.0.0 \
  --port "$port" \
  --workers "$workers" \
  --proxy-headers
