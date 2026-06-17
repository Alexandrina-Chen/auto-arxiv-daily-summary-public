# auto-arxiv-daily-summary

Personalizable daily arXiv digest bot for Telegram.

The workflow uses a cheap-to-expensive funnel:

1. fetch recent arXiv RSS entries from configured categories;
2. prefilter by broad chemistry / molecular simulation / ML-for-atomistic-science keywords;
3. ask an LLM to score relevance, novelty, and actionability;
4. send top picks to Telegram;
5. support interactive Telegram buttons for 👍 / 👎 feedback and deeper paper summaries.

## Deployment options

There are two supported deployment modes.

### Option A: GitHub-only deployment

This is the easiest option and is probably what most users should try first.

```text
GitHub Actions:
  scheduled daily push
  temporary Telegram listener renewed every few hours
```

Use this if you do not have a VPS/server and are okay with GitHub Actions keeping the listener alive in several-hour blocks.

Caveat: GitHub-hosted runners are not true always-on servers. A listener job can be killed by the job timeout, cancelled by a newer listener run, or briefly unavailable between renewals. It can also consume GitHub Actions minutes.

To use this mode, copy the template:

```bash
cp deploy/arxiv-daily-github-only.yml.example .github/workflows/arxiv-daily.yml
```

Then add repository secrets under:

```text
Settings → Secrets and variables → Actions → Repository secrets
```

Required:

```text
DEEPSEEK_API_KEY
TG_TOKEN
TG_CHAT_ID
```

Recommended:

```text
ARXIV_PROFILE
```

Manual testing:

```text
Actions → arxiv-daily → Run workflow → mode: push
Actions → arxiv-daily → Run workflow → mode: listen
```

Do not run another `listen` process elsewhere with the same Telegram bot token while the GitHub listener is active. Telegram long polling will return `409 Conflict` if two listeners call `getUpdates` at the same time.

### Option B: GitHub push + VPS listener

This is the more reliable option for always-on interactive buttons.

```text
GitHub Actions:
  scheduled daily push only
  python -u arxiv_telegram.py

VPS / always-on host:
  Telegram listener for buttons
  python -u arxiv_telegram.py listen
```

This repository's active `.github/workflows/arxiv-daily.yml` is configured for this mode by default: GitHub sends the daily digest, while a VPS/systemd service handles `↪ deeper`, 👍, and 👎.

Do not run more than one `listen` process for the same Telegram bot token.

## Repository files

```text
arxiv_daily.py       core fetch / prefilter / triage / summarize logic
arxiv_telegram.py    Telegram push mode and listener mode
requirements.txt     Python dependencies
.env.example         safe environment-variable template
.github/workflows/   scheduled GitHub Actions digest push
deploy/              systemd service and GitHub-only workflow templates
```

## Required environment variables

```env
DEEPSEEK_API_KEY=your_deepseek_api_key_here
TG_TOKEN=your_telegram_bot_token_here
TG_CHAT_ID=your_telegram_chat_id_here
```

Optional personalization:

```env
ARXIV_PROFILE="Your ranking and summarization preferences here."
```

For a public repository, keep the detailed profile in GitHub Secrets and in the VPS environment file, not hard-coded in source control.

## GitHub Actions setup

For the default VPS-listener setup, add these repository secrets under:

```text
Settings → Secrets and variables → Actions → Repository secrets
```

Required:

```text
DEEPSEEK_API_KEY
TG_TOKEN
TG_CHAT_ID
```

Recommended:

```text
ARXIV_PROFILE
```

The included active workflow runs the daily push on weekdays at 11:00 UTC and can also be run manually.

## VPS listener setup

Clone the repo on your VPS:

```bash
git clone https://github.com/<your-user>/auto-arxiv-daily-summary.git
cd auto-arxiv-daily-summary
python3 -m venv .venv
source .venv/bin/activate
pip install -U pip
pip install -r requirements.txt
```

Create the listener environment file:

```bash
sudo nano /etc/arxiv-telegram.env
sudo chmod 600 /etc/arxiv-telegram.env
```

Example contents:

```env
DEEPSEEK_API_KEY=your_deepseek_api_key_here
TG_TOKEN=your_telegram_bot_token_here
TG_CHAT_ID=your_telegram_chat_id_here
ARXIV_PROFILE="Your ranking and summarization preferences here."
```

Test manually:

```bash
python -u arxiv_telegram.py listen
```

Then install the systemd service. Adjust paths in `deploy/arxiv-telegram-listener.service.example` if your repo is not in `/root/auto-arxiv-daily-summary`:

```bash
sudo cp deploy/arxiv-telegram-listener.service.example /etc/systemd/system/arxiv-telegram-listener.service
sudo systemctl daemon-reload
sudo systemctl enable arxiv-telegram-listener
sudo systemctl start arxiv-telegram-listener
sudo systemctl status arxiv-telegram-listener
```

Useful logs:

```bash
journalctl -u arxiv-telegram-listener -f
```

After code updates:

```bash
git pull
sudo systemctl restart arxiv-telegram-listener
```

## Public-repo safety notes

- Do not commit `.env`, SQLite databases, logs, or API tokens.
- Keep GitHub Actions permissions minimal; the workflow uses `contents: read`.
- Avoid `pull_request_target` unless you fully understand its security implications.
- Do not register an always-on VPS as a self-hosted runner for an untrusted public repository.
- If a real token was ever committed, rotate it before making the repository public.
