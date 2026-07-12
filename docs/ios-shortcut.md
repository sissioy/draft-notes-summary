# iOS Shortcut: Link Notes

Create a Shortcut named `Link Notes`.

## Share Sheet

Enable `Show in Share Sheet`.

Accepted input:

- URLs
- Text
- Images
- Safari web pages

If there is no input, stop the shortcut.

## Steps

1. Ask for menu with these items:
   - `补充`
   - `解释`
   - `总结`
2. Set `mode`:
   - `补充` -> `supplement`
   - `解释` -> `explain`
   - `总结` -> `summary`
3. Create `id`:
   - Format current date as `yyyyMMdd-HHmmss`
   - Combine as `LN-<date>`
4. Create folders:
   - `iCloud Drive/LinkNotes/pending`
   - `iCloud Drive/LinkNotes/assets/<id>`
5. Detect input:
   - URL or Safari page -> `source_type = url`, set `url`
   - Text -> `source_type = text`, set `text`
   - Image -> save files to `assets/<id>/`, set `source_type = image`
   - Text plus image -> `source_type = mixed`
6. Build JSON:

```json
{
  "id": "<id>",
  "created_at": "<ISO date>",
  "mode": "<mode>",
  "source_type": "<source_type>",
  "url": "<url>",
  "text": "<text>",
  "attachments": ["assets/<id>/image-1.jpg"],
  "status": "pending"
}
```

7. Save JSON to:

```text
iCloud Drive/LinkNotes/pending/<id>.json
```

## Optional Telegram Notification

Telegram is only a notification channel. If you want an enqueue notification from iOS, add a final `Get Contents of URL` step:

```text
https://api.telegram.org/bot<BOT_TOKEN>/sendMessage
```

Method: `POST`

Body: form fields:

```text
chat_id=<CHAT_ID>
text=Link Notes 已入队: <id>
disable_web_page_preview=true
```

Do not send the source content to Telegram unless you explicitly want that. Send only the task id.
