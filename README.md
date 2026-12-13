# scum-chat-relay

Scheduled GitHub Action (every 5 min) that reads new lines from a SCUM server's chat log over SFTP (read-only) and posts them to a private Discord channel via webhook.

- `relay_once.py`: one-shot relay. Logs only counts (the Actions log is public).
- State: tiny `state.json` ({file, offset}) on the `state` branch, committed only when it changes. No chat content is stored.
- Secrets (Settings > Secrets and variables > Actions): `SFTP_HOST`, `SFTP_PORT`, `SFTP_USER`, `SFTP_PATH`, `SFTP_PASSWORD`, `DISCORD_WEBHOOK_URL`.
- First run with no state seeds at the end of the newest log (no backlog).
