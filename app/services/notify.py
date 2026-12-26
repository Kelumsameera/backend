"""Send messages to phones: Telegram and email. Both are off until configured in .env."""

from __future__ import annotations

import asyncio
import json
import logging
import smtplib
import urllib.error
import urllib.request
import uuid
from email.message import EmailMessage
from pathlib import Path

from app.config import settings

log = logging.getLogger("notify")

# Wait before each try, so a short internet outage does not lose an alert (seconds)
RETRY_DELAYS = (0, 30, 120, 600)

_tasks: set[asyncio.Task] = set()


def _split(value: str) -> list[str]:
    return [v.strip() for v in value.split(",") if v.strip()]


def channels() -> dict[str, bool]:
    return {
        "telegram": bool(settings.telegram_bot_token.strip() and _split(settings.telegram_chat_id)),
        "email": bool(settings.smtp_host.strip() and _split(settings.alert_email_to)),
    }


def _telegram_call(method: str, body: bytes, content_type: str) -> None:
    url = f"https://api.telegram.org/bot{settings.telegram_bot_token.strip()}/{method}"
    request = urllib.request.Request(url, data=body, headers={"Content-Type": content_type})
    with urllib.request.urlopen(request, timeout=30):
        pass


def _send_telegram(subject: str, text: str, attachment: Path | None) -> None:
    message = f"{subject}\n{text}".strip()
    for chat_id in _split(settings.telegram_chat_id):
        if attachment is None:
            body = json.dumps({"chat_id": chat_id, "text": message}).encode()
            _telegram_call("sendMessage", body, "application/json")
            continue
        boundary = uuid.uuid4().hex
        parts = b"".join(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
            for k, v in (("chat_id", chat_id), ("caption", message[:1000]))
        )
        head = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="document"; '
            f'filename="{attachment.name}"\r\nContent-Type: application/pdf\r\n\r\n'
        ).encode()
        body = parts + head + attachment.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
        _telegram_call("sendDocument", body, f"multipart/form-data; boundary={boundary}")


def _send_email(subject: str, text: str, attachment: Path | None) -> None:
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = settings.smtp_from.strip() or settings.smtp_user.strip()
    message["To"] = ", ".join(_split(settings.alert_email_to))
    message.set_content(text or subject)
    if attachment is not None:
        message.add_attachment(
            attachment.read_bytes(), maintype="application", subtype="pdf", filename=attachment.name
        )
    ssl = settings.smtp_port == 465
    client = (smtplib.SMTP_SSL if ssl else smtplib.SMTP)(
        settings.smtp_host.strip(), settings.smtp_port, timeout=30
    )
    with client:
        if not ssl and settings.smtp_starttls:
            client.starttls()
        if settings.smtp_user.strip():
            client.login(settings.smtp_user.strip(), settings.smtp_password)
        client.send_message(message)


_SENDERS = {"telegram": _send_telegram, "email": _send_email}


async def _try_send(channel: str, subject: str, text: str, attachment: Path | None) -> str | None:
    """Returns None when sent, else a short reason. The reason never holds the bot token."""
    try:
        await asyncio.to_thread(_SENDERS[channel], subject, text, attachment)
        return None
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code}"
    except Exception as e:
        return type(e).__name__


async def send_now(subject: str, text: str) -> dict[str, str]:
    """One try on every configured channel; returns channel -> "sent" or the reason."""
    active = [c for c, on in channels().items() if on]
    results = await asyncio.gather(*(_try_send(c, subject, text, None) for c in active))
    return {c: error or "sent" for c, error in zip(active, results)}


async def _deliver(channel: str, subject: str, text: str, attachment: Path | None) -> None:
    for delay in RETRY_DELAYS:
        await asyncio.sleep(delay)
        error = await _try_send(channel, subject, text, attachment)
        if error is None:
            return
        log.warning("%s message not sent (%s)", channel, error)
    log.error("Gave up on %s message: %s", channel, subject)


def send(subject: str, text: str = "", attachment: Path | None = None) -> None:
    """Send in the background with retries; polling never waits for it."""
    for channel, on in channels().items():
        if on:
            task = asyncio.create_task(_deliver(channel, subject, text, attachment))
            _tasks.add(task)
            task.add_done_callback(_tasks.discard)
