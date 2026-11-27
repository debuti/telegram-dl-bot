FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py .

ENV TELEGRAM_BOT_DL_FOLDER=/download \
    TELEGRAM_BOT_SESSION_FOLDER=/data \
    PYTHONUNBUFFERED=1

ENTRYPOINT ["python3", "./bot.py", "-v"]
