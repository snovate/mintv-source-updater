"""Optional AES-256-GCM envelope. Disabled unless explicitly configured; no default key."""
import base64
import json
import os

MAGIC = "mintv-catalog"
NAMES = {"vod.json", "television.m3u", "live.m3u"}


def key_bytes(secret):
    key = base64.b64decode(secret, validate=True)
    if len(key) != 32:
        raise ValueError("MINTV_CATALOG_KEY must be Base64 of exactly 32 bytes")
    return key


def aad(name, key_id):
    if name not in NAMES or not key_id or len(key_id) > 64 or "\n" in key_id:
        raise ValueError("Invalid catalog identity")
    return f"{MAGIC}|1|AES-256-GCM|{name}|{key_id}".encode()


def encrypt(data, name, secret, key_id):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    associated = aad(name, key_id)
    nonce = os.urandom(12)
    cipher = AESGCM(key_bytes(secret)).encrypt(nonce, data, associated)
    return json.dumps({"format": MAGIC, "version": 1, "algorithm": "AES-256-GCM",
                       "catalog": name, "keyId": key_id,
                       "nonce": base64.b64encode(nonce).decode(),
                       "ciphertext": base64.b64encode(cipher).decode()},
                      separators=(",", ":")).encode()


def decrypt(data, name, secret, key_id):
    stripped = data.lstrip()
    if not stripped.startswith(b"{"):
        return data
    try:
        value = json.loads(data)
    except ValueError:
        return data
    if not isinstance(value, dict) or value.get("format") != MAGIC:
        return data
    if (value.get("version") != 1 or value.get("algorithm") != "AES-256-GCM"
            or value.get("catalog") != name or value.get("keyId") != key_id):
        raise ValueError("Unsupported or mismatched catalog envelope")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = base64.b64decode(value["nonce"], validate=True)
    if len(nonce) != 12:
        raise ValueError("Invalid catalog nonce")
    return AESGCM(key_bytes(secret)).decrypt(
        nonce, base64.b64decode(value["ciphertext"], validate=True), aad(name, key_id))


def decode(data, name):
    try:
        return decrypt(data, name, os.environ.get("MINTV_CATALOG_KEY", ""),
                       os.environ.get("MINTV_CATALOG_KEY_ID", ""))
    except Exception as error:
        raise ValueError("Catalog decryption or authentication failed") from error


def encode(data, name):
    # Recovery may supply an already encrypted backup; never nest envelopes.
    data = decode(data, name)
    if os.environ.get("MINTV_ENCRYPT_CATALOGS", "false").lower() != "true":
        return data
    return encrypt(data, name, os.environ.get("MINTV_CATALOG_KEY", ""),
                   os.environ.get("MINTV_CATALOG_KEY_ID", ""))
