Telegram bot that downloads the videos and files you send it to the server, one at a time, in order.

- bot.py: the bot. Only answers allowed users, takes the file name from the caption (or from a text sent just before), never overwrites a file, and reports progress and errors in the chat.
- Dockerfile / docker-compose.yml: runs it in Docker. Downloads go to TELEGRAM_BOT_DL_FOLDER and the session is kept in ./data.
