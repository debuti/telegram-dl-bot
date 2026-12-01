Telegram bot that downloads the videos, photos and files you send it to the server, several at a time.

- bot.py: the bot. Only answers allowed users, names files from the caption (cleaned up), never overwrites, downloads each file over several connections, retries errors and keeps the queue across restarts. One status message per chat shows a progress bar per file, with buttons to reorder, start now, pause, resume, rename, choose its folder, cancel and set how many run at once. Tells Jellyfin and Plex about each new file so it shows up at once. Commands: /settings (folder picker, parallelism), /status, /space, /history.
- tests/test_bot.py: offline tests with a fake Telegram client.
- Dockerfile / compose.yaml: runs it in Docker, deployed with `app deploy` (appd). Downloads go to TELEGRAM_BOT_DL_FOLDER; session, queue and history are kept in ./data.
