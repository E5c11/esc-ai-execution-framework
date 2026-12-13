"""The machine side of esc-ai-bridge: approving from the operator's phone (protocol: esc-ai-bridge PROTOCOL.md v1).

The phone is a static web app; Firebase (Auth + Firestore) only relays. This module is the part that must be right:
it seals what the operator will review with the pairing key `K` (so the relay can't read it), and it accepts an
answer only after verifying the phone's passkey signature itself, against the public key the phone delivered
through the sealed channel, over a challenge computed from this machine's own copy of the request (so the relay
can neither forge nor alter an approval). It also signs the VAPID token for the payload-less Web Push.

Pure: no network (that is `esc_exec.bridge_relay`); it reads and writes only the machine's private bridge state,
`<registry dir>/bridge/`, which sandboxed agents can't see (like `trust/`). No model is ever consulted.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from esc_exec.json_io import load_json, write_private_json

PROTOCOL = "esc-ai-bridge/v1"
KEY_BYTES = 32
IV_BYTES = 12
TAG_BYTES = 16
ES256 = -7
DECISIONS = ("approve", "deny")
REQUEST_LIFETIME = timedelta(hours=23, minutes=50)  # the rules allow at most 24h; leave room for clock skew

# The public relay (its web config is public by design; access is enforced by its Firestore rules). Self-hosters
# override these under `bridge:` in system.yaml.
DEFAULT_RELAY = {
    "project_id": "esc-ai-bridge",
    "api_key": "AIzaSyA0_HLtjyD44dGU6LkZYJw_rsu5g0_DF4s",
    "site": "https://esc-ai-bridge.web.app",
}

_FLAG_UP = 0x01
_FLAG_UV = 0x04


class BridgeError(Exception):
    """Anything that fails a protocol check. Never approve on one."""


# --- encoding -----------------------------------------------------------------------------------------------------


def b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64u_decode(text: str) -> bytes:
    """Strict base64url without padding: one accepted encoding per byte string (as the phone decodes it)."""
    if not isinstance(text, str) or "=" in text or len(text) % 4 == 1:
        raise BridgeError("invalid base64url")
    try:
        data = base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        raise BridgeError("invalid base64url") from None
    if b64u_encode(data) != text:
        raise BridgeError("non-canonical base64url")
    return data


def random_id() -> str:
    """16 random bytes, b64u: request ids (and the phone's own ids)."""
    return b64u_encode(secrets.token_bytes(16))


def _checked_id(name: str, value: str) -> str:
    if not isinstance(value, str) or not value or "\n" in value or "/" in value:
        raise BridgeError(f"invalid {name}")
    return value


def phone_aad(machine_uid: str, phone_id: str) -> str:
    return f"{PROTOCOL}\nphone\n{_checked_id('machineUid', machine_uid)}\n{_checked_id('phoneId', phone_id)}"


def request_aad(machine_uid: str, request_id: str) -> str:
    return f"{PROTOCOL}\nrequest\n{_checked_id('machineUid', machine_uid)}\n{_checked_id('requestId', request_id)}"


# --- sealing ------------------------------------------------------------------------------------------------------


def seal(key: bytes, aad: str, plaintext: bytes, iv: bytes | None = None) -> str:
    """AES-256-GCM, `b64u(iv || ciphertext || tag)`. `iv` only for reproducing fixed test vectors."""
    if len(key) != KEY_BYTES:
        raise BridgeError("pairing key must be 32 bytes")
    iv = secrets.token_bytes(IV_BYTES) if iv is None else iv
    if len(iv) != IV_BYTES:
        raise BridgeError("IV must be 12 bytes")
    return b64u_encode(iv + AESGCM(key).encrypt(iv, plaintext, aad.encode("utf-8")))


def open_sealed(key: bytes, aad: str, sealed: str) -> bytes:
    data = b64u_decode(sealed)
    if len(data) < IV_BYTES + TAG_BYTES:
        raise BridgeError("sealed value too short")
    try:
        return AESGCM(key).decrypt(data[:IV_BYTES], data[IV_BYTES:], aad.encode("utf-8"))
    except InvalidTag:
        raise BridgeError("sealed value does not open with this key and additional data") from None


def answer_challenge(machine_uid: str, request_id: str, decision: str, plaintext: bytes) -> bytes:
    if decision not in DECISIONS:
        raise BridgeError("invalid decision")
    text = (
        f"{PROTOCOL}\nanswer\n{_checked_id('machineUid', machine_uid)}\n{_checked_id('requestId', request_id)}\n"
        f"{decision}\n{hashlib.sha256(plaintext).hexdigest()}"
    )
    return hashlib.sha256(text.encode("utf-8")).digest()


def check_code(key: bytes) -> str:
    """What the terminal and the phone both show, so the operator knows they hold the same `K`."""
    if len(key) != KEY_BYTES:
        raise BridgeError("pairing key must be 32 bytes")
    return f"{int(hashlib.sha256(key).hexdigest()[:8], 16) % 1_000_000:06d}"


_UNRESERVED = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")


def _percent_encode(text: str) -> str:
    """Everything but RFC 3986 unreserved characters, as the phone's URLSearchParams decodes it."""
    return "".join(chr(byte) if byte in _UNRESERVED else f"%{byte:02X}" for byte in text.encode("utf-8"))


def _origin(url: str) -> tuple[str, str]:
    """(scheme, host[:port]) of an absolute URL."""
    scheme, separator, rest = url.partition("://")
    if not separator:
        raise BridgeError("not an absolute URL")
    return scheme, rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]


def pairing_url(site: str, machine_uid: str, key: bytes, name: str) -> str:
    """Everything after `#`, which browsers never send to a server."""
    fragment = f"m={_percent_encode(machine_uid)}&k={b64u_encode(key)}&n={_percent_encode(name)}"
    return f"{site.rstrip('/')}/pair#{fragment}"


# --- requests -----------------------------------------------------------------------------------------------------


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def repository_trust_request(
    machine_uid: str, request_id: str, *, repository: str, state: str, lines: list[str], fingerprint: str,
    now: datetime,
) -> tuple[bytes, datetime]:
    """The plaintext of a `repository-trust` request, and when it expires. `fingerprint` binds the signed bytes to
    the exact command surface shown, so an approval can only ever record that surface."""
    expires = now + REQUEST_LIFETIME
    title = f"{repository}: " + ("commands changed since approval" if state == "changed" else "approve its commands")
    payload = {
        "v": 1, "request": _checked_id("requestId", request_id), "machine": _checked_id("machineUid", machine_uid),
        "kind": "repository-trust", "title": title, "repository": repository, "state": state,
        "lines": [str(line) for line in lines], "fingerprint": fingerprint,
        "created": _iso(now), "expires": _iso(expires),
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), expires


# --- phones -------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Phone:
    """A paired phone, from its sealed record."""

    phone_id: str
    label: str
    rp_id: str
    origin: str
    credential_id: str
    public_key: str  # b64u SPKI DER, P-256
    vapid_public: str  # b64u raw uncompressed point
    vapid_private: str  # b64u 32-byte scalar
    subscription: dict[str, Any] | None
    sign_count: int = 0

    def to_json(self) -> dict[str, Any]:
        return {
            "phone": self.phone_id, "label": self.label, "rpId": self.rp_id, "origin": self.origin,
            "credentialId": self.credential_id, "publicKey": self.public_key, "alg": ES256,
            "vapid": {"publicKey": self.vapid_public, "privateKey": self.vapid_private},
            "subscription": self.subscription, "signCount": self.sign_count,
        }


def _string(document: dict[str, Any], name: str) -> str:
    value = document.get(name)
    if not isinstance(value, str) or not value:
        raise BridgeError(f"phone record: `{name}` must be a non-empty string")
    return value


def parse_phone_record(machine_uid: str, phone_id: str, plaintext: bytes) -> Phone:
    """PROTOCOL.md "Pairing" step 4, checked: the keys must load as P-256, the VAPID pair must match, the origin
    must be https on the passkey's rpId."""
    try:
        document = json.loads(plaintext.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise BridgeError("phone record is not UTF-8 JSON") from None
    if not isinstance(document, dict) or document.get("v") != 1:
        raise BridgeError("phone record: unknown version")
    if document.get("phone") != phone_id:
        raise BridgeError("phone record: phone id does not match its document")
    if document.get("alg") != ES256:
        raise BridgeError("phone record: the passkey must be ES256")
    rp_id, origin = _string(document, "rpId"), _string(document, "origin")
    if origin != f"https://{rp_id}" and not (rp_id == "localhost" and origin.startswith("http://localhost")):
        raise BridgeError("phone record: origin must be https on the passkey's rpId")
    public_key = _string(document, "publicKey")
    _load_spki(public_key)
    vapid = document.get("vapid")
    if not isinstance(vapid, dict):
        raise BridgeError("phone record: `vapid` missing")
    vapid_public, vapid_private = _string(vapid, "publicKey"), _string(vapid, "privateKey")
    if _vapid_key(vapid_private).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint,
    ) != b64u_decode(vapid_public):
        raise BridgeError("phone record: the VAPID public key does not match its private key")
    subscription = document.get("subscription")
    if subscription is not None and not (
        isinstance(subscription, dict) and isinstance(subscription.get("endpoint"), str)
        and subscription["endpoint"].startswith("https://")
    ):
        raise BridgeError("phone record: invalid push subscription")
    label = document.get("label") if isinstance(document.get("label"), str) else ""
    return Phone(
        phone_id=phone_id, label=label, rp_id=rp_id, origin=origin,
        credential_id=_string(document, "credentialId"), public_key=public_key,
        vapid_public=vapid_public, vapid_private=vapid_private, subscription=subscription,
    )


def _load_spki(public_key: str) -> ec.EllipticCurvePublicKey:
    try:
        key = serialization.load_der_public_key(b64u_decode(public_key))
    except ValueError:
        raise BridgeError("phone record: the passkey public key is not SPKI DER") from None
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise BridgeError("phone record: the passkey public key is not P-256")
    return key


def _vapid_key(private: str) -> ec.EllipticCurvePrivateKey:
    scalar = b64u_decode(private)
    if len(scalar) != 32:
        raise BridgeError("VAPID private key must be 32 bytes")
    try:
        return ec.derive_private_key(int.from_bytes(scalar, "big"), ec.SECP256R1())
    except ValueError:
        raise BridgeError("invalid VAPID private key") from None


# --- answers ------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class VerifiedAnswer:
    decision: str
    phone_id: str
    sign_count: int


def verify_answer(
    answer: dict[str, Any], *, machine_uid: str, request_id: str, plaintext: bytes, phones: dict[str, Phone],
) -> VerifiedAnswer:
    """PROTOCOL.md "Answers", every check, against this machine's own `plaintext`. Raises BridgeError on any
    failure; only a returned VerifiedAnswer may be acted on."""
    if not isinstance(answer, dict):
        raise BridgeError("answer is not an object")
    decision, phone_id = answer.get("decision"), answer.get("phone")
    if decision not in DECISIONS:
        raise BridgeError("answer: invalid decision")
    phone = phones.get(phone_id) if isinstance(phone_id, str) else None
    if phone is None:
        raise BridgeError("answer: from a phone this machine never paired")
    authenticator_data = b64u_decode(_answer_field(answer, "authenticatorData"))
    client_data_json = b64u_decode(_answer_field(answer, "clientDataJSON"))
    signature = b64u_decode(_answer_field(answer, "signature"))

    try:
        client_data = json.loads(client_data_json.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise BridgeError("answer: client data is not JSON") from None
    expected = b64u_encode(answer_challenge(machine_uid, request_id, decision, plaintext))
    if not isinstance(client_data, dict) or client_data.get("type") != "webauthn.get":
        raise BridgeError("answer: not a WebAuthn assertion")
    if client_data.get("challenge") != expected:
        raise BridgeError("answer: signed a different request or decision")
    if client_data.get("origin") != phone.origin or client_data.get("crossOrigin") is True:
        raise BridgeError("answer: signed on a different site")

    if len(authenticator_data) < 37:
        raise BridgeError("answer: authenticator data too short")
    if authenticator_data[:32] != hashlib.sha256(phone.rp_id.encode("utf-8")).digest():
        raise BridgeError("answer: passkey for a different site")
    flags = authenticator_data[32]
    if flags & (_FLAG_UP | _FLAG_UV) != (_FLAG_UP | _FLAG_UV):
        raise BridgeError("answer: the phone did not verify the operator")
    sign_count = int.from_bytes(authenticator_data[33:37], "big")

    try:
        decode_dss_signature(signature)
        _load_spki(phone.public_key).verify(
            signature, authenticator_data + hashlib.sha256(client_data_json).digest(), ec.ECDSA(hashes.SHA256()),
        )
    except (ValueError, InvalidSignature):
        raise BridgeError("answer: the passkey signature does not verify") from None
    if (phone.sign_count or sign_count) and sign_count <= phone.sign_count:
        raise BridgeError("answer: signature counter went backwards (a replayed or cloned passkey)")
    return VerifiedAnswer(decision=decision, phone_id=phone.phone_id, sign_count=sign_count)


def _answer_field(answer: dict[str, Any], name: str) -> str:
    value = answer.get(name)
    if not isinstance(value, str) or not value:
        raise BridgeError(f"answer: `{name}` missing")
    return value


# --- web push (RFC 8292 VAPID, no payload) ------------------------------------------------------------------------


def vapid_headers(phone: Phone, site: str, now: datetime) -> dict[str, str] | None:
    """Headers for an empty Web Push to `phone`, or None if it has no subscription. The subject is the site,
    never an operator's address."""
    if not phone.subscription:
        return None
    scheme, host = _origin(phone.subscription["endpoint"])
    header = b64u_encode(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    claims = b64u_encode(json.dumps({
        "aud": f"{scheme}://{host}",
        "exp": int((now + timedelta(hours=12)).timestamp()),
        "sub": site,
    }, separators=(",", ":")).encode())
    signing_input = f"{header}.{claims}".encode("ascii")
    r, s = decode_dss_signature(_vapid_key(phone.vapid_private).sign(signing_input, ec.ECDSA(hashes.SHA256())))
    token = f"{header}.{claims}.{b64u_encode(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"
    return {
        "Authorization": f"vapid t={token}, k={phone.vapid_public}",
        "TTL": "86400", "Urgency": "high", "Content-Length": "0",
    }


# --- machine state ------------------------------------------------------------------------------------------------


@dataclass
class MachineState:
    """This machine's pairing: its anonymous relay account, `K`, and the phones it trusts."""

    machine_uid: str
    refresh_token: str
    key: bytes
    name: str
    relay: dict[str, str]
    phones: dict[str, Phone] = field(default_factory=dict)

    @property
    def paired(self) -> bool:
        return bool(self.phones)


def bridge_directory(registry_path: Path) -> Path:
    return registry_path.parent / "bridge"


def relay_settings(registry: dict[str, Any]) -> dict[str, str]:
    """`bridge:` in system.yaml overrides the public relay, for self-hosters."""
    configured = registry.get("bridge") if isinstance(registry.get("bridge"), dict) else {}
    return {name: str(configured.get(name) or default) for name, default in DEFAULT_RELAY.items()}


def load_machine(registry_path: Path) -> MachineState | None:
    path = bridge_directory(registry_path) / "machine.json"
    if not path.is_file():
        return None
    document = load_json(path)
    phones = {
        phone_id: Phone(
            phone_id=phone_id, label=entry.get("label", ""), rp_id=entry["rpId"], origin=entry["origin"],
            credential_id=entry["credentialId"], public_key=entry["publicKey"],
            vapid_public=entry["vapid"]["publicKey"], vapid_private=entry["vapid"]["privateKey"],
            subscription=entry.get("subscription"), sign_count=int(entry.get("signCount", 0)),
        )
        for phone_id, entry in (document.get("phones") or {}).items()
    }
    return MachineState(
        machine_uid=document["machineUid"], refresh_token=document["refreshToken"],
        key=b64u_decode(document["key"]), name=document["name"], relay=document["relay"], phones=phones,
    )


def save_machine(registry_path: Path, state: MachineState) -> None:
    write_private_json(bridge_directory(registry_path) / "machine.json", {
        "machineUid": state.machine_uid, "refreshToken": state.refresh_token, "key": b64u_encode(state.key),
        "name": state.name, "relay": state.relay,
        "phones": {phone_id: phone.to_json() for phone_id, phone in state.phones.items()},
    })


def forget_machine(registry_path: Path) -> bool:
    path = bridge_directory(registry_path) / "machine.json"
    if path.is_file():
        path.unlink()
        return True
    return False


def new_pairing_key() -> bytes:
    return secrets.token_bytes(KEY_BYTES)
