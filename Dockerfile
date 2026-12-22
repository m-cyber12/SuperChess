FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends stockfish \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV STOCKFISH_PATH=/usr/games/stockfish
ENV MAX_THREADS=0
ENV MAX_HASH_MB=0
ENV STOCKFISH_MOVE_SECONDS=30
ENV PORT=8000
EXPOSE 8000
CMD ["gunicorn", "--worker-class", "gthread", "--workers", "1", "--threads", "16", "--timeout", "3600", "-b", "0.0.0.0:8000", "app:app"]
