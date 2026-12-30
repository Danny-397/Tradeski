"""Outgoing email over SMTP, set up with the MAIL_* environment variables.

They are the same names QuantumSafe uses, so one mail provider's settings can be
copied from one Render service to the other.
"""

import logging
import os
import smtplib
import socket
import ssl
import threading
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr

logger = logging.getLogger(__name__)


def configured() -> bool:
    return bool(os.environ.get("MAIL_SERVER") and _sender())


def _sender() -> str:
    return os.environ.get("MAIL_DEFAULT_SENDER") or os.environ.get("MAIL_USERNAME", "")


def _connect(host: str, port: int) -> smtplib.SMTP:
    if port == 465:
        return smtplib.SMTP_SSL(host, port, timeout=20, context=ssl.create_default_context())
    if port == 587:
        # Render's free plan drops outbound 25, 465 and 587. Brevo, SendGrid,
        # Mailgun and Postmark all accept mail on 2525 too.
        try:
            socket.create_connection((host, port), timeout=5).close()
        except OSError:
            port = 2525
    smtp = smtplib.SMTP(host, port, timeout=20)
    if os.environ.get("MAIL_USE_TLS", "true").lower() == "true":
        smtp.starttls(context=ssl.create_default_context())
    return smtp


def _deliver(subject: str, recipient: str, body: str) -> None:
    try:
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = subject, _sender(), recipient
        # Neither is added by smtplib, and mail without them is more likely to be called spam.
        msg["Date"] = formatdate()
        msg["Message-ID"] = make_msgid(domain=parseaddr(_sender())[1].rpartition("@")[2])
        msg.set_content(body)
        with _connect(os.environ["MAIL_SERVER"], int(os.environ.get("MAIL_PORT") or 587)) as smtp:
            if os.environ.get("MAIL_USERNAME"):
                smtp.login(os.environ["MAIL_USERNAME"], os.environ.get("MAIL_PASSWORD", ""))
            smtp.send_message(msg, to_addrs=[recipient])
    except Exception as exc:
        # Never the body: it holds the reset link.
        logger.warning("email not sent (%s): %s", subject, type(exc).__name__)


def send(subject: str, recipient: str, body: str) -> None:
    """Send in the background: a slow mail server must not hold up the response, and
    the wait would also reveal which addresses have an account."""
    threading.Thread(target=_deliver, args=(subject, recipient, body), daemon=True, name="send-email").start()
