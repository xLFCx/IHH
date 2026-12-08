"""Where staff notifications go: ntfy, email, SMS and chat webhooks.

Every channel is off until its settings are present. Nothing here decides WHAT to
send; kit.notify hands each channel a finished Message and records the result.

Every network call goes through `http_post` or `smtp_send`, so tests replace those two
and nothing in the suite can reach a real server.
"""

import base64
import hashlib
import hmac
import json
import smtplib
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage

TIMEOUT = 15
SMS_MAX = 300  # one or two segments; the link is what matters


@dataclass(frozen=True)
class Message:
    event: str
    level: str  # "action" | "info"
    title: str
    text: str
    link: str  # full URL to a signed-in page, or "" if no base URL is set


class Undelivered(Exception):
    """The provider certainly did not take the message (refused, or no connection).
    Safe to try again. Any other error might have been delivered, so it is not retried."""


def http_post(url: str, body: bytes, headers: dict) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as reply:
            return reply.status, reply.read(4096)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(4096)
    except urllib.error.URLError as exc:
        # Name lookup or connect failed: nothing was sent.
        raise Undelivered(
            f"cannot reach {urllib.parse.urlsplit(url).hostname}"
        ) from exc


def _check(status: int, what: str) -> None:
    if not 200 <= status < 300:
        raise Undelivered(f"{what} answered HTTP {status}")


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def _csv(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


# ---- email (also the SMS gateway) ----


def smtp_send(env: dict, to: list[str], subject: str, body: str) -> None:
    host = env.get("NOTIFY_SMTP_HOST", "")
    port = int(env.get("NOTIFY_SMTP_PORT") or 587)
    security = env.get("NOTIFY_SMTP_SECURITY") or "starttls"
    msg = EmailMessage()
    msg["From"] = env.get("NOTIFY_EMAIL_FROM", "")
    msg["To"] = ", ".join(to)
    msg["Subject"] = subject
    msg.set_content(body)
    context = ssl.create_default_context()
    try:
        # Looked up at call time, so the test suite's smtplib block always applies.
        if security == "ssl":
            server = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT, context=context)
        else:
            server = smtplib.SMTP(host, port, timeout=TIMEOUT)
    except OSError as exc:
        raise Undelivered(
            f"cannot reach the mail server ({type(exc).__name__})"
        ) from exc
    with server:
        if security == "starttls":
            server.starttls(context=context)
        user = env.get("NOTIFY_SMTP_USER", "")
        if user:
            server.login(user, env.get("NOTIFY_SMTP_PASSWORD", ""))
        refused = server.send_message(msg)
    if refused and len(refused) == len(to):
        raise Undelivered("the mail server refused every recipient")


class Channel:
    name = ""
    label = ""
    # (setting, required, secret). The admin page shows names only, never values.
    settings: tuple[tuple[str, bool, bool], ...] = ()

    def __init__(self, env: dict):
        self.env = env

    def missing(self) -> list[str]:
        return [
            key
            for key, required, _ in self.settings
            if required and not self.env.get(key)
        ]

    @property
    def configured(self) -> bool:
        return not self.missing()

    def describe(self) -> list[tuple[str, str]]:
        """Variable NAMES and whether each is set. Never a value, not even part of
        one: recipients, URLs and account ids are as private as the passwords."""
        out = []
        for key, required, _ in self.settings:
            if self.env.get(key):
                state = "set"
            else:
                state = "missing" if required else "not set (optional)"
            out.append((key, state))
        return out

    def send(self, message: Message) -> str:
        """Deliver, or raise. Returns a short note for the delivery log (no content)."""
        raise NotImplementedError


class Ntfy(Channel):
    name, label = "ntfy", "ntfy push"
    url_key, token_key = "NOTIFY_NTFY_URL", "NOTIFY_NTFY_TOKEN"
    settings = (
        ("NOTIFY_NTFY_URL", True, False),
        ("NOTIFY_NTFY_TOKEN", False, True),
    )

    def send(self, message: Message) -> str:
        headers = {
            # ntfy reads headers as latin-1; keep them plain.
            "Title": message.title.encode("ascii", "replace").decode(),
            "Priority": "high" if message.level == "action" else "default",
            "Tags": "warning" if message.level == "action" else "inbox_tray",
        }
        if message.link:
            headers["Click"] = message.link
        token = self.env.get(self.token_key, "")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        body = message.text + (f"\n{message.link}" if message.link else "")
        status, _ = http_post(self.env[self.url_key], body.encode(), headers)
        _check(status, "ntfy")
        return "accepted"


class NtfyIt(Ntfy):
    """A second ntfy topic, for IT: it sends no staff events until an admin picks
    some, and is meant for the channel's "System alerts for IT" switch."""

    name, label = "ntfy_it", "IT push (ntfy)"
    url_key, token_key = "NOTIFY_NTFY_IT_URL", "NOTIFY_NTFY_IT_TOKEN"
    settings = (
        ("NOTIFY_NTFY_IT_URL", True, False),
        ("NOTIFY_NTFY_IT_TOKEN", False, True),
    )


class Email(Channel):
    name, label = "email", "Email"
    settings = (
        ("NOTIFY_EMAIL_TO", True, False),
        ("NOTIFY_EMAIL_FROM", True, False),
        ("NOTIFY_SMTP_HOST", True, False),
        ("NOTIFY_SMTP_PORT", False, False),
        ("NOTIFY_SMTP_SECURITY", False, False),
        ("NOTIFY_SMTP_USER", False, False),
        ("NOTIFY_SMTP_PASSWORD", False, True),
    )

    def send(self, message: Message) -> str:
        to = _csv(self.env["NOTIFY_EMAIL_TO"])
        body = message.text
        if message.link:
            body += f"\n\nOpen it (sign-in required):\n{message.link}"
        body += "\n\nThis is an automatic message from the referral system."
        smtp_send(self.env, to, message.title, body)
        return f"{len(to)} recipient(s)"


class Webhook(Channel):
    """Slack and Teams incoming webhooks, or plain JSON for anything else."""

    name, label = "webhook", "Chat webhook (Slack / Teams / JSON)"
    settings = (
        ("NOTIFY_WEBHOOK_URL", True, True),  # the URL itself is the credential
        ("NOTIFY_WEBHOOK_FORMAT", False, False),
    )

    def payload(self, message: Message) -> dict:
        fmt = self.env.get("NOTIFY_WEBHOOK_FORMAT") or "slack"
        line = f"*{message.title}*\n{message.text}"
        if fmt == "slack":
            if message.link:
                line += f"\n<{message.link}|Open in the referral system>"
            return {"text": line}
        if fmt == "teams":
            # A Teams Workflow ("Post to a channel when a webhook request is
            # received") posts each Adaptive Card in "attachments"; it rejects the
            # old MessageCard shape ("attachments is Null").
            card = {
                "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                "type": "AdaptiveCard",
                "version": "1.4",
                "body": [
                    {
                        "type": "TextBlock",
                        "text": message.title,
                        "weight": "Bolder",
                        "size": "Medium",
                        "wrap": True,
                        "color": "Attention"
                        if message.level == "action"
                        else "Default",
                    },
                    {"type": "TextBlock", "text": message.text, "wrap": True},
                ],
            }
            if message.link:
                card["actions"] = [
                    {"type": "Action.OpenUrl", "title": "Open", "url": message.link}
                ]
            return {
                "type": "message",
                "attachments": [
                    {
                        "contentType": "application/vnd.microsoft.card.adaptive",
                        "contentUrl": None,
                        "content": card,
                    }
                ],
            }
        if fmt == "teams-legacy":
            # Retired Office 365 connector webhooks, for a tenant that still has one.
            card = {
                "@type": "MessageCard",
                "@context": "https://schema.org/extensions",
                "summary": message.title,
                "title": message.title,
                "text": message.text,
                "themeColor": "FACC0A" if message.level == "action" else "1A2187",
            }
            if message.link:
                card["potentialAction"] = [
                    {
                        "@type": "OpenUri",
                        "name": "Open",
                        "targets": [{"os": "default", "uri": message.link}],
                    }
                ]
            return card
        if fmt == "json":
            return {
                "event": message.event,
                "level": message.level,
                "title": message.title,
                "text": message.text,
                "url": message.link,
            }
        raise Undelivered(
            f"NOTIFY_WEBHOOK_FORMAT must be slack, teams, teams-legacy or json,"
            f" not {fmt!r}"
        )

    def send(self, message: Message) -> str:
        body = json.dumps(self.payload(message)).encode()
        status, _ = http_post(
            self.env["NOTIFY_WEBHOOK_URL"], body, {"Content-Type": "application/json"}
        )
        _check(status, "the webhook")
        return "accepted"


# ---- SMS ----


def sms_text(message: Message) -> str:
    text = f"{message.title}. {message.text}"
    room = SMS_MAX - (len(message.link) + 1 if message.link else 0)
    if len(text) > room:
        text = text[: room - 1].rstrip() + "…"
    return f"{text} {message.link}" if message.link else text


class Sms(Channel):
    """One channel, four providers. NOTIFY_SMS_PROVIDER picks which:
    gateway (carrier email-to-SMS addresses, sent with the email settings), twilio,
    vonage, or sns (AWS)."""

    name, label = "sms", "SMS"
    PROVIDERS = {
        "gateway": (
            ("NOTIFY_EMAIL_FROM", True, False),
            ("NOTIFY_SMTP_HOST", True, False),
        ),
        "twilio": (
            ("NOTIFY_TWILIO_ACCOUNT_SID", True, False),
            ("NOTIFY_TWILIO_AUTH_TOKEN", True, True),
            ("NOTIFY_TWILIO_FROM", True, False),
        ),
        "vonage": (
            ("NOTIFY_VONAGE_API_KEY", True, False),
            ("NOTIFY_VONAGE_API_SECRET", True, True),
            ("NOTIFY_VONAGE_FROM", True, False),
        ),
        "sns": (
            ("NOTIFY_SNS_REGION", True, False),
            ("NOTIFY_AWS_ACCESS_KEY_ID", True, False),
            ("NOTIFY_AWS_SECRET_ACCESS_KEY", True, True),
        ),
    }

    def __init__(self, env: dict):
        super().__init__(env)
        self.provider = env.get("NOTIFY_SMS_PROVIDER", "")
        self.settings = (
            ("NOTIFY_SMS_PROVIDER", True, False),
            ("NOTIFY_SMS_TO", True, False),
        ) + self.PROVIDERS.get(self.provider, ())

    def missing(self) -> list[str]:
        out = super().missing()
        if self.provider and self.provider not in self.PROVIDERS:
            out.append("NOTIFY_SMS_PROVIDER (gateway, twilio, vonage or sns)")
        return out

    def send(self, message: Message) -> str:
        text = sms_text(message)
        to = _csv(self.env["NOTIFY_SMS_TO"])
        if self.provider == "gateway":
            # A gateway address (5551234567@carrier.example) turns an email into a text.
            smtp_send(self.env, to, "", text)
            return f"{len(to)} number(s) via gateway"
        sender = {"twilio": self._twilio, "vonage": self._vonage, "sns": self._sns}[
            self.provider
        ]
        failed = []
        for number in to:
            try:
                sender(number, text)
            except Undelivered as exc:
                failed.append(str(exc))
        if failed and len(failed) == len(to):
            raise Undelivered(failed[0])
        note = f"{len(to) - len(failed)}/{len(to)} number(s) via {self.provider}"
        return note + (f"; {failed[0]}" if failed else "")

    def _twilio(self, number: str, text: str) -> None:
        sid = self.env["NOTIFY_TWILIO_ACCOUNT_SID"]
        url = f"https://api.twilio.com/2010-04-01/Accounts/{urllib.parse.quote(sid)}/Messages.json"
        body = urllib.parse.urlencode(
            {"To": number, "From": self.env["NOTIFY_TWILIO_FROM"], "Body": text}
        ).encode()
        status, _ = http_post(
            url,
            body,
            {
                "Authorization": _basic(sid, self.env["NOTIFY_TWILIO_AUTH_TOKEN"]),
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        _check(status, "Twilio")

    def _vonage(self, number: str, text: str) -> None:
        body = urllib.parse.urlencode(
            {
                "api_key": self.env["NOTIFY_VONAGE_API_KEY"],
                "api_secret": self.env["NOTIFY_VONAGE_API_SECRET"],
                "from": self.env["NOTIFY_VONAGE_FROM"],
                "to": number.lstrip("+"),
                "text": text,
            }
        ).encode()
        status, reply = http_post(
            "https://rest.nexmo.com/sms/json",
            body,
            {"Content-Type": "application/x-www-form-urlencoded"},
        )
        _check(status, "Vonage")
        # Vonage answers 200 even when it refuses; the per-message status says.
        try:
            parts = json.loads(reply).get("messages") or [{}]
        except ValueError:
            return
        if str(parts[0].get("status", "0")) != "0":
            raise Undelivered(
                f"Vonage refused the message (status {parts[0].get('status')})"
            )

    def _sns(self, number: str, text: str, now: datetime | None = None) -> None:
        region = self.env["NOTIFY_SNS_REGION"]
        host = f"sns.{region}.amazonaws.com"
        body = urllib.parse.urlencode(
            {
                "Action": "Publish",
                "PhoneNumber": number,
                "Message": text,
                "MessageAttributes.entry.1.Name": "AWS.SNS.SMS.SMSType",
                "MessageAttributes.entry.1.Value.DataType": "String",
                "MessageAttributes.entry.1.Value.StringValue": "Transactional",
                "Version": "2010-03-31",
            }
        ).encode()
        headers = sigv4_headers(
            self.env["NOTIFY_AWS_ACCESS_KEY_ID"],
            self.env["NOTIFY_AWS_SECRET_ACCESS_KEY"],
            region,
            "sns",
            host,
            body,
            now or datetime.now(timezone.utc),
        )
        status, _ = http_post(f"https://{host}/", body, headers)
        _check(status, "AWS SNS")


def sigv4_headers(key_id, secret, region, service, host, body: bytes, now) -> dict:
    """AWS Signature Version 4 for a form POST to "/" (the SNS query API)."""
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    day = amz_date[:8]
    content_type = "application/x-www-form-urlencoded; charset=utf-8"
    payload_hash = hashlib.sha256(body).hexdigest()
    signed = "content-type;host;x-amz-date"
    canonical = "\n".join(
        [
            "POST",
            "/",
            "",
            f"content-type:{content_type}\nhost:{host}\nx-amz-date:{amz_date}\n",
            signed,
            payload_hash,
        ]
    )
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical.encode()).hexdigest(),
        ]
    )

    def mac(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode(), hashlib.sha256).digest()

    key = mac(
        mac(mac(mac(f"AWS4{secret}".encode(), day), region), service), "aws4_request"
    )
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    return {
        "Content-Type": content_type,
        "X-Amz-Date": amz_date,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={key_id}/{scope}, "
            f"SignedHeaders={signed}, Signature={signature}"
        ),
    }


ALL = (Ntfy, NtfyIt, Email, Sms, Webhook)


def build(env: dict) -> list[Channel]:
    return [cls(env) for cls in ALL]
