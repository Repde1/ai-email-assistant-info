# AI Email Assistant

A self-hosted inbox dashboard for Linux. Read short summaries, review what needs a reply, and track upcoming deadlines. The assistant requests **read-only Gmail access** and runs its language model locally through Ollama. Snoozing a reminder, changing a priority or completing a task changes the local cache only.

[Download the source ZIP](https://github.com/Repde1/ai-email-assistant-info/archive/refs/heads/source.zip) · [Gmail API setup](https://developers.google.com/workspace/gmail/api/quickstart/python) · [Ollama](https://ollama.com/download/linux)

## Try it before connecting Gmail

Use a Linux desktop with Python 3.11 or newer. Keep this project in a private, writable folder. Download the ZIP above and open a terminal in the extracted folder, or clone the **source** branch.

```sh
git clone --single-branch --branch source https://github.com/Repde1/ai-email-assistant-info.git ai-email-assistant
cd ai-email-assistant
```

Create an environment and run the offline tests. The fixtures use synthetic messages and temporary databases. These tests do not need a Google account or an AI model.

```sh
umask 077
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest test_public
```

Install and start Ollama on the same computer. If it is already running, pull the default model and test it with a synthetic newsletter.

```sh
ollama pull llama3.2:3b
.venv/bin/python check_mail_v3.py --self-test --full-ai
```

## Connect your own Gmail account

1. Create a [Google OAuth client for personal use](https://console.cloud.google.com/auth/overview/personal). Choose **Desktop app**. Use the same Google account that will read the mailbox.
2. Enable the [Gmail API](https://console.cloud.google.com/apis/library/gmail.googleapis.com) in that project. Download your OAuth client JSON and save it as `credentials.json` beside `gmail_client.py`.
3. Run the commands below. Approve access in Google's browser window on the same computer. The assistant verifies the mailbox and tests automatic token renewal before saving the login.

```sh
chmod 600 credentials.json
.venv/bin/python gmail_client.py
```

Use one project folder per mailbox. To renew expired access, run the same sign-in command again. External Google OAuth clients in Testing mode can require fresh consent after seven days. See [Google’s audience settings](https://support.google.com/cloud/answer/15549945).

## Start the assistant

For an initial inbox scan, use the following command. The default lookback is one day. The limit controls how many pending messages the main classifier processes in a scan. Discovery can queue more messages.

```sh
.venv/bin/python mail_monitor_v3_5.py --once --limit 5 --no-notify
```

Run the monitor in one terminal and the dashboard in another, both from the project directory.

```sh
.venv/bin/python mail_monitor_v3_5.py --no-notify
```

```sh
.venv/bin/python mail_dashboard_v5.py
```

Open [the local dashboard](http://127.0.0.1:8765/). The monitor scans about every five minutes. The dashboard reads saved results. Press Ctrl+C in each terminal to stop.

| Goal | Where to look |
| --- | --- |
| Find mail | Search a sender, subject or summary. Switch from the last day to a longer period when needed. |
| Review a decision | Open a message, check the original in Gmail and adjust its local priority. |
| Plan the day | Review tasks, bills, reminders and the daily briefing. Confirm dates and amounts against the original. |
| Check a connection | Open System to see scan status and errors. Run the sign-in command again if Google access expired. |
| Limit mailbox processing | Add `--no-thread-sync --no-reply-sync` to skip related conversations and sent-message metadata sampling. |
| Enable desktop alerts | Remove `--no-notify` and install `notify-send`. Notifications can be visible on a locked screen. |

For optional Linux user services, stop both manual processes first and review `install_mail_services.py`. Running `.venv/bin/python install_mail_services.py install` enables the monitor, dashboard and watchdog at login with default notification settings. Use the same script with `status`, `stop`, `disable` or `uninstall` to manage them.

## Privacy and limits

- The Google client file and saved refresh token are private. Nobody needs to send them to the project maintainer. Enter your Google password only on Google’s sign-in page.
- Gmail supplies message headers and content. Selected text goes to the local Ollama service. The model may miss an obligation, misclassify a message or give an inaccurate summary. Check the original before acting.
- The app writes personal data to this directory, including a SQLite database, digests, settings and automatic backups. Terminal output and system logs may contain mail details. Optional mobile delivery uses separate user state. Keep the directory and logs private.
- The dashboard listens on loopback. You can set a local password with `.venv/bin/python mail_dashboard_v5.py --set-password` before starting the dashboard. The dashboard username is `mail`. Avoid exposing the dashboard or Ollama directly to the internet.
- The Git ignore list allows only the published source paths. Never force-add private files or upload a ZIP of a working installation. Use a clean Git archive when sharing a copy. Remove real senders, subjects, links and account details from bug reports.
- To disconnect, stop the monitor and revoke the app in [Google Account connections](https://myaccount.google.com/connections). Revocation does not erase data already saved on your computer.
