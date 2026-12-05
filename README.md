# Telegram Channel Relay — Desktop App

A Windows desktop utility that reads a Telegram channel using the user's own Telegram account and relays every new, accessible post to a Telegram group using a bot. The destination can be a normal group or a forum group topic.

## What it does

- Desktop interface: no command-line use for normal operation.
- Saves the Telegram authorization session on this Windows computer, so normal restarts do not require another login code.
- Can reconnect and resume the relay automatically when the app opens.
- Can launch when you sign in to Windows.
- Closing the window hides the app in the Windows system tray; the relay keeps running until you choose Exit from the tray menu.
- Reads a private source channel that your Telegram account can already access.
- Sends new posts through your bot into a selected group.
- Sends to a specific forum topic using Telegram's `message_thread_id`.
- Includes a **Detect topic from Telegram** button. Click it, open the desired topic in the destination group, and send `/settopic`. The app detects the topic ID and fills it in automatically.
- Relays text and common media types (photos, video, audio, voice, documents, stickers, GIFs and video notes).
- Stores a local checkpoint so it resumes after a restart without normally re-sending previously processed posts.
- No filters are applied. It relays all new, accessible source posts. Service/empty messages are ignored and content protected by Telegram from forwarding/saving is skipped.

Albums are currently sent as separate messages. Message formatting is not guaranteed to be pixel-identical. Source edits/deletions are not synchronized.

## Run the standalone Windows program (no Python installation needed)

The project includes a Windows GitHub Actions build workflow that creates `TelegramChannelRelay.exe` with Python, Telethon, and all runtime dependencies bundled inside.

1. Put this project in a private GitHub repository. Do not publish your Telegram session or credentials.
2. Open the repository's **Actions** tab.
3. Select **Build standalone Windows app** and click **Run workflow**.
4. When the workflow finishes, open the run and download the `TelegramChannelRelay-Windows` artifact.
5. Extract it and run `TelegramChannelRelay.exe` on Windows. Python and separate library installation are not required to run the finished app.

The GitHub workflow builds on a Windows runner. This source package itself does not contain a precompiled Windows executable; the current development environment is Linux and cannot produce a native Windows EXE directly.

### Build locally instead

On a Windows build machine with Python 3.12, double-click `build_windows.bat`. It creates `dist\TelegramChannelRelay.exe`. Python is needed on the build machine only; not on the computer that runs the resulting EXE.

## First-time setup inside the app

### 1. Telegram API credentials

- Visit <https://my.telegram.org> and create an application.
- Enter the API ID and API Hash in the app.
- Enter the phone number for the Telegram account that can view the source channel.
- Click **Connect Telegram account**. Enter the login code Telegram sends, then click **Verify code**. If prompted, enter your Telegram 2-step verification password and click **Verify 2FA**.

The app creates a persistent local Telegram session file. It is reused on later launches, so you normally authenticate only once on this computer. Anyone who obtains this session file may be able to access your Telegram account. Keep the app-data folder private. Do not delete `%APPDATA%\TelegramChannelRelay` or move the session file if you want to retain the login.

### 2. Bot

- Create a bot using <https://t.me/BotFather>.
- Add the bot to the destination group and ensure it has permission to send messages and media.
- Enter the bot token in the app.
- The bot does not need access to the source channel when the user-session reader is used.

### 3. Choose chats

- Click **Load / refresh chat list**.
- Select the private channel in **Source private channel**.
- Select the destination group in **Destination group**.
- The Telegram account used for reading should also be a member of the destination group so it appears in the account's dialogs.

### 4. Choose a topic

For a forum group with Topics enabled:

1. Click **Detect topic from Telegram**.
2. In Telegram, open the exact topic that should receive the relayed posts.
3. Send `/settopic@YourBotUsername` in that topic, replacing `YourBotUsername` with the username shown in the app's activity log. The explicit bot mention is important because Telegram's default privacy mode only delivers explicitly addressed commands to a bot in a group.
4. The app detects the thread ID, saves it, and posts a small confirmation message in that topic.

You can also type a topic ID manually. Leave the field blank to send to the General topic (or to a normal group).

The bot must be able to receive commands in the destination group for topic detection. Telegram's default group privacy mode delivers commands explicitly addressed to the bot (for example `/command@this_bot`). If you have configured a webhook or another long-polling process for this bot, detection may fail. Use a dedicated bot for this app.

## Background operation and automatic startup

After the first successful login and relay setup, enable these options in **Background operation**:

- **Reconnect and start relay automatically when this app opens**: reconnects using the saved Telegram session and resumes the configured source-to-topic relay.
- **Launch automatically when I sign in to Windows**: adds this app to the current Windows user startup registry key. It starts hidden in the system tray.

Closing the window hides it in the system tray; it does not stop the relay. Use the tray icon menu to open the app, start/stop the relay, or Exit. Exiting fully stops the app. The computer must remain powered on, awake, and connected to the internet.

## Start and stop

- Click **Start relay**.
- On the very first start for a source channel, the app sets its starting point to the latest post and waits for new posts. It does not import the old history.
- Click **Stop relay** to pause it.
- The app may be hidden in the system tray, but it must remain running and the computer must remain online and awake for automatic relaying to continue.

## Local data and security

The app stores its configuration, Telegram login session, activity state, and local logs under:

`%APPDATA%\TelegramChannelRelay`

The configuration file contains the API Hash and bot token in local readable form. The Telegram session file is sensitive too. Do not share the folder, upload it to GitHub, or send it to anyone. Use a private repository for the project, and never paste tokens or login codes into support chats.

## Limitations

- Requires your Telegram account to remain a member of the private source channel.
- The bot must remain in the destination group and retain permission to post.
- No filters currently: all new available source posts are relayed.
- The relay does not circumvent Telegram protected-content / no-forward settings. Content that is marked protected is skipped.
- Source albums are sent as separate posts rather than one grouped album.
- Very large media may exceed Telegram Bot API upload limits and will be reported in the activity log.
- Edits and deletions after the original post are not synchronized.
- Telegram may rate-limit bulk posting; the app deliberately spaces outgoing messages.
