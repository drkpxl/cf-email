import PostalMime from "postal-mime";
import type { Email as ParsedEmail } from "postal-mime";

/** Runtime config. Vars come from wrangler.jsonc, the token is a Wrangler secret. */
interface Env {
  DB: D1Database;
  EMAIL: SendEmail;
  /** Attachment bytes live here; D1 caps any value at 2,000,000 bytes. */
  ATTACHMENTS: R2Bucket;
  HERMES_BRIDGE_TOKEN: string;
  ALLOWED_SENDERS: string;
  ALLOWED_RECIPIENTS: string;
  EMAIL_DOMAIN: string;
  EMAIL_FROM_NAME: string;
  EMAIL_FROM_ADDRESS?: string;
}

// Email Service and Email Routing both cap a message at 25 MiB including attachments,
// so no single attachment can exceed it. Bytes go to R2, not D1 (2,000,000-byte values).
const MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024;
const DAY_MS = 24 * 60 * 60 * 1000;
/** Picked up (acked) mail: Hermes already holds a copy, keep it briefly for debugging. */
const ACKED_RETENTION_MS = 3 * DAY_MS;
/** Never picked up: the plugin was down or misconfigured; give it a month, then drop it. */
const UNACKED_RETENTION_MS = 30 * DAY_MS;
const DEFAULT_LIMIT = 10;
const MAX_LIMIT = 50;

// ---------- helpers ----------

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function err(status: number, error: string, detail?: string): Response {
  return json(detail === undefined ? { error } : { error, detail }, status);
}

function csv(value: string | undefined): string[] {
  return (value ?? "")
    .split(",")
    .map((s) => s.trim().toLowerCase())
    .filter(Boolean);
}

function randomHex(bytes: number): string {
  const buf = crypto.getRandomValues(new Uint8Array(bytes));
  return Array.from(buf, (b) => b.toString(16).padStart(2, "0")).join("");
}

function newId(prefix: "msg" | "att"): string {
  return `${prefix}_${Math.floor(Date.now() / 1000)}_${randomHex(4)}`;
}

/** Constant-time-ish string compare (hash both sides so length doesn't leak). */
async function safeEqual(a: string, b: string): Promise<boolean> {
  const enc = new TextEncoder();
  const [ha, hb] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(a)),
    crypto.subtle.digest("SHA-256", enc.encode(b)),
  ]);
  const va = new Uint8Array(ha);
  const vb = new Uint8Array(hb);
  let diff = 0;
  for (let i = 0; i < va.length; i++) diff |= (va[i] ?? 0) ^ (vb[i] ?? 0);
  return diff === 0;
}

async function authorized(request: Request, env: Env): Promise<boolean> {
  if (!env.HERMES_BRIDGE_TOKEN) return false; // fail closed if secret missing
  const header = request.headers.get("Authorization") ?? "";
  const m = /^Bearer\s+(.+)$/i.exec(header);
  if (!m || !m[1]) return false;
  return safeEqual(m[1].trim(), env.HERMES_BRIDGE_TOKEN);
}

function normalizeNewlines(s: string): string {
  return s.replace(/\r\n?/g, "\n");
}

function base64ToBytes(b64: string): Uint8Array {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

// ---------- inbound email ----------

/**
 * Returns the Authentication-Results header added by Cloudflare (authserv-id
 * mx.cloudflare.net). Headers in parsed.headers are in message order, so the
 * topmost match is the one Cloudflare prepended; ones a sender smuggled in
 * further down are ignored. Falls back to the raw message headers.
 */
function cloudflareAuthResults(parsed: ParsedEmail, message: ForwardableEmailMessage): string {
  for (const h of parsed.headers) {
    if (h.key.toLowerCase() === "authentication-results" && h.value.trim().toLowerCase().startsWith("mx.cloudflare.net")) {
      return h.value;
    }
  }
  const fallback = message.headers.get("authentication-results") ?? "";
  return fallback.trim().toLowerCase().startsWith("mx.cloudflare.net") ? fallback : "";
}

function fromAddressOf(env: Env): string {
  return (env.EMAIL_FROM_ADDRESS || `agent@${env.EMAIL_DOMAIN}`).trim().toLowerCase();
}

async function handleEmail(message: ForwardableEmailMessage, env: Env): Promise<void> {
  const envelopeFrom = message.from.trim().toLowerCase();
  try {
    const raw = await new Response(message.raw).arrayBuffer();
    const parsed = await PostalMime.parse(raw);

    const auth = cloudflareAuthResults(parsed, message);
    if (!/\bdmarc=pass\b/i.test(auth)) {
      console.warn(`reject: dmarc not pass from=${envelopeFrom} auth=${JSON.stringify(auth)}`);
      message.setReject("Rejected: DMARC did not pass");
      return;
    }

    // DMARC vouches only for the From: header domain, so the allowlist gate is the
    // DMARC-aligned header From alone; a matching envelope sender proves nothing
    // (the envelope MAIL FROM of a forged message is trivially set). Per the docs,
    // the FIRST authentication-results header is Cloudflare's own (the Worker is
    // invoked directly; sender-supplied ones below are not trusted).
    const headerFrom = parsed.from?.address?.trim().toLowerCase() ?? "";
    if (!headerFrom) {
      console.warn(`reject: missing From header from=${envelopeFrom}`);
      message.setReject("Rejected: missing From address");
      return;
    }
    const allowed = csv(env.ALLOWED_SENDERS);
    if (!allowed.includes(headerFrom)) {
      console.warn(`reject: sender not allowed header=${headerFrom} envelope=${envelopeFrom}`);
      message.setReject("Rejected: sender not allowed");
      return;
    }

    // Loop guards: drop auto-replies and anything sent by the agent itself.
    const autoSubmitted = (message.headers.get("auto-submitted") ?? "").trim().toLowerCase();
    if (autoSubmitted && autoSubmitted !== "no") {
      console.warn(`reject: auto-submitted=${autoSubmitted} from=${headerFrom || envelopeFrom}`);
      message.setReject("Rejected: auto-generated mail");
      return;
    }
    const self = fromAddressOf(env);
    if (headerFrom === self || envelopeFrom === self) {
      console.warn(`reject: self-loop from=${headerFrom || envelopeFrom}`);
      message.setReject("Rejected: self-sent mail");
      return;
    }

    const id = newId("msg");
    const receivedAt = new Date().toISOString();
    const stmts: D1PreparedStatement[] = [
      env.DB.prepare(
        `INSERT INTO messages
           (id, from_addr, from_name, to_addr, subject, text_body, html_body,
            message_id, in_reply_to, refs, received_at, acked)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)`,
      ).bind(
        id,
        headerFrom,
        parsed.from?.name ?? "",
        message.to.trim().toLowerCase(),
        parsed.subject ?? "",
        normalizeNewlines(parsed.text ?? ""),
        parsed.html ?? "",
        parsed.messageId ?? "",
        parsed.inReplyTo ?? "",
        parsed.references ?? "",
        receivedAt,
      ),
    ];

    const stored: string[] = [];
    for (const att of parsed.attachments) {
      let data: Uint8Array;
      if (typeof att.content === "string") data = new TextEncoder().encode(att.content);
      else data = new Uint8Array(att.content);
      let truncated = 0;
      if (data.byteLength > MAX_ATTACHMENT_BYTES) {
        console.warn(
          `attachment truncated msg=${id} file=${att.filename ?? "(unnamed)"} ` +
            `original=${data.byteLength} stored=${MAX_ATTACHMENT_BYTES}`,
        );
        data = data.slice(0, MAX_ATTACHMENT_BYTES);
        truncated = 1;
      }
      const attId = newId("att");
      const mime = att.mimeType || "application/octet-stream";
      await env.ATTACHMENTS.put(attId, data, { httpMetadata: { contentType: mime } });
      stored.push(attId);
      stmts.push(
        env.DB.prepare(
          `INSERT INTO attachments
             (id, message_id, filename, mime_type, size, truncated, data, received_at, acked)
           VALUES (?, ?, ?, ?, ?, ?, NULL, ?, 0)`,
        ).bind(attId, id, att.filename ?? "attachment", mime, data.byteLength, truncated, receivedAt),
      );
    }

    try {
      await env.DB.batch(stmts);
    } catch (e) {
      // Do not leave orphaned blobs behind if the rows never landed.
      if (stored.length) await env.ATTACHMENTS.delete(stored).catch(() => undefined);
      throw e;
    }
    console.log(`stored ${id} from=${headerFrom || envelopeFrom} attachments=${parsed.attachments.length}`);
  } catch (e) {
    // Never crash the email handler; a temporary failure lets the sender retry.
    console.error("email handler failed", e instanceof Error ? e.message : String(e));
    message.setReject("Temporary processing error");
  }
}

// ---------- HTTP endpoints ----------

interface MessageRow {
  id: string;
  from_addr: string;
  from_name: string;
  to_addr: string;
  subject: string;
  text_body: string;
  html_body: string;
  message_id: string;
  in_reply_to: string;
  refs: string;
  received_at: string;
}
interface AttRow {
  id: string;
  message_id: string;
  filename: string;
  mime_type: string;
  size: number;
}

async function listEmails(url: URL, env: Env): Promise<Response> {
  const raw = Number.parseInt(url.searchParams.get("limit") ?? "", 10);
  const limit = Number.isFinite(raw) ? Math.min(Math.max(raw, 1), MAX_LIMIT) : DEFAULT_LIMIT;


  const msgs = await env.DB.prepare(
    "SELECT id, from_addr, from_name, to_addr, subject, text_body, html_body, message_id, in_reply_to, refs, received_at " +
      "FROM messages WHERE acked = 0 ORDER BY received_at ASC, rowid ASC LIMIT ?",
  )
    .bind(limit)
    .all<MessageRow>();

  const rows = msgs.results;
  const byMsg = new Map<string, { id: string; filename: string; mimeType: string; size: number }[]>();
  if (rows.length > 0) {
    const placeholders = rows.map(() => "?").join(",");
    const atts = await env.DB.prepare(
      `SELECT id, message_id, filename, mime_type, size FROM attachments
       WHERE message_id IN (${placeholders}) ORDER BY rowid ASC`,
    )
      .bind(...rows.map((r) => r.id))
      .all<AttRow>();
    for (const a of atts.results) {
      const list = byMsg.get(a.message_id) ?? [];
      list.push({ id: a.id, filename: a.filename, mimeType: a.mime_type, size: a.size });
      byMsg.set(a.message_id, list);
    }
  }

  return json({
    messages: rows.map((r) => ({
      id: r.id,
      from: r.from_addr,
      fromName: r.from_name,
      to: r.to_addr,
      subject: r.subject,
      text: r.text_body,
      html: r.html_body,
      messageId: r.message_id,
      inReplyTo: r.in_reply_to,
      references: r.refs,
      receivedAt: r.received_at,
      attachments: byMsg.get(r.id) ?? [],
    })),
  });
}

async function getAttachment(id: string, env: Env): Promise<Response> {
  const meta = await env.DB.prepare("SELECT mime_type FROM attachments WHERE id = ? AND acked = 0")
    .bind(id)
    .first<{ mime_type: string }>();
  if (meta) {
    const obj = await env.ATTACHMENTS.get(id);
    if (obj) {
      return new Response(obj.body, {
        status: 200,
        headers: { "Content-Type": meta.mime_type, "Content-Length": String(obj.size) },
      });
    }
  }
  // Rows written before attachments moved to R2 kept their bytes in D1.
  const row = await env.DB.prepare(
    "SELECT filename, mime_type, data FROM attachments WHERE id = ? AND data IS NOT NULL",
  )
    .bind(id)
    .first<{ filename: string; mime_type: string; data: ArrayBuffer | number[] }>();
  if (!row) return err(404, "not_found");
  // D1 may return blobs as number[] depending on runtime; normalise.
  const bytes = Array.isArray(row.data) ? new Uint8Array(row.data) : new Uint8Array(row.data);
  return new Response(bytes, {
    status: 200,
    headers: {
      "Content-Type": row.mime_type,
      "Content-Length": String(bytes.byteLength),
    },
  });
}

async function ack(request: Request, env: Env): Promise<Response> {
  let body: unknown;
  try {
    body = await request.json();
  } catch {
    return err(400, "validation", "body must be JSON");
  }
  const ids = (body as { ids?: unknown } | null)?.ids;
  if (!Array.isArray(ids) || !ids.every((i) => typeof i === "string")) {
    return err(400, "validation", "ids must be an array of strings");
  }
  const unique = [...new Set(ids as string[])];
  const stmts: D1PreparedStatement[] = [];
  for (const id of unique) {
    if (id.startsWith("msg_")) {
      stmts.push(env.DB.prepare("UPDATE messages SET acked = 1 WHERE id = ? AND acked = 0").bind(id));
    } else if (id.startsWith("att_")) {
      // Consumed attachments free their bytes; the metadata row stays until retention.
      stmts.push(
        env.DB.prepare("UPDATE attachments SET acked = 1, data = NULL WHERE id = ? AND acked = 0").bind(id),
      );
    }
  }
  let acked = 0;
  if (stmts.length > 0) {
    const results = await env.DB.batch(stmts);
    for (const r of results) acked += r.meta.changes ?? 0;
  }
  // Hermes holds its own copy once it acks an attachment; drop the blob now.
  const attIds = unique.filter((i) => i.startsWith("att_"));
  if (attIds.length) await env.ATTACHMENTS.delete(attIds).catch((e) =>
    console.error("r2 delete on ack failed", e instanceof Error ? e.message : String(e)));
  return json({ acked });
}

interface SendBody {
  to?: unknown;
  subject?: unknown;
  text?: unknown;
  html?: unknown;
  inReplyTo?: unknown;
  references?: unknown;
  attachments?: unknown;
}

const optStr = (v: unknown): string | undefined => (typeof v === "string" && v !== "" ? v : undefined);

async function send(request: Request, env: Env): Promise<Response> {
  let b: SendBody;
  try {
    b = (await request.json()) as SendBody;
  } catch {
    return err(400, "validation", "body must be JSON");
  }
  if (typeof b !== "object" || b === null) return err(400, "validation", "body must be an object");

  const to = optStr(b.to);
  const subject = optStr(b.subject);
  const text = optStr(b.text);
  const html = optStr(b.html);
  if (!to) return err(400, "validation", "to is required");
  if (!subject) return err(400, "validation", "subject is required");
  if (!text && !html) return err(400, "validation", "one of text or html is required");
  for (const k of ["text", "html", "inReplyTo", "references"] as const) {
    if (b[k] !== undefined && typeof b[k] !== "string") return err(400, "validation", `${k} must be a string`);
  }

  // Accept "Name <addr>" but check only the bare address.
  const bare = (/<([^<>]+)>\s*$/.exec(to)?.[1] ?? to).trim().toLowerCase();
  if (!csv(env.ALLOWED_RECIPIENTS).includes(bare)) return err(403, "recipient_not_allowed");

  const attachments: EmailAttachment[] = [];
  if (b.attachments !== undefined) {
    if (!Array.isArray(b.attachments)) return err(400, "validation", "attachments must be an array");
    for (const a of b.attachments as unknown[]) {
      const o = a as { filename?: unknown; content?: unknown; mimeType?: unknown } | null;
      if (!o || typeof o.filename !== "string" || typeof o.content !== "string") {
        return err(400, "validation", "each attachment needs string filename and base64 content");
      }
      let content: Uint8Array;
      try {
        content = base64ToBytes(o.content);
      } catch {
        return err(400, "validation", `attachment ${o.filename}: invalid base64`);
      }
      attachments.push({
        disposition: "attachment",
        filename: o.filename,
        type: typeof o.mimeType === "string" && o.mimeType ? o.mimeType : "application/octet-stream",
        content,
      });
    }
  }

  const headers: Record<string, string> = {};
  const inReplyTo = optStr(b.inReplyTo);
  const references = optStr(b.references);
  if (inReplyTo) headers["In-Reply-To"] = inReplyTo;
  if (references) headers["References"] = references;
  for (const v of Object.values(headers)) {
    if (/[\r\n]/.test(v)) return err(400, "validation", "header values must not contain newlines");
  }

  // Email Service rejects Message-ID in headers (E_HEADER_NOT_ALLOWED); it generates one.
  const fromAddress = fromAddressOf(env);
  try {
    const result = await env.EMAIL.send({
      to,
      from: { email: fromAddress, name: env.EMAIL_FROM_NAME },
      replyTo: fromAddress,
      subject,
      ...(text ? { text } : {}),
      ...(html ? { html } : {}),
      ...(Object.keys(headers).length ? { headers } : {}),
      ...(attachments.length ? { attachments } : {}),
    });
    return json({ messageId: result.messageId });
  } catch (e) {
    return err(502, "send_failed", e instanceof Error ? e.message : String(e));
  }
}

// ---------- retention ----------

/**
 * Picked-up mail goes after 3 days, never-picked-up mail after 30. Runs on the
 * daily cron trigger. Attachment blobs are removed from R2 alongside their rows.
 */
async function purge(env: Env): Promise<void> {
  const now = Date.now();
  const ackedCutoff = new Date(now - ACKED_RETENTION_MS).toISOString();
  const staleCutoff = new Date(now - UNACKED_RETENTION_MS).toISOString();
  const doomedSql =
    "SELECT id FROM messages WHERE (acked = 1 AND received_at < ?1) OR received_at < ?2";
  const atts = await env.DB.prepare(
    `SELECT id FROM attachments WHERE message_id IN (${doomedSql}) OR received_at < ?2`,
  )
    .bind(ackedCutoff, staleCutoff)
    .all<{ id: string }>();
  const attIds = atts.results.map((r) => r.id);
  for (let i = 0; i < attIds.length; i += 1000) {
    await env.ATTACHMENTS.delete(attIds.slice(i, i + 1000));
  }
  const res = await env.DB.batch([
    env.DB.prepare(
      `DELETE FROM attachments WHERE message_id IN (${doomedSql}) OR received_at < ?2`,
    ).bind(ackedCutoff, staleCutoff),
    env.DB.prepare(
      "DELETE FROM messages WHERE (acked = 1 AND received_at < ?1) OR received_at < ?2",
    ).bind(ackedCutoff, staleCutoff),
  ]);
  const gone = res.map((r) => r.meta.changes ?? 0);
  if (gone[0] || gone[1]) console.log(`purge: attachments=${gone[0]} messages=${gone[1]}`);
}

// ---------- entry points ----------

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    const { pathname } = url;
    const method = request.method;

    if (pathname === "/healthz" && method === "GET") return json({ ok: true });

    if (!(await authorized(request, env))) return err(401, "unauthorized");

    try {
      if (pathname === "/v1/emails" && method === "GET") return await listEmails(url, env);
      if (pathname.startsWith("/v1/attachments/") && method === "GET") {
        return await getAttachment(decodeURIComponent(pathname.slice("/v1/attachments/".length)), env);
      }
      if (pathname === "/v1/ack" && method === "POST") return await ack(request, env);
      if (pathname === "/v1/send" && method === "POST") return await send(request, env);
    } catch (e) {
      console.error("request failed", e instanceof Error ? e.message : String(e));
      return err(500, "internal_error");
    }
    return err(404, "not_found");
  },

  async email(message: ForwardableEmailMessage, env: Env, _ctx: ExecutionContext): Promise<void> {
    await handleEmail(message, env);
  },

  async scheduled(_controller: ScheduledController, env: Env, _ctx: ExecutionContext): Promise<void> {
    await purge(env);
  },
} satisfies ExportedHandler<Env>;
