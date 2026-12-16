"""Pairing key, relay box and sealing for the phone app. Same scheme as Tether/Hourglass (protocol/Pairing.kt) with
Sidus's own HMAC labels, so a Sidus box can never be the same as an Hourglass box.

Key: 20 random bytes, written as 32 base32 characters (A-Z, 2-7, no padding).
Box: first 16 bytes of HMAC-SHA256(key, "sidus box v1"), as 32 hex characters.
Seal: AES-256-GCM with key HMAC-SHA256(key, "sidus enc v1"), 12-byte random IV, AAD "<box>/<kind>";
blob = base64(IV + ciphertext + tag). The AAD ties a blob to its box and kind, so a reply can't pass as a note.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEY_BYTES = 20
ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
QR_PREFIX = "sidus:1:"
KIND_NOTE = "note"     # Sidus -> phone
KIND_REPLY = "reply"   # phone -> Sidus


def new_key() -> str:
    return encode(os.urandom(KEY_BYTES))


def encode(data: bytes) -> str:
    out, buf, bits = [], 0, 0
    for b in data:
        buf = (buf << 8) | b
        bits += 8
        while bits >= 5:
            out.append(ALPHABET[(buf >> (bits - 5)) & 31])
            bits -= 5
    if bits:
        out.append(ALPHABET[(buf << (5 - bits)) & 31])
    return "".join(out)


def decode(text: str) -> bytes:
    out, buf, bits = bytearray(), 0, 0
    for ch in text:
        i = ALPHABET.find(ch)
        if i < 0:
            raise ValueError("not base32")
        buf = (buf << 5) | i
        bits += 5
        if bits >= 8:
            out.append((buf >> (bits - 8)) & 0xFF)
            bits -= 8
    return bytes(out)


def valid_key(key: str) -> bool:
    return len(key) == KEY_BYTES * 8 // 5 and all(c in ALPHABET for c in key)


def grouped(key: str) -> str:
    return " ".join(key[i:i + 4] for i in range(0, len(key), 4))


def qr_text(key: str, relay: str) -> str:
    """What the phone scans: sidus:1:<key>:<relay URL>."""
    return f"{QR_PREFIX}{key}:{relay}"


def _hmac(key: str, label: str) -> bytes:
    return hmac.new(decode(key), label.encode(), hashlib.sha256).digest()


def box(key: str) -> str:
    return _hmac(key, "sidus box v1")[:16].hex()


def seal(key: str, kind: str, plain: str) -> str:
    iv = os.urandom(12)
    ct = AESGCM(_hmac(key, "sidus enc v1")).encrypt(iv, plain.encode(), f"{box(key)}/{kind}".encode())
    return base64.b64encode(iv + ct).decode()


def open_blob(key: str, kind: str, blob: str) -> str | None:
    """The plain text, or None if the blob wasn't sealed with this key for this kind."""
    try:
        raw = base64.b64decode(blob, validate=True)
        if len(raw) < 12 + 16:
            return None
        return AESGCM(_hmac(key, "sidus enc v1")).decrypt(raw[:12], raw[12:], f"{box(key)}/{kind}".encode()).decode()
    except Exception:  # noqa: BLE001 - any failure means "not for us"
        return None
