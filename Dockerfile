# --- Frontend build: TypeScript -> /build/dist/main.js -------------------
FROM node:22-slim AS frontend
WORKDIR /build
COPY app/frontend/package.json app/frontend/tsconfig.json ./
RUN npm install --no-audit --no-fund
COPY app/frontend/main.ts ./
RUN ./node_modules/.bin/tsc -p tsconfig.json

# --- Runtime: Python backend + ffmpeg -------------------------------------
FROM python:3.13-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg tzdata ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY app/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY app/main.py app/gui.html /app/
COPY --from=frontend /build/dist/main.js /app/static/gui.js

RUN mkdir -p /app/config /app/go2rtc-config /app/static /recordings

EXPOSE 8099
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8099"]
