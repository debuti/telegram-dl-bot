Telegram bot that downloads the videos and files you send it to the server, several at a time.

- bot.py: the bot. Only answers allowed users, takes the file name from the caption (or from a text sent just before), never overwrites a file, and keeps one status message in the chat with a progress bar per file and buttons to reorder, start now, pause, resume, cancel and change how many run at once.
- Dockerfile / docker-compose.yml: runs it in Docker. Downloads go to TELEGRAM_BOT_DL_FOLDER and the session is kept in ./data.
