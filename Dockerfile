FROM python:3.12

RUN apt update \
 && apt install \
      git \
      ca-certificates

RUN git clone https://github.com/debuti/telegram-dl-bot.git /app \
 && python3 -m pip install telethon

WORKDIR /app

RUN chmod +x /app/bot.py

ENTRYPOINT python3 ./bot.py \
             --download-folder /download 
