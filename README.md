# Link Notes

Telegram collects text, images, files, and links on iOS, iPadOS, and macOS. A small VPS stores the queue in PostgreSQL. A Mac periodically pulls due batches and uses local Ollama models to extract, group, and write MWeb-ready Markdown bundles.

Model input is never sent to a cloud model. Telegram and the VPS still receive and store the original captures.

Original message bodies and attachment files are removed after 90 days. Task ids, source URLs, generated-note metadata, and failure records remain for traceability.

## Architecture

```text
Telegram -> VPS webhook -> PostgreSQL + file volume
                              |
                         due batch API
                              |
                    Mac worker + Playwright
                              |
        qwen2.5vl:7b -> qwen3 topic cards -> bge-m3 -> qwen3 notes
                              |
                    MWeb import ZIP -> VPS -> Telegram
```

The default schedule is Friday at 20:00 in `Asia/Shanghai`. `/frequency` switches between weekly and monthly processing. If the Mac is offline, its launchd job leases the batch the next time it runs.

## VPS deployment

Requirements:

- A Linux VPS with Docker Compose
- A domain pointing to the VPS
- A Telegram bot token from BotFather
- Your numeric Telegram chat id

Create the environment file and replace every placeholder:

```sh
cp .env.example .env
```

Generate separate random values for `POSTGRES_PASSWORD`, `TELEGRAM_WEBHOOK_SECRET`, `WORKER_TOKEN`, and `DOWNLOAD_SECRET`. Do not reuse the Telegram bot token for any of them.

Start the service:

```sh
docker compose up -d --build
docker compose logs -f app
```

Caddy obtains the HTTPS certificate. The app registers its Telegram webhook during startup. Verify the public health endpoint:

```sh
curl https://notes.example.com/healthz
curl https://notes.example.com/readyz
```

`healthz` checks the web process. `readyz` also checks PostgreSQL and the storage volume.

The PostgreSQL and file volumes are private Docker volumes. Back up both before upgrading:

```sh
docker compose exec -T postgres pg_dump -U link_notes link_notes > link-notes.sql
docker run --rm -v link-notes_link_notes_data:/data -v "$PWD":/backup alpine tar czf /backup/link-notes-data.tgz -C /data .
```

## Mac worker

Install the Python app, Playwright, and Ollama:

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -e .
python -m playwright install chromium
cp config.example.toml config.toml
```

Set `[remote].base_url` and `[remote].worker_token` in `config.toml` to the VPS values. Then install the local models:

```sh
ollama pull qwen3:14b
ollama pull qwen2.5vl:7b
ollama pull bge-m3
```

Run one poll manually:

```sh
link-notes worker --once
```

Install the launchd template after checking its absolute paths:

```sh
cp launchd/com.linknotes.remote-worker.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.linknotes.remote-worker.plist
```

The worker polls every 15 minutes, opens links with a persistent Chromium profile, processes images locally, and uploads only the generated ZIP and manifest to the VPS. A background heartbeat protects long browser and model operations. Each lease has a unique id, so an expired worker cannot complete or fail a newer attempt.

For a site that requires login, temporarily set `browser.headless = false`, run a manual `/run_now` batch, log in to the opened browser, then restore `headless = true`. The persistent profile is reused by later launchd runs.

## Telegram usage

Send a text, image, file, URL, or image album to the bot. Choose one mode from the inline buttons:

- `知识补充`
- `解释概念`
- `总结`

Commands:

```text
/status
/frequency
/frequency weekly
/frequency monthly
/run_now
```

Only `TELEGRAM_CHAT_ID` can enqueue data or operate the bot.

## Extraction and grouping

Known domains use installed extractors first. Xiaohongshu uses the existing dedicated extractor. Other links use a rendered Playwright page and Trafilatura article extraction. Login walls, captchas, and empty pages are listed in `manual/待人工处理链接.md` instead of being invented by the model.

Supported attachments are common images, text files, and PDFs. HEIC and GIF inputs are normalized before vision processing. Text PDFs are extracted directly; scanned PDFs use local vision for the first ten pages. DOCX, XLSX, PPTX, and unknown formats are preserved in the bundle and listed for manual handling.

The worker unloads the vision, embedding, and text models between processing stages so sequential execution does not leave all three models resident at once.

Each capture becomes one to three topic cards. BGE-M3 finds similar topics only within the same processing mode, and Qwen3 confirms each merge. Related messages can therefore become one note while a genuinely multi-topic source can become multiple notes.

The MWeb category allowlist is configured in `[remote].categories`. Administrative categories are not included.

## MWeb import

Completed batches arrive in Telegram as a ZIP or a 24-hour download link:

```text
2026-W29/
  IMPORT.md
  manifest.json
  notes/
  digest/
  manual/
```

Follow `IMPORT.md` and import each folder into its named MWeb Library category. Import the digest into `每周五总结/<year>`. Then click `已导入 MWeb` in Telegram. The VPS archives the batch and deletes its ZIP after 30 days.

The application never writes MWeb's `mainlib.db`.

## Legacy local queue

The original iCloud queue commands remain available for migration and testing:

```sh
link-notes init-dirs
link-notes process --once
```

The Telegram and VPS workflow uses `link-notes worker` instead.

## Tests

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
PYTHONPATH=src python3 -m link_notes.cli --help
```

PostgreSQL integration tests run automatically in GitHub Actions. To run them against a local test database, set `TEST_DATABASE_URL` before the unittest command.
