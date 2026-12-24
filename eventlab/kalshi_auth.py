"""Narrow, signed Kalshi account access check.

The only HTTP operation is GET /trade-api/v2/account/limits on Kalshi's
production read host. The key's scopes are not inferred from this response.
"""

from __future__ import annotations

import base64
import os
import time
from pathlib import Path

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

_READ_URL = "https://external-api-read.kalshi.com/trade-api/v2/account/limits"
_SIGNED_PATH = "/trade-api/v2/account/limits"
_ALLOWED_TIERS = {"basic", "advanced", "expert", "premier", "paragon", "prime", "prestige"}
_MAX_KEY_BYTES = 64 * 1024


def _load_key(path_text: str):
    try:
        path = Path(path_text).expanduser()
        if not path.is_file() or path.stat().st_size > _MAX_KEY_BYTES:
            raise ValueError
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    except (OSError, ValueError, TypeError):
        raise ValueError("Kalshi access check: private key unavailable or invalid") from None
    if isinstance(key, Ed25519PrivateKey):
        return key, "ed25519"
    if isinstance(key, rsa.RSAPrivateKey) and key.key_size >= 2048:
        return key, "rsa-pss-sha256"
    raise ValueError("Kalshi access check: unsupported private key type")


def check_access(*, client: httpx.Client | None = None, now_ms: int | None = None) -> dict:
    """Verify configured credentials with one fixed, authenticated GET.

    Only a successful JSON response returns verified=True. Errors intentionally
    include no response bodies, URLs, key IDs, file paths, or signatures.
    """
    key_id = os.environ.get("KALSHI_API_KEY_ID", "").strip()
    key_path = os.environ.get("KALSHI_PRIVATE_KEY_PATH", "").strip()
    if not key_id or not key_path:
        raise ValueError("Kalshi access check: missing configuration")
    key, algorithm = _load_key(key_path)
    timestamp = str(int(time.time() * 1000) if now_ms is None else int(now_ms))
    signed_text = (timestamp + "GET" + _SIGNED_PATH).encode("utf-8")
    if isinstance(key, Ed25519PrivateKey):
        signature = key.sign(signed_text)
    else:
        signature = key.sign(
            signed_text,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=hashes.SHA256().digest_size),
            hashes.SHA256(),
        )
    headers = {
        "KALSHI-ACCESS-KEY": key_id,
        "KALSHI-ACCESS-TIMESTAMP": timestamp,
        "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode("ascii"),
    }
    owned = client is None
    if owned:
        client = httpx.Client(timeout=10, follow_redirects=False, trust_env=False)
    try:
        response = client.get(_READ_URL, headers=headers, follow_redirects=False)
    except httpx.HTTPError:
        raise ValueError("Kalshi access check: network failure") from None
    finally:
        if owned:
            client.close()
    if response.status_code != 200:
        raise ValueError(f"Kalshi access check: HTTP {response.status_code}")
    try:
        body = response.json()
    except ValueError:
        raise ValueError("Kalshi access check: invalid response (HTTP 200)") from None
    if not isinstance(body, dict):
        raise ValueError("Kalshi access check: invalid response (HTTP 200)")
    result = {"verified": True, "algorithm": algorithm}
    tier = body.get("usage_tier")
    if isinstance(tier, str) and tier.lower() in _ALLOWED_TIERS:
        result["tier"] = tier.lower()
    return result
