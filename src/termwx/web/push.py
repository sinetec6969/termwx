"""Web Push: notifications on phones that added termwx web, with no account anywhere.

A browser that allows notifications hands the page a *subscription*: an endpoint
at its push service (Apple, Google, Mozilla) plus two keys. termwx encrypts each
message to those keys (RFC 8291, aes128gcm) and signs a short-lived token with its
own VAPID key (RFC 8292), so the push service only ever sees ciphertext and knows
which server sent it. Everything lives next to config.toml, readable only by you:

- push_vapid.pem: termwx's VAPID key (made on first use)
- push.json: the subscriptions and which alerts went out already, so a restart
  doesn't send them again

Endpoints that answer 404/410 (unsubscribed, app removed) are dropped.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import struct
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

log = logging.getLogger("termwx.push")

SUBJECT = "https://github.com/sinetec6969/termwx"  # VAPID contact: push services want a mailto: or https: URL
RECORD_SIZE = 4096
MAX_PAYLOAD = 3000  # bytes of JSON; push services take ~4 KB after encryption
MAX_SUBSCRIPTIONS = 20
SENT_KEEP_S = 3 * 86400  # remember pushed alerts this long
TTL_S = 1800  # a warning that couldn't be delivered in 30 minutes isn't worth delivering
TOKEN_S = 12 * 3600

PostFn = Callable[[str, bytes, dict], Awaitable[int]]


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _point(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def _hkdf(salt: bytes, info: bytes, length: int, ikm: bytes) -> bytes:
    return HKDF(hashes.SHA256(), length, salt=salt, info=info).derive(ikm)


def encrypt(payload: bytes, p256dh: str, auth: str, *, salt: bytes | None = None,
            server_key: ec.EllipticCurvePrivateKey | None = None) -> bytes:
    """RFC 8291 message encryption: one aes128gcm record for the subscription's keys."""
    ua_point = unb64u(p256dh)
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_point)
    auth_secret = unb64u(auth)
    if len(auth_secret) != 16:
        raise ValueError("auth secret must be 16 bytes")
    server_key = server_key or ec.generate_private_key(ec.SECP256R1())
    as_point = _point(server_key.public_key())
    ikm = _hkdf(auth_secret, b"WebPush: info\x00" + ua_point + as_point, 32, server_key.exchange(ec.ECDH(), ua_key))
    salt = salt or os.urandom(16)
    cek = _hkdf(salt, b"Content-Encoding: aes128gcm\x00", 16, ikm)
    nonce = _hkdf(salt, b"Content-Encoding: nonce\x00", 12, ikm)
    if len(payload) + 17 > RECORD_SIZE:
        raise ValueError("payload too large for one record")
    body = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)  # \x02: the last (only) record
    return salt + struct.pack(">I", RECORD_SIZE) + bytes([len(as_point)]) + as_point + body


def vapid_authorization(endpoint: str, key: ec.EllipticCurvePrivateKey, subject: str = SUBJECT,
                        now: float | None = None) -> str:
    """The RFC 8292 Authorization header: an ES256 JWT for the endpoint's origin, plus our public key."""
    u = urlsplit(endpoint)
    header = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    claims = b64u(json.dumps({"aud": f"{u.scheme}://{u.netloc}", "exp": int((now or time.time()) + TOKEN_S),
                              "sub": subject}, separators=(",", ":")).encode())
    r, s = decode_dss_signature(key.sign(f"{header}.{claims}".encode(), ec.ECDSA(hashes.SHA256())))
    sig = b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={header}.{claims}.{sig}, k={b64u(_point(key.public_key()))}"


def valid_subscription(sub) -> bool:
    if not isinstance(sub, dict):
        return False
    endpoint, keys = sub.get("endpoint"), sub.get("keys")
    if not (isinstance(endpoint, str) and endpoint.startswith("https://") and len(endpoint) < 2000):
        return False
    if not isinstance(keys, dict) or not all(isinstance(keys.get(k), str) for k in ("p256dh", "auth")):
        return False
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64u(keys["p256dh"]))
        return len(unb64u(keys["auth"])) == 16
    except (ValueError, TypeError):
        return False


@dataclass
class Message:
    title: str
    body: str
    tag: str = "termwx"  # a newer message with the same tag replaces the older one on the phone
    url: str = "/#alerts"
    urgent: bool = False  # stays on screen until dismissed (tornado warnings and the like)

    def payload(self) -> bytes:
        msg = {"title": self.title, "body": self.body, "tag": self.tag, "url": self.url, "urgent": self.urgent}
        raw = json.dumps(msg, ensure_ascii=False).encode()
        while len(raw) > MAX_PAYLOAD and msg["body"]:
            msg["body"] = msg["body"][: max(0, len(msg["body"]) - 200)].rstrip() + "…"
            raw = json.dumps(msg, ensure_ascii=False).encode()
        return raw


class PushService:
    """termwx web's push subscriptions and sender. `post` sends one request and returns the HTTP status."""

    def __init__(self, directory: Path, post: PostFn | None = None):
        self.dir = directory
        self.key_path = directory / "push_vapid.pem"
        self.state_path = directory / "push.json"
        self._post = post
        self._client = None
        self._key: ec.EllipticCurvePrivateKey | None = None
        self.subscriptions: list[dict] = []
        self.sent: dict[str, float] = {}  # alert key → when it was pushed (unix time)
        self._load()

    # ── storage ──────────────────────────────────────────────────────────────
    def _load(self) -> None:
        try:
            data = json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            return
        subs = data.get("subscriptions") if isinstance(data, dict) else None
        self.subscriptions = [s for s in subs or [] if valid_subscription(s)][:MAX_SUBSCRIPTIONS]
        sent = data.get("sent") if isinstance(data, dict) else None
        if isinstance(sent, dict):
            self.sent = {k: float(v) for k, v in sent.items() if isinstance(k, str) and isinstance(v, (int, float))}

    def _save(self) -> None:
        cutoff = time.time() - SENT_KEEP_S
        self.sent = {k: v for k, v in self.sent.items() if v >= cutoff}
        _write_private(self.state_path, json.dumps({"subscriptions": self.subscriptions, "sent": self.sent}, indent=1))

    @property
    def key(self) -> ec.EllipticCurvePrivateKey:
        if self._key is None:
            try:
                loaded = serialization.load_pem_private_key(self.key_path.read_bytes(), None)
                if not isinstance(loaded, ec.EllipticCurvePrivateKey):
                    raise TypeError("not an EC key")
                self._key = loaded
            except (OSError, ValueError, TypeError):
                self._key = ec.generate_private_key(ec.SECP256R1())
                pem = self._key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption())
                _write_private(self.key_path, pem.decode())
        return self._key

    @property
    def public_key(self) -> str:
        """The applicationServerKey a page subscribes with."""
        return b64u(_point(self.key.public_key()))

    # ── subscriptions ────────────────────────────────────────────────────────
    def subscribe(self, sub: dict, label: str = "") -> bool:
        if not valid_subscription(sub):
            return False
        entry = {"endpoint": sub["endpoint"], "keys": {"p256dh": sub["keys"]["p256dh"], "auth": sub["keys"]["auth"]},
                 "label": label[:80], "added": int(time.time())}
        self.subscriptions = [s for s in self.subscriptions if s["endpoint"] != entry["endpoint"]]
        self.subscriptions.append(entry)
        self.subscriptions = self.subscriptions[-MAX_SUBSCRIPTIONS:]
        self._save()
        return True

    def unsubscribe(self, endpoint: str) -> bool:
        before = len(self.subscriptions)
        self.subscriptions = [s for s in self.subscriptions if s["endpoint"] != endpoint]
        if len(self.subscriptions) != before:
            self._save()
        return len(self.subscriptions) != before

    def has(self, endpoint: str) -> bool:
        return any(s["endpoint"] == endpoint for s in self.subscriptions)

    # ── sending ──────────────────────────────────────────────────────────────
    def was_sent(self, key: str) -> bool:
        return key in self.sent

    def mark_sent(self, keys) -> None:
        now = time.time()
        for k in keys:
            self.sent[k] = now
        self._save()

    async def send(self, msg, endpoint: str | None = None) -> int:
        """Push `msg` (a Message, or anything with title, body, tag and urgent, like alerts.Notice)
        to every subscription, or one. Returns how many push services accepted it."""
        if not isinstance(msg, Message):
            msg = Message(msg.title, msg.body, msg.tag, getattr(msg, "url", "/#alerts"), msg.urgent)
        targets = [s for s in self.subscriptions if endpoint is None or s["endpoint"] == endpoint]
        if not targets:
            return 0
        payload = msg.payload()
        results = await asyncio.gather(*(self._send_one(s, payload, msg) for s in targets))
        gone = [s["endpoint"] for s, status in zip(targets, results, strict=True) if status in (404, 410)]
        if gone:
            self.subscriptions = [s for s in self.subscriptions if s["endpoint"] not in gone]
            self._save()
            log.info("dropped %d push subscription(s) the push service no longer knows", len(gone))
        ok = sum(1 for status in results if 200 <= status < 300)
        log.info("pushed %r to %d of %d device(s)", msg.title, ok, len(targets))
        return ok

    async def _send_one(self, sub: dict, payload: bytes, msg: Message) -> int:
        try:
            body = encrypt(payload, sub["keys"]["p256dh"], sub["keys"]["auth"])
            headers = {
                "Authorization": vapid_authorization(sub["endpoint"], self.key),
                "Content-Encoding": "aes128gcm",
                "Content-Type": "application/octet-stream",
                "TTL": str(TTL_S),
                "Urgency": "high" if msg.urgent else "normal",
                "Topic": _topic(msg.tag),
            }
            status = await (self._post or self._httpx_post)(sub["endpoint"], body, headers)
        except Exception as e:  # noqa: BLE001  one bad subscription or network hiccup mustn't stop the others
            log.warning("push to %s failed: %s", urlsplit(sub["endpoint"]).netloc, e or e.__class__.__name__)
            return 0
        if not 200 <= status < 300:
            log.warning("push service %s answered HTTP %d", urlsplit(sub["endpoint"]).netloc, status)
        return status

    async def _httpx_post(self, url: str, body: bytes, headers: dict) -> int:
        import httpx

        if self._client is None:
            self._client = httpx.AsyncClient(timeout=15.0)
        resp = await self._client.post(url, content=body, headers=headers)
        return resp.status_code

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


def _topic(tag: str) -> str:
    """The Topic header (≤ 32 URL-safe base64 characters): an undelivered message with the same one is replaced."""
    import hashlib

    return b64u(hashlib.sha256(tag.encode()).digest())[:32]


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(tmp, 0o600)
    tmp.replace(path)
