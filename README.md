# cf-email

Give your Hermes Agent an email address on your own Cloudflare domain. cf-email is a Cloudflare Worker plus a Hermes Agent platform plugin. Mail arrives through Cloudflare Email Routing, waits in a D1 queue, and the plugin picks it up with outbound HTTPS polling. There is no IMAP, no open port on your machine, and no third-party mail host. One email in, one reply out.

## How it works

```
 Email sender
      |
      v
 Cloudflare Email Routing
      |
      v
 Cloudflare Worker  (email() handler)
   - DMARC check
   - sender allowlist
   - store in D1 queue
      ^
      |  HTTPS, outbound only (GET /v1/emails, POST /v1/ack)
      |
 Hermes plugin (polls every 15s)
      |
      v
 Agent turn
      |
      v
 Hermes plugin  --- POST /v1/send --->  Worker
                                          |
                                          v
                                   send_email binding
                                   (Cloudflare Email Service)
                                          |
                                          v
                              Sender's inbox: one threaded reply
```

## Features

| Transport and storage | Behavior |
| --- | --- |
| Outbound-only polling, works behind NAT | Threaded replies (In-Reply-To / References) |
| D1 queue + R2 attachments, auto-purged (3 days after pickup, 30 if never picked up) | Attachments both ways: inbound staged as files, outbound sent as email attachments |
| DMARC and sender allowlist enforced at the Worker | `display_tier=minimal`: no progress or interim emails |
| Stdlib-only Python plugin | Catalog-ready (`hermes plugins validate` is clean) |
| MIT licensed | Per-sender profile routing via Hermes config |

## Repository layout

| Path | Contents |
| --- | --- |
| `worker/` | Cloudflare Worker (TypeScript, `postal-mime`, D1) |
| `plugin/` | Hermes platform plugin (Python, stdlib only) |

## Quickstart

You need a Cloudflare account with Email Service enabled, a domain on Cloudflare, and a working Hermes Agent install.

### Part 1: Deploy the Worker

Details are in [worker/README.md](worker/README.md).

1. Install dependencies in `worker/` and copy the example `wrangler.jsonc`.
2. Create the D1 database and put its id in `wrangler.jsonc`.
3. Set `ALLOWED_SENDERS`, `ALLOWED_RECIPIENTS`, `EMAIL_FROM_NAME` and `EMAIL_FROM_ADDRESS` as plain vars.
4. Generate a long random token and store it: `wrangler secret put HERMES_BRIDGE_TOKEN`.
5. Deploy with `wrangler deploy`.
6. In Cloudflare Email Routing, add a rule that sends your address to the Worker.
7. Check `https://<worker-host>/healthz` returns `{"ok": true}`.

### Part 2: Install the plugin

Details are in [plugin/README.md](plugin/README.md).

1. Copy or install the `plugin/` directory as the `cf-email` plugin in your Hermes plugins directory.
2. Run `hermes plugins validate` on it, enable it with `hermes plugins enable cf-email`, and give it the Worker URL and the same `HERMES_BRIDGE_TOKEN`.
3. Optionally route senders to profiles in `config.yaml`:

   ```yaml
   gateway:
     multiplex_profiles: true
     profile_routes:
       - name: work-email
         platform: cf-email
         chat_id: "you@company.com"
         profile: work
   ```

   For this platform `chat_id` is the sender's address, so each route sends one sender to one Hermes profile.
4. Restart the gateway, then send an email to your address. You should get one threaded reply.

## Security model

- Every Worker endpoint except `/healthz` requires `Authorization: Bearer <HERMES_BRIDGE_TOKEN>`. Anything else gets 401.
- DMARC is required. A message without `dmarc=pass` in the top-level `Authentication-Results` header is rejected.
- The sender allowlist (`ALLOWED_SENDERS`) is enforced in the Worker before anything is stored. Rejected mail is never written to D1. This is fail-closed.
- Outbound replies are restricted to `ALLOWED_RECIPIENTS`.
- Retention: delivered mail is deleted 3 days after arrival, undelivered mail after 30 days, on a daily schedule.
- Message bodies and attachments live only in your D1 database, and on the Hermes host once the plugin stages them for a session. Nothing is sent to any third-party service other than Cloudflare.

## Why not IMAP

IMAP needs a mailbox on a third-party host, stored credentials, and a long-lived connection or frequent logins. Cloudflare Email Routing delivers mail straight to a Worker, so there is no mailbox to poll and no mail password to keep.

## Why not the Gmail connector

A Gmail connector ties the agent to one Google account and its OAuth scopes, and the agent reads a mailbox that also holds your personal mail. cf-email gives the agent its own address on your domain, with an explicit sender allowlist.

## Plans and limits

Workers Free can use Email Sending to verified destination addresses only. Workers Paid adds arbitrary recipients. The Worker's `ALLOWED_RECIPIENTS` list still applies on either plan, and Cloudflare Email Service assigns the outbound `Message-ID` itself.

## Disclosure

All inbound and outbound mail passes through your own Cloudflare Worker and Cloudflare Email Service. The plugin talks to the Worker over HTTPS with a Bearer token (`HERMES_BRIDGE_TOKEN`). No third-party servers are involved.

## Roadmap

- Push mode via a `cloudflared` tunnel (optional, polling stays the default).
- Catalog submission PR to NousResearch/hermes-agent (`plugin-catalog/<name>.yaml`).
- Tested on: built and tested against Hermes Agent on macOS 27 (Mac Studio) with Cloudflare Email Service.

## License

MIT. See [LICENSE](LICENSE).

## Related

- Hermes Agent docs: https://hermes-agent.nousresearch.com/docs
- Cloudflare Email Service docs: https://developers.cloudflare.com/email-service
- Cloudflare Email agent example this project was inspired by: https://developers.cloudflare.com/agents/examples/email-agent
