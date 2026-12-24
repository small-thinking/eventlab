"""No live Kalshi calls or account credentials are used by these tests."""

import base64

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from eventlab.kalshi_auth import check_access

TIMESTAMP = 1_798_070_400_123
PATH = "/trade-api/v2/account/limits"
HOST = "external-api-read.kalshi.com"


def configured_key(tmp_path, monkeypatch, key):
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    key_path = tmp_path / "ephemeral.pem"
    key_path.write_bytes(pem)
    monkeypatch.setenv("KALSHI_API_KEY_ID", "test-key-id")
    monkeypatch.setenv("KALSHI_PRIVATE_KEY_PATH", str(key_path))


def mock_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


@pytest.mark.parametrize("kind", ["ed25519", "rsa"])
def test_fixed_get_and_signature(tmp_path, monkeypatch, kind):
    key = (
        Ed25519PrivateKey.generate()
        if kind == "ed25519"
        else rsa.generate_private_key(public_exponent=65537, key_size=2048)
    )
    configured_key(tmp_path, monkeypatch, key)
    requests = []

    def handler(request):
        requests.append(request)
        assert request.method == "GET"
        assert request.url.host == HOST
        assert request.url.path == PATH
        assert not request.url.query
        assert request.headers["KALSHI-ACCESS-KEY"] == "test-key-id"
        assert request.headers["KALSHI-ACCESS-TIMESTAMP"] == str(TIMESTAMP)
        signature = base64.b64decode(request.headers["KALSHI-ACCESS-SIGNATURE"])
        message = f"{TIMESTAMP}GET{PATH}".encode()
        if kind == "ed25519":
            key.public_key().verify(signature, message)
        else:
            key.public_key().verify(
                signature,
                message,
                padding.PSS(
                    mgf=padding.MGF1(hashes.SHA256()), salt_length=hashes.SHA256().digest_size
                ),
                hashes.SHA256(),
            )
        return httpx.Response(200, json={"usage_tier": "Basic", "private_data": "do not return"})

    with mock_client(handler) as client:
        result = check_access(client=client, now_ms=TIMESTAMP)
    assert len(requests) == 1
    assert result == {
        "verified": True,
        "algorithm": "ed25519" if kind == "ed25519" else "rsa-pss-sha256",
        "tier": "basic",
    }


def test_redirect_is_not_followed(tmp_path, monkeypatch):
    configured_key(tmp_path, monkeypatch, Ed25519PrivateKey.generate())
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(302, headers={"Location": "https://attacker.invalid/collect"})

    with mock_client(handler) as client:
        with pytest.raises(ValueError, match="HTTP 302") as error:
            check_access(client=client, now_ms=TIMESTAMP)
    assert len(requests) == 1
    assert "attacker" not in str(error.value)
    assert "test-key-id" not in str(error.value)


def test_http_error_never_exposes_body(tmp_path, monkeypatch):
    configured_key(tmp_path, monkeypatch, Ed25519PrivateKey.generate())

    def handler(request):
        return httpx.Response(401, json={"error": "secret echo", "key": "test-key-id"})

    with mock_client(handler) as client:
        with pytest.raises(ValueError, match="HTTP 401") as error:
            check_access(client=client, now_ms=TIMESTAMP)
    assert "secret echo" not in str(error.value)
    assert "test-key-id" not in str(error.value)


def test_missing_or_invalid_key_fails_before_http(tmp_path, monkeypatch):
    monkeypatch.delenv("KALSHI_API_KEY_ID", raising=False)
    monkeypatch.delenv("KALSHI_PRIVATE_KEY_PATH", raising=False)

    def forbidden(request):
        pytest.fail("HTTP called before valid configuration")

    with mock_client(forbidden) as client:
        with pytest.raises(ValueError, match="missing configuration"):
            check_access(client=client, now_ms=TIMESTAMP)
        monkeypatch.setenv("KALSHI_API_KEY_ID", "test-key-id")
        key_path = tmp_path / "bad.pem"
        key_path.write_text("not a private key")
        monkeypatch.setenv("KALSHI_PRIVATE_KEY_PATH", str(key_path))
        with pytest.raises(ValueError, match="private key unavailable or invalid") as error:
            check_access(client=client, now_ms=TIMESTAMP)
    assert str(key_path) not in str(error.value)


def test_invalid_success_payload_and_network_failure_are_safe(tmp_path, monkeypatch):
    configured_key(tmp_path, monkeypatch, Ed25519PrivateKey.generate())
    with mock_client(lambda request: httpx.Response(200, text="bad json with secret")) as client:
        with pytest.raises(ValueError, match="invalid response \\(HTTP 200\\)") as error:
            check_access(client=client, now_ms=TIMESTAMP)
    assert "secret" not in str(error.value)

    def unavailable(request):
        raise httpx.ConnectError("secret network details", request=request)

    with mock_client(unavailable) as client:
        with pytest.raises(ValueError, match="network failure") as error:
            check_access(client=client, now_ms=TIMESTAMP)
    assert "secret" not in str(error.value)
