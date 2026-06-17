# auto-arxiv-daily-summary

Personalizable daily arXiv digest bot for Telegram.

The workflow uses a cheap-to-expensive funnel:

1. fetch recent arXiv RSS entries from configured categories;
2. prefilter by broad chemistry / molecular simulation / ML-for-atomistic-science keywords;
3. ask an LLM to score relevance, novelty, and actionability;
4. send top picks to Telegram;
5. support interactive Telegram buttons for 👍 / 👎 feedback and deeper paper summaries.

## Important: workflows are templates by default

This public repository is distributed as a template/example repo. It should not run anything automatically immediately after cloning or forking, because the workflow files live under `deploy/` as examples.

To activate GitHub Actions, copy one of the workflow templates into:

```text
.github/workflows/arxiv-daily.yml
```

Do not enable both deployment modes at the same time for the same Telegram bot token, or Telegram long polling will return `409 Conflict`.

## Deployment options

There are two supported deployment modes.

### Option A: GitHub-only deployment

This is the easiest option and is probably what most users should try first.

```text
GitHub Actions:
  scheduled daily digest push
  temporary Telegram listener renewed every few hours
```

Use this if you do not have a VPS/server and are okay with GitHub Actions keeping the listener alive in several-hour blocks.

Caveat: GitHub-hosted runners are not true always-on servers. A listener job can be killed by the job timeout, cancelled by a newer listener run, or briefly unavailable between renewals. It can also consume GitHub Actions minutes.

To enable GitHub-only mode:

```bash
mkdir -p .github/workflows
cp deploy/arxiv-daily-github-only.yml.example .github/workflows/arxiv-daily.yml
git add .github/workflows/arxiv-daily.yml
git commit -m "Enable GitHub-only arXiv workflow"
git push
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

Manual testing after enabling the workflow:

```text
Actions → arxiv-daily → Run workflow → mode: push
Actions → arxiv-daily → Run workflow → mode: listen
```

Only run one listener for a bot token. If the GitHub-only listener is active, do not also run `python -u arxiv_telegram.py listen` on a VPS/local machine.

### Option B: GitHub push + VPS listener

This is the more reliable option for always-on interactive buttons.

```text
GitHub Actions:
  scheduled daily digest push only
  python -u arxiv_telegram.py

VPS / always-on host:
  Telegram listener for buttons
  python -u arxiv_telegram.py listen
```

Use this if you have a VPS, cloud VM, local always-on machine, or HPC/dev node that can keep the Telegram listener running continuously.

To enable the GitHub push part:

```bash
mkdir -p .github/workflows
cp deploy/arxiv-daily-vps.yml.example .github/workflows/arxiv-daily.yml
git add .github/workflows/arxiv-daily.yml
git commit -m "Enable VPS-listener arXiv workflow"
git push
```

Then configure the same GitHub repository secrets:

```text
DEEPSEEK_API_KEY
TG_TOKEN
TG_CHAT_ID
ARXIV_PROFILE   # optional but recommended
```

The VPS/systemd service handles `↪ deeper`, 👍, and 👎. Do not also enable the GitHub-only listener template for the same bot.

## Repository files

```text
arxiv_daily.py       core fetch / prefilter / triage / summarize logic
arxiv_telegram.py    Telegram push mode and listener mode
requirements.txt     Python dependencies
.env.example         safe environment-variable template
deploy/              workflow and systemd deployment templates
```

Typical `deploy/` contents:

```text
deploy/arxiv-daily-github-only.yml.example       GitHub-only push + listener workflow
deploy/arxiv-daily-vps.yml.example               GitHub push-only workflow for VPS listener setup
deploy/arxiv-telegram-listener.service.example   systemd service template for the VPS listener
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

After copying one workflow template into `.github/workflows/arxiv-daily.yml`, add repository secrets under:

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

The workflow will not run until it exists under `.github/workflows/` and GitHub Actions is enabled for the repository.

## VPS listener setup

Use this section only for Option B.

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
- Keep GitHub Actions permissions minimal; the workflow templates use `contents: read`.
- Avoid `pull_request_target` unless you fully understand its security implications.
- Do not register an always-on VPS as a self-hosted runner for an untrusted public repository.
- If a real token was ever committed, rotate it before making the repository public.
