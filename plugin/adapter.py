"""cf-email platform adapter for Hermes Agent — stdlib only.

Polls a Cloudflare Worker for inbound email and replies via POST /v1/send. The Worker (Cloudflare Email
Service) generates the outbound Message-ID and returns it as ``{"messageId": ...}``; the plugin never sets one.
Env (read through the scoped-secret API only): CF_EMAIL_WORKER_URL, CF_EMAIL_BRIDGE_TOKEN,
CF_EMAIL_POLL_INTERVAL (15), CF_EMAIL_ALLOWED_USERS (CSV), CF_EMAIL_ALLOW_ALL_USERS, CF_EMAIL_HOME_ADDRESS.
Policy: one email in, one reply out — plain progress sends flagged ``_interim_send`` are dropped, but
approval and clarify prompts are delivered as their own email (review 162629 point 2).
"""

_VERSION = "0.1.4"

import asyncio
import base64
import contextlib
import datetime
import json
import logging
import mimetypes
import os
import re
import urllib.error
import urllib.request
from email.utils import parseaddr
from typing import Any, Dict, List, Optional

from gateway.platforms._shared import (
    get_scoped_secret as _get_scoped_secret,
    seed_extra_from_env as _seed_extra_from_env,
    send_error as _send_error,
)
from gateway.platforms.base import BasePlatformAdapter, SendResult, cache_document_from_bytes_async
from gateway.platforms.helpers import cancel_task
from gateway.platforms.event import MessageEvent, MessageType
from gateway.config import Platform

logger = logging.getLogger(__name__)

_TRUTHY = {"1", "true", "yes", "on"}
_HTTP_TIMEOUT = 30.0
_SEND_RETRIES = 3
_SEND_BACKOFF = 2.0
_POLL_LIMIT = 10
_SEEN_MAX = 2000
_MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024


# ── pure helpers (unit-testable) ─────────────────────────────────────────────

def is_interim_send(metadata: Optional[dict]) -> bool:
    """True when ``metadata`` marks a Hermes mid-turn progress notice (``_interim_send`` truthy).

    ``send()`` must drop these entirely: this is what guarantees one email in, one reply out."""
    return bool(isinstance(metadata, dict) and metadata.get("_interim_send"))


def normalize_address(raw: str) -> str:
    """``'Name <A@B.com>'`` -> ``'a@b.com'``."""
    return (parseaddr(raw or "")[1] or (raw or "")).strip().lower()


def parse_csv(raw: Any) -> List[str]:
    if isinstance(raw, (list, tuple, set)):
        items = raw
    else:
        items = str(raw or "").split(",")
    return [normalize_address(str(i)) for i in items if str(i).strip()]


def reply_subject(original: str) -> str:
    original = (original or "").strip()
    if not original:
        return "Re: (no subject)"
    return original if re.match(r"(?i)^re:\s", original) else f"Re: {original}"


def build_send_body(to: str, content: str, thread: Optional[dict]) -> dict:
    """Build the POST /v1/send body per CONTRACT.md from the thread metadata of the inbound email.

    ``content`` is agent markdown: it ships as TWO parts like every mail client sends —
    ``text`` (flattened plain text) and ``html`` (rendered), so Outlook/Apple Mail show
    rich text while anything that reads the plain part still gets clean prose."""
    thread = thread or {}
    body: Dict[str, Any] = {
        "to": to,
        "subject": reply_subject(thread["subject"]) if "subject" in thread else "Message from Hermes",
        "text": _plain_text(content),
        "html": _md_to_html(content),
    }  # no "messageId": Cloudflare Email Service rejects custom Message-ID (E_HEADER_NOT_ALLOWED) and assigns its own
    parent = thread.get("messageId") or ""
    if parent:
        body["inReplyTo"] = parent
        body["references"] = " ".join(p for p in ((thread.get("references") or "").strip(), parent) if p)
    return body


def encode_attachment(path: str, filename: Optional[str] = None) -> dict:
    """Read ``path`` and return one ``/v1/send`` attachment: ``{filename, content (base64), mimeType}``.

    Raises ``OSError`` if unreadable and ``ValueError`` if larger than the attachment cap."""
    size = os.path.getsize(path)
    if size > _MAX_ATTACHMENT_BYTES:
        raise ValueError(f"{os.path.basename(path)} is too large ({size} bytes; max {_MAX_ATTACHMENT_BYTES})")
    with open(path, "rb") as fh:
        data = fh.read()
    name = filename or os.path.basename(path) or "attachment"
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    return {"filename": name, "content": base64.b64encode(data).decode("ascii"), "mimeType": mime}


def _strip_html(html: str) -> str:
    """html -> plain text. Uses the stdlib parser, not regex: a quadratic `<script`
    strip on a large hostile HTML file blocked the gateway event loop (review
    162629). Runs under ``asyncio.to_thread`` from the caller."""
    from html.parser import HTMLParser

    class _Text(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self._skip = 0
            self.parts: List[str] = []

        def handle_starttag(self, tag: str, attrs) -> None:  # noqa: ANN001
            if tag in ("script", "style"):
                self._skip += 1
            elif tag in ("br", "p", "div", "tr", "li") and self.parts:
                self.parts.append("\n")

        def handle_endtag(self, tag: str) -> None:
            if tag in ("script", "style") and self._skip:
                self._skip -= 1

        def handle_data(self, data: str) -> None:
            if not self._skip and data:
                self.parts.append(data)

    p = _Text()
    try:
        p.feed(html or "")
        p.close()
    except Exception:
        return re.sub(r"<[^>]+>", " ", html or "").strip()
    return re.sub(r"[ \t]+", " ", "".join(p.parts)).strip()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: Python's default handler copies ``Authorization`` onto the
    redirected request, which would send the bridge token to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _http_request(method: str, url: str, token: str, payload: Optional[dict] = None,
                  timeout: float = _HTTP_TIMEOUT) -> tuple:
    """Blocking HTTP call -> (status, raw_bytes). Raises on network errors; HTTP errors return their status.

    The URL must be https and redirects are refused, so the bearer token never leaves
    the configured Worker host (review 162629 point 1)."""
    if not url.lower().startswith("https://"):
        raise ValueError(f"refusing to send the bearer token over non-https {url!r}")
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", f"cf-email-hermes-plugin/{_VERSION}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def _config_value(extra: dict, env: str, key: str, default: Any = "") -> Any:
    return _get_scoped_secret(env) or extra.get(key, default)


def _is_prompt_send(metadata: Optional[dict]) -> bool:
    """True when an interim send is a user-facing PROMPT (exec approval, slash confirm,
    clarify) that must reach the user as its own email: the gateway marks approvals
    with ``is_approval_prompt: True`` and routes clarifies with their own metadata.
    Only plain progress notices stay dropped (review 162629 point 2)."""
    if not metadata:
        return False
    return bool(metadata.get("is_approval_prompt")) or any(
        str(k).lower().startswith("clarify") for k in metadata)


async def _post_send_with_retries(worker_url: str, token: str, body: dict) -> tuple:
    """POST ``body`` to the Worker's ``/v1/send`` (3 attempts on network/5xx errors).

    Returns ``(ok, message_id, error)``; ``message_id`` is the Worker-reported Cloudflare ``messageId``."""
    last = ""
    for attempt in range(1, _SEND_RETRIES + 1):
        try:
            status, raw = await asyncio.to_thread(_http_request, "POST", f"{worker_url}/v1/send", token, body)
            if status == 200:
                try:
                    mid = (json.loads(raw.decode("utf-8")) or {}).get("messageId")
                except (ValueError, AttributeError):
                    mid = None
                return True, (str(mid) if mid else None), ""
            last = f"HTTP {status} {raw[:200]!r}"
            if status < 500:  # 4xx will not improve on retry
                break
        except asyncio.CancelledError:
            raise
        except Exception as e:
            last = str(e)
        if attempt < _SEND_RETRIES:
            await asyncio.sleep(_SEND_BACKOFF)
    logger.error("cf-email: send to %s failed after retries: %s", body.get("to"), last)
    return False, None, last


class CfEmailAdapter(BasePlatformAdapter):
    """Polls the cf-email Worker and relays email <-> Hermes."""

    label = "cf-email"
    emoji = "📧"
    description = "Email via Cloudflare Worker (polled HTTPS)"
    display_tier = "minimal"

    def __init__(self, config, **kwargs):
        super().__init__(config=config, platform=Platform("cf-email"))
        extra = getattr(config, "extra", {}) or {}
        self.worker_url = str(_config_value(extra, "CF_EMAIL_WORKER_URL", "worker_url")).strip().rstrip("/")
        self.token = str(_config_value(extra, "CF_EMAIL_BRIDGE_TOKEN", "bridge_token")).strip()
        try:
            self.poll_interval = max(1.0, float(_config_value(extra, "CF_EMAIL_POLL_INTERVAL", "poll_interval", 15)))
        except (TypeError, ValueError):
            self.poll_interval = 15.0
        self.allowed_users = set(parse_csv(_get_scoped_secret("CF_EMAIL_ALLOWED_USERS") or extra.get("allowed_users", [])))
        allow_all = _get_scoped_secret("CF_EMAIL_ALLOW_ALL_USERS")
        self.allow_all = str(allow_all if allow_all is not None else extra.get("allow_all_users", "")).lower() in _TRUTHY
        self._poll_task: Optional[asyncio.Task] = None
        self._threads: Dict[str, dict] = {}      # chat_id -> thread metadata of latest inbound
        self._by_message_id: Dict[str, dict] = {}  # inbound messageId -> thread metadata
        self._seen: Dict[str, None] = {}          # ordered dedupe of processed msg ids
        self._warned_deny = False

    @property
    def name(self) -> str:
        return "cf-email"

    # ── lifecycle ──
    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if not self.worker_url or not self.token:
            logger.error("cf-email: CF_EMAIL_WORKER_URL and CF_EMAIL_BRIDGE_TOKEN must be set")
            self._set_fatal_error("config_missing", "CF_EMAIL_WORKER_URL and CF_EMAIL_BRIDGE_TOKEN must be set", retryable=False)
            return False
        if not self.worker_url.lower().startswith("https://"):
            logger.error("cf-email: CF_EMAIL_WORKER_URL must be https (the bridge token would be sent in cleartext over %s)", self.worker_url)
            self._set_fatal_error("config_bad_scheme", "CF_EMAIL_WORKER_URL must be https", retryable=False)
            return False
        if not self.allowed_users and not self.allow_all:
            logger.warning("cf-email: CF_EMAIL_ALLOWED_USERS is empty and CF_EMAIL_ALLOW_ALL_USERS is not set — "
                           "all inbound mail will be dropped")
        if not self._acquire_platform_lock("cf-email", self.worker_url, f"cf-email {self.worker_url}"):
            return False
        self._poll_task = asyncio.create_task(self._poll_loop())
        self._mark_connected()
        logger.info("cf-email: polling %s every %ss", self.worker_url, self.poll_interval)
        return True

    async def disconnect(self) -> None:
        with contextlib.suppress(Exception):
            self._release_platform_lock()
        self._mark_disconnected()
        await cancel_task(self._poll_task)
        self._poll_task = None

    stop = disconnect

    # ── HTTP ──
    async def _call(self, method: str, path: str, payload: Optional[dict] = None) -> tuple:
        return await asyncio.to_thread(_http_request, method, f"{self.worker_url}{path}", self.token, payload)

    # ── inbound ──
    async def _poll_loop(self) -> None:
        while True:
            try:
                await self._poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("cf-email: poll failed: %s", e)
            await asyncio.sleep(self.poll_interval)

    async def _poll_once(self) -> int:
        status, raw = await self._call("GET", f"/v1/emails?limit={_POLL_LIMIT}")
        if status != 200:
            logger.warning("cf-email: GET /v1/emails -> %s %s", status, raw[:200])
            return 0
        messages = (json.loads(raw.decode("utf-8")) or {}).get("messages") or []
        ack_ids: List[str] = []
        for msg in messages:  # oldest first
            mid = msg.get("id")
            if not mid:
                continue
            ack_ids.append(mid)
            if mid in self._seen:
                continue
            try:
                ack_ids.extend(await self._handle_email(msg))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("cf-email: failed handling %s: %s", mid, e)
            self._seen[mid] = None
            while len(self._seen) > _SEEN_MAX:
                self._seen.pop(next(iter(self._seen)))
        if ack_ids:
            status, raw = await self._call("POST", "/v1/ack", {"ids": ack_ids})
            if status != 200:
                logger.warning("cf-email: POST /v1/ack -> %s %s", status, raw[:200])
        return len(messages)

    def _is_allowed(self, sender: str) -> bool:
        return self.allow_all or sender in self.allowed_users

    async def _handle_email(self, msg: dict) -> List[str]:
        """Emit one MessageEvent; returns attachment ids consumed (to be acked)."""
        sender = normalize_address(msg.get("from", ""))
        if not sender:
            return []
        if not self._is_allowed(sender):
            logger.warning("cf-email: dropping mail from %s (not in CF_EMAIL_ALLOWED_USERS)", sender)
            return []
        thread = {"subject": msg.get("subject") or "", "messageId": msg.get("messageId") or "",
                  "inReplyTo": msg.get("inReplyTo") or "", "references": msg.get("references") or ""}
        self._threads[sender] = thread
        if thread["messageId"]:
            self._by_message_id[thread["messageId"]] = thread
            while len(self._by_message_id) > _SEEN_MAX:
                self._by_message_id.pop(next(iter(self._by_message_id)))

        paths: List[str] = []
        types: List[str] = []
        names: List[str] = []
        consumed: List[str] = []
        notes: List[str] = []
        for att in msg.get("attachments") or []:
            aid = att.get("id")
            fname = att.get("filename") or "attachment"
            if not aid:
                continue
            if int(att.get("size") or 0) > _MAX_ATTACHMENT_BYTES:
                notes.append(f"[attachment {fname} skipped: too large]")
                consumed.append(aid)
                continue
            status, data = await self._call("GET", f"/v1/attachments/{aid}")
            if status != 200:
                logger.warning("cf-email: attachment %s -> %s", aid, status)
                notes.append(f"[attachment {fname} could not be fetched]")
                consumed.append(aid)
                continue
            paths.append(await cache_document_from_bytes_async(data, fname))
            types.append(att.get("mimeType") or "application/octet-stream")
            names.append(fname)
            consumed.append(aid)

        body = (msg.get("text") or "").strip() or (await asyncio.to_thread(_strip_html, msg.get("html") or ""))
        subject = thread["subject"]
        text = f"[Subject: {subject}]\n\n{body}" if subject and not re.match(r"(?i)^re:", subject) else body
        if notes:
            text = f"{text}\n\n" + "\n".join(notes)

        source = self.build_source(chat_id=sender, chat_name=msg.get("fromName") or sender, chat_type="dm",
                                   user_id=sender, user_name=msg.get("fromName") or sender)
        event = MessageEvent(
            text=text,
            message_type=MessageType.DOCUMENT if paths else MessageType.TEXT,
            source=source,
            message_id=thread["messageId"] or msg["id"],
            media_urls=paths,
            media_types=types,
            timestamp=datetime.datetime.now(),
        )
        if names and hasattr(event, "media_names"):
            with contextlib.suppress(Exception):
                event.media_names = names
        if self._message_handler:
            await self.handle_message(event)
        return consumed

    # ── outbound ──
    def _prepare(self, chat_id: str, reply_to: Optional[str]) -> tuple:
        """-> (recipient, thread, error)."""
        to = normalize_address(chat_id)
        if not to or "@" not in to:
            return "", None, f"invalid recipient {chat_id!r}"
        return to, self._by_message_id.get(reply_to or "") or self._threads.get(to), None

    async def _deliver(self, body: dict) -> SendResult:
        ok, mid, error = await self._post_send(body)
        if ok:
            return SendResult(success=True, message_id=mid)
        return SendResult(success=False, error=error)

    async def send(self, chat_id: str, content: str, reply_to: Optional[str] = None,
                   metadata: Optional[dict[str, Any]] = None) -> SendResult:
        if is_interim_send(metadata) and not _is_prompt_send(metadata):
            return SendResult(success=True, message_id=None)  # dropped by policy: never email progress notices
        if not content or not content.strip():
            return SendResult(success=False, error="empty message")
        to, thread, error = self._prepare(chat_id, reply_to)
        if error:
            return SendResult(success=False, error=error)
        return await self._deliver(build_send_body(to, content, thread))

    async def send_or_update_status(self, chat_id: str, status_key: str, content: str, *,
                                    metadata: Optional[dict[str, Any]] = None) -> SendResult:
        """Swallow every status-rail send: email cannot edit bubbles, so statuses never
        coalesce here (they would each become an email). Non-warning statuses are the
        recall-indicator / lifecycle chatter lane; genuine warnings are already withheld
        upstream by ``suppress_warning_notifications``. One email in, one reply out."""
        logger.debug("cf-email: dropping status %r for %s (%d chars)", status_key, chat_id, len(content or ""))
        return SendResult(success=True, message_id=None)

    async def _send_file(self, chat_id: str, file_path: str, caption: Optional[str], file_name: Optional[str],
                         reply_to: Optional[str], metadata: Optional[dict]) -> SendResult:
        if is_interim_send(metadata) and not _is_prompt_send(metadata):
            return SendResult(success=True, message_id=None)
        to, thread, error = self._prepare(chat_id, reply_to)
        if error:
            return SendResult(success=False, error=error)
        try:
            att = await asyncio.to_thread(encode_attachment, file_path, file_name)
        except (OSError, ValueError) as e:
            return SendResult(success=False, error=f"cannot attach {file_path!r}: {e}")
        body = build_send_body(to, (caption or "").strip() or f"Attached: {att['filename']}", thread)
        body["attachments"] = [att]
        return await self._deliver(body)

    async def send_document(self, chat_id: str, file_path: str, caption: Optional[str] = None,
                            file_name: Optional[str] = None, reply_to: Optional[str] = None,
                            metadata: Optional[dict[str, Any]] = None, **kwargs) -> SendResult:
        """Email a local file as an attachment on the threaded reply."""
        return await self._send_file(chat_id, file_path, caption, file_name, reply_to, metadata)

    async def send_image_file(self, chat_id: str, image_path: str, caption: Optional[str] = None,
                              reply_to: Optional[str] = None, metadata: Optional[dict[str, Any]] = None,
                              **kwargs) -> SendResult:
        """Email a local image as an attachment on the threaded reply."""
        return await self._send_file(chat_id, image_path, caption, None, reply_to, metadata)

    async def _post_send(self, body: dict) -> tuple:
        """-> (ok, cloudflare_message_id, error)."""
        return await _post_send_with_retries(self.worker_url, self.token, body)

    async def send_typing(self, chat_id: str, metadata=None) -> None:
        """No typing indicator for email."""

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        return {"name": chat_id, "type": "dm", "chat_id": chat_id,
                "subject": self._threads.get(normalize_address(chat_id), {}).get("subject", "")}


# ── registration ─────────────────────────────────────────────────────────────

def check_requirements() -> bool:
    """Passive dependency probe: stdlib only, so always satisfied. Credentials are checked in
    ``validate_config`` / ``is_connected``, never here."""
    return True


def validate_config(config) -> bool:
    extra = getattr(config, "extra", {}) or {}
    return bool(_config_value(extra, "CF_EMAIL_WORKER_URL", "worker_url") and
                _config_value(extra, "CF_EMAIL_BRIDGE_TOKEN", "bridge_token"))


def is_connected(config) -> bool:
    return validate_config(config)


def _env_enablement() -> dict | None:
    url = str(_get_scoped_secret("CF_EMAIL_WORKER_URL", "") or "").strip()
    if not (url and _get_scoped_secret("CF_EMAIL_BRIDGE_TOKEN", "")):
        return None
    seed = _seed_extra_from_env((("CF_EMAIL_POLL_INTERVAL", "poll_interval", float),),
                                home_env="CF_EMAIL_HOME_ADDRESS", home_default="")
    return {"worker_url": url, **seed}


async def _standalone_send(pconfig, chat_id: str, message: str, *, thread_id: Optional[str] = None,
                           media_files: Optional[list] = None, force_document: bool = False) -> dict:
    """Out-of-process delivery (cron without a co-resident gateway): one POST to the Worker.

    ``chat_id`` falls back to ``CF_EMAIL_HOME_ADDRESS``. ``thread_id``/``force_document`` are accepted for
    signature parity; every media file is sent as an attachment."""
    extra = getattr(pconfig, "extra", {}) or {}
    url = str(_config_value(extra, "CF_EMAIL_WORKER_URL", "worker_url") or "").strip().rstrip("/")
    token = str(_config_value(extra, "CF_EMAIL_BRIDGE_TOKEN", "bridge_token") or "").strip()
    if not url or not token:
        return _send_error("cf-email: CF_EMAIL_WORKER_URL and CF_EMAIL_BRIDGE_TOKEN must be configured",
                           nothing_sent=True)
    if not url.lower().startswith("https://"):
        return _send_error(f"cf-email: refusing to send the bearer token over non-https {url!r}",
                           nothing_sent=True)
    home = _get_scoped_secret("CF_EMAIL_HOME_ADDRESS") or extra.get("home_address") or ""
    if not home:
        hc = getattr(pconfig, "home_channel", None)
        home = getattr(hc, "chat_id", "") if hc else ""
    to = normalize_address(chat_id or str(home))
    if not to or "@" not in to:
        return _send_error(f"cf-email: invalid recipient {chat_id or home!r} (set CF_EMAIL_HOME_ADDRESS)",
                           nothing_sent=True)
    if not (message or "").strip() and not media_files:
        return _send_error("cf-email: empty message", nothing_sent=True)
    body = build_send_body(to, (message or "").strip() or "Attached files", None)
    attachments = []
    for path in media_files or []:
        try:
            attachments.append(await asyncio.to_thread(encode_attachment, str(path)))
        except (OSError, ValueError) as e:
            return _send_error(f"cf-email: cannot attach {path!r}: {e}", nothing_sent=True)
    if attachments:
        body["attachments"] = attachments
    ok, mid, error = await _post_send_with_retries(url, token, body)
    if not ok:
        return _send_error(f"cf-email: send failed: {error}")
    return {"success": True, "message_id": mid}


_PLATFORM_HINT = (
    "You are replying by email. Your single final answer is sent as rich HTML email (and\n"
    "a plain-text copy) in ONE message; intermediate progress is never delivered. Markdown\n"
    "renders properly: **bold**, ## headers, - bullet lists, `inline code`, ``` fenced\n"
    "command blocks, and [text](https://...) links. Keep it clean simple markdown; never\n"
    "raw HTML."
)


# Bounded so a long run of unclosed "[" cannot go quadratic (review 162629, round 2).
_MD_LINK = re.compile(r"\[([^\[\]\n]{1,500})\]\((https?://[^)\s\"'<>]{1,2000})\)")
_MD_FENCE = re.compile(r"(?s)```[^\n]*\n?(.*?)```")
_MD_INLINE = (
    (re.compile(r"(?s)`([^`\n]+)`"), r"\1"),
    (re.compile(r"\*\*([^*\n]+)\*\*"), r"\1"),
    (re.compile(r"(?<!\w)\*([^*\n]+)\*(?!\w)"), r"\1"),
    (_MD_LINK, r"\1 (\2)"),
    (re.compile(r"(?m)^#{1,6}[ \t]+(.*?)[ \t]*#*[ \t]*$"), r"\1"),
    (re.compile(r"(?m)^([ \t]*)[-*][ \t]+"), r"\1- "),
    (re.compile(r"(?m)^[ \t]*>[ \t]?"), ""),
    (re.compile(r"(?m)^[ \t]*(-{3,}|\*{3,})[ \t]*$"), ""),
)


def _plain_text(content: str) -> str:
    """Flatten agent markdown to plain text for the ``text`` part.

    Fenced code blocks are stashed first (approval prompts embed commands that must
    stay byte-exact), then inline `` `code` `` / ``**bold**`` / ``*italic*`` markers
    are stripped, links become "text (url)", headers/blockquotes/hr collapse, and
    ``* or - bullets`` normalize to dashes."""
    s = str(content or "")
    fences: list = []

    def stash(m):
        fences.append(m.group(1))
        return "\x00%d\x00" % (len(fences) - 1)

    s = _MD_FENCE.sub(stash, s)
    for pat, rep in _MD_INLINE:
        s = pat.sub(rep, s)

    def unstash(m):
        return "\n" + fences[int(m.group(1))] + "\n"

    if fences:
        s = re.sub(chr(0) + r"(\d+)" + chr(0), unstash, s)
    return s.strip()


_MD_BLOCK_FENCE = re.compile(r"(?s)```([^\n]*)\n?(.*?)```")


def _md_to_html(md: str) -> str:
    """Render agent markdown to simple semantic HTML for the ``html`` part.

    Minimal stdlib renderer: fences -> <pre>, # headers -> <h3>, -/* bullets -> <ul>,
    > quotes -> <blockquote>, other lines -> <p>; inline **bold**/*italic*/`code`
    and [text](https url). Everything is entity-escaped before conversion, so agent
    output can never inject HTML."""
    import html as _html

    def esc(s: str) -> str:
        return _html.escape(s, quote=False)

    def inline(s: str) -> str:
        s = re.sub(r"\*\*([^*\n]+)\*\*", r"<strong>\1</strong>", s)
        s = re.sub(r"(?<!\w)\*([^*\n]+)\*(?!\w)", r"<em>\1</em>", s)
        s = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", s)
        s = _MD_LINK.sub(
            lambda m: f'<a href="{_html.escape(_html.unescape(m.group(2)), quote=True)}">{m.group(1)}</a>', s)
        return s

    def render_fence(m: "re.Match[str]") -> str:
        return f"<pre>{esc(m.group(2).strip())}</pre>"

    fences: List[str] = []

    def stash(m: "re.Match[str]") -> str:
        fences.append(render_fence(m))
        return f"\x00hf{len(fences) - 1}\x00"

    s = _MD_BLOCK_FENCE.sub(stash, str(md or ""))
    lines = [l.rstrip() for l in s.splitlines()]
    out: List[str] = []
    para: List[str] = []
    list_open = False

    def flush_para() -> None:
        nonlocal list_open
        if para:
            out.append("<p>" + "<br>".join(inline(esc(p)) for p in para) + "</p>")
            para.clear()
        if list_open:
            out.append("</ul>")
            list_open = False

    for line in lines:
        m_hf = re.match(r"^\x00hf(\d+)\x00$", line)
        if m_hf:
            flush_para()
            out.append(fences[int(m_hf.group(1))])
            continue
        if not line.strip():
            flush_para()
            continue
        m = re.match(r"^#{1,6}[ \t]+(.*)$", line)
        if m:
            flush_para()
            out.append(f"<h3>{inline(esc(m.group(1).strip()))}</h3>")
            continue
        if re.match(r"^[ \t]*(-{3,}|\*{3,})[ \t]*$", line):
            flush_para()
            out.append("<hr>")
            continue
        m = re.match(r"^[ \t]*[-*][ \t]+(.*)$", line)
        if m:
            if para:
                flush_para()
            if not list_open:
                out.append("<ul>")
                list_open = True
            out.append(f"<li>{inline(esc(m.group(1)))}</li>")
            continue
        m_num = re.match(r"^[ \t]*\d+[.)][ \t]+(.*)$", line)
        if m_num:
            if para:
                flush_para()
            if not list_open:
                out.append("<ul>")
                list_open = True
            out.append(f"<li>{inline(esc(m_num.group(1)))}</li>")
            continue
        if re.match(r"^[ \t]*>", line):
            flush_para()
            quoted = line.lstrip(" \t>").strip()
            out.append(f"<blockquote>{inline(esc(quoted))}</blockquote>")
            continue
        para.append(line)
    flush_para()
    return "\n".join(p for p in out if p).strip() or "<p></p>"


def register(ctx):
    """Plugin entry point: called by the Hermes plugin system."""
    ctx.register_platform(
        name="cf-email",
        dashboard_description="Email the agent via a Cloudflare Worker (outbound-only polling).",
        docs_url="https://github.com/drkpxl/cf-email",
        label="Cloudflare Email",
        adapter_factory=CfEmailAdapter,
        check_fn=check_requirements,
        validate_config=validate_config,
        is_connected=is_connected,
        required_env=["CF_EMAIL_WORKER_URL", "CF_EMAIL_BRIDGE_TOKEN"],
        install_hint="No extra packages needed (stdlib only)",
        env_enablement_fn=_env_enablement,
        cron_deliver_env_var="CF_EMAIL_HOME_ADDRESS",
        standalone_sender_fn=_standalone_send,
        allowed_users_env="CF_EMAIL_ALLOWED_USERS",
        allow_all_env="CF_EMAIL_ALLOW_ALL_USERS",
        max_message_length=50_000,
        emoji="📧",
        pii_safe=True,
        allow_update_command=True,
        display_tier="minimal",
        platform_hint=_PLATFORM_HINT,
    )
