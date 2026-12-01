# Telegram Video Downloader Bot

This bot allows you to download videos, photos and files from Telegram channels or groups, several at a time. The script uses Telethon for interacting with the Telegram API, so no other tools are required.

## How It Works

The bot listens for incoming messages in Telegram.

If the message contains a video, photo or file, it gets queued for download.

The bot downloads each file sequentially and updates the user with the progress.

## Prerequisites

Before running the script, make sure you have the following:

* Python 3.7 or higher

* Telethon library (`python3 -m pip install telethon`)

## Setting Up

### Obtain Telegram API Credentials

You will need the following credentials from Telegram to run the bot:

- `api_id`
- `api_hash`
- `bot_token`

You can obtain the `api_id` and `api_hash` by following these steps:

1. Go to [Telegram's Developer API page](https://core.telegram.org/api/obtaining_api_id).
2. Sign in with your Telegram account.
3. Create a new application and get the `api_id` and `api_hash`.

For the `bot_token`, you'll need to create a bot via [BotFather](https://telegram.me/BotFather) on Telegram and retrieve the token.

### Set the Environment Variables

You can set your environment variables by creating a `.env` file in the root directory of your project. Below is an example `.env` file:

```bash
# .env file

# Telegram API credentials
TELEGRAM_BOT_API_ID=your_api_id
TELEGRAM_BOT_API_HASH=your_api_hash
TELEGRAM_BOT_TOKEN=your_bot_token

# Comma-separated Telegram user IDs allowed to use the bot (empty = nobody)
TELEGRAM_BOT_ALLOWED_USERS=123456789

# Number of simultaneous downloads
TELEGRAM_BOT_PARALLEL=3

# Parallel connections per file
TELEGRAM_BOT_SEGMENTS=4

# Default download folder
TELEGRAM_BOT_DL_FOLDER=/path/to/downloads
```

Alternatively, you can set the environment variables manually or through the command line.

Only the users listed in `TELEGRAM_BOT_ALLOWED_USERS` can use the bot; messages from anyone else are ignored and their ID is logged (handy to find your own ID).

## Behaviour

- The file name is the first line of the media caption, or a text sent up to 5 s before the media, or the original file name, or the current date. Emojis, symbols and underscores are removed.
- Existing files are never overwritten: `name (1).mp4`, `name (2).mp4`...
- Files are downloaded as `name.ext.part` and renamed when complete.
- Up to `TELEGRAM_BOT_PARALLEL` files (3 by default) download at the same time; the rest wait in the queue.
- A single status message per chat shows every file of the batch with a progress bar, percentage and speed. It moves to the bottom of the chat when new files arrive.
- A failed download is shown as failed and the queue goes on with the next one.
- The status message has buttons for each file (numbered as in the list):
  - ⏫ move it to the front of the queue
  - ⚡ start it now, pausing the last started download if all slots are busy (it resumes as soon as there is room)
  - ⏸ / ▶ pause and resume (resuming continues from the `.part` file instead of starting over)
  - 🔁 retry a failed download, from where it stopped
  - ✖ cancel it and delete its `.part` file
  - ✏️ rename it (send the new name as the next message)
  - 📁 choose its folder
  - ➖ / ➕ change how many downloads run at once (1 to 5)
- Each file is downloaded with several connections at once (`TELEGRAM_BOT_SEGMENTS`, 4 by default).
- Network errors and Telegram flood waits are retried automatically, continuing from where it stopped.
- The queue is saved in `data/queue.json`: after a restart, downloads resume from their `.part` files.
- Before starting a file it checks there is enough free disk space.
- `/settings`: change the download folder with a folder picker (within `TELEGRAM_BOT_BROWSE_ROOT`), how many downloads run at once and connections per file. Settings are kept in `data/settings.json`.
- The 📁 button of a download chooses the folder for that file only.
- When a file is complete, Jellyfin and Plex (if configured) are told about it, so it shows up at once instead of at the next library scan. `*_PATH_MAP` translates the bot's paths into the media server's.
- Commands: `/settings`, `/status` (show the downloads message again), `/space` (free disk space), `/history` (last downloads).

## Running the Bot

To start the bot, simply run the Python script with the appropriate arguments. The bot will listen for videos, photos and files and download them.

Don't forget to source your `.env` file

### Command Line Arguments

To get an up-to-date list of options run the script with the `-h` flag.

## Running on docker
On this server it's deployed through appd, as project `app-telegram-dl-bot`:
```
# Copy .env.sample to .env (next to compose.yaml) and fill it in, then
app check    # validate compose.yaml
app deploy   # build and (re)start
```
Elsewhere, `docker compose up -d --build` works with the same compose.yaml.
Limits: 1 CPU, 512 MB. `TELEGRAM_BOT_BROWSE_ROOT` must be /media/hd_media or inside it.
The Telegram session is kept in `./data`, so rebuilding the image doesn't log the bot out.

## Launch on boot

1. Copy the `telegram-dl-bot.service` file to `/etc/systemd/system`
2. Update the placeholders
   a. Replace /path/to/bot.py with the actual path to your script.
   b. Replace /path/to/ with the working directory where your script is located.
   c. Replace /path/to/.env with the full path of your .env file.
   d. Replace your_user with the Linux user that should run the script.
3. Reload systemd and enable the service

```bash
sudo systemctl daemon-reload
sudo systemctl enable telegram-dl-bot.service
sudo systemctl start telegram-dl-bot.service
```

## License
This project is licensed under the MIT License - see the LICENSE file for details.

## Tests

Offline tests with a fake Telegram client (no network, no account needed):

```bash
pip install -r requirements.txt
python3 tests/test_bot.py
```
