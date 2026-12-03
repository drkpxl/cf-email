# cf-email — Hermes platform plugin

Gives your Hermes agent an email address backed by a Cloudflare Worker (Cloudflare Email Service).
- Outbound-only: the plugin polls the Worker over HTTPS every 15s. No IMAP, no open ports, no tunnel.
- Each inbound email becomes one agent conversation turn (chat/user = sender address); attachments are staged as real files.
- The agent's final answer goes out as one threaded reply (`In-Reply-To` / `References` set). Files the agent sends (`send_document`, `send_image_file`) go out as base64 attachments on that reply.
- `send()` awaits the Worker's `POST /v1/send` (3 attempts, 2s backoff on network/5xx errors) and returns the `messageId` Cloudflare assigns. The plugin never sets its own `Message-ID`; Cloudflare Email Service rejects custom ones.
- Nothing else is ever sent: `display_tier: minimal` plus a hard drop of `_interim_send` messages means no progress or heartbeat emails.
- Cron delivery works without a running gateway: the plugin registers a `standalone_sender_fn` that posts to the Worker, targeting `CF_EMAIL_HOME_ADDRESS`.
- Stdlib only; secrets are read via Hermes's scoped-secret API.

## Files

| File | Purpose |
| --- | --- |
| `plugin.yaml` | Manifest: `name: cf-email`, `kind: platform`, env vars |
| `__init__.py` | Exports `register` from `adapter.py` |
| `adapter.py` | `CfEmailAdapter`, `register(ctx)`, standalone cron sender |

## Install / setup
1. Deploy the Worker half first (`../worker`) and note its URL and `HERMES_BRIDGE_TOKEN`. Address routing and allowlisting happen there (`ALLOWED_SENDERS`, `ALLOWED_RECIPIENTS`).
2. Copy this directory to `~/.hermes/plugins/cf-email/` (it needs `plugin.yaml`, `__init__.py` and `adapter.py`), then run `hermes plugins validate ~/.hermes/plugins/cf-email` and `hermes plugins enable cf-email`.
3. Set in `~/.hermes/.env`:
   - `CF_EMAIL_WORKER_URL=https://<your-worker>.workers.dev`
   - `CF_EMAIL_BRIDGE_TOKEN=<same token as the Worker>`
   - `CF_EMAIL_ALLOWED_USERS=you@example.com,other@example.com` (exact match)
   - `CF_EMAIL_ALLOW_ALL_USERS=true` lets every sender the Worker accepted reach the agent. Intended for a Worker whose `ALLOWED_SENDERS` you keep strict; setting it with a loose Worker allowlist opens the agent to any sender that passes DMARC. Prefer the explicit list.
   - optional: `CF_EMAIL_POLL_INTERVAL=15`, `CF_EMAIL_HOME_ADDRESS=you@example.com`
4. Restart the Hermes gateway. Route senders to profiles with `gateway.profile_routes` if desired (see the top-level README).
