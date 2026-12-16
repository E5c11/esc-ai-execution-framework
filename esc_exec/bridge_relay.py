"""Gateway for esc-ai-bridge: the relay's REST APIs (Firebase Auth, Firestore) and Web Push, plus the two flows
built on them -- pairing a phone and asking it to approve a repository's commands.

Everything that decides anything lives in `esc_exec.bridge` (pure): this module only moves sealed bytes and
signatures, and acts on an answer only after `bridge.verify_answer` accepted it.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from esc_exec import bridge
from esc_exec.registry import read_registry
from esc_exec.trust import approve, fingerprint, trust_status

TIMEOUT = 20
USER_AGENT = "esc-ai-bridge-machine/1"


class RelayError(Exception):
    """The relay or push service refused or could not be reached."""


def _request(method: str, url: str, *, body: Any = None, form: dict[str, str] | None = None,
             headers: dict[str, str] | None = None) -> tuple[int, Any]:
    data = None
    all_headers = {"User-Agent": USER_AGENT, **(headers or {})}
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        all_headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        all_headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, method=method, headers=all_headers)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:  # noqa: S310 -- https URLs we build
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as error:
        raw = error.read()
        try:
            detail = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            detail = raw.decode("utf-8", "replace")[:300]
        return error.code, detail
    except (urllib.error.URLError, TimeoutError) as error:
        raise RelayError(f"could not reach {urllib.parse.urlsplit(url).netloc}: {error}") from None


def _fail(what: str, status: int, detail: Any) -> RelayError:
    message = detail.get("error", {}).get("message") if isinstance(detail, dict) else detail
    return RelayError(f"{what} failed ({status}): {message}")


# --- Firestore values ---------------------------------------------------------------------------------------------


def _decode(value: dict[str, Any]) -> Any:
    if "stringValue" in value:
        return value["stringValue"]
    if "timestampValue" in value:
        return value["timestampValue"]
    if "mapValue" in value:
        return {name: _decode(item) for name, item in (value["mapValue"].get("fields") or {}).items()}
    if "nullValue" in value:
        return None
    if "integerValue" in value:
        return int(value["integerValue"])
    if "booleanValue" in value:
        return value["booleanValue"]
    return None


def _fields(document: dict[str, Any]) -> dict[str, Any]:
    return {name: _decode(value) for name, value in (document.get("fields") or {}).items()}


@dataclass
class Relay:
    """One machine's session with the relay: its anonymous account, refreshed on demand."""

    settings: dict[str, str]
    refresh_token: str = ""
    machine_uid: str = ""
    _id_token: str = ""
    _expires_at: float = 0.0

    @property
    def _documents(self) -> str:
        return (f"https://firestore.googleapis.com/v1/projects/{self.settings['project_id']}"
                "/databases/(default)/documents")

    def sign_up(self) -> None:
        """A new anonymous account: this machine's identity on the relay, worth nothing until a phone pairs it."""
        status, body = _request(
            "POST", f"https://identitytoolkit.googleapis.com/v1/accounts:signUp?key={self.settings['api_key']}",
            body={"returnSecureToken": True},
        )
        if status != 200:
            raise _fail("anonymous sign-in (is Anonymous sign-in enabled on the relay project?)", status, body)
        self.machine_uid, self.refresh_token = body["localId"], body["refreshToken"]
        self._id_token, self._expires_at = body["idToken"], time.time() + int(body.get("expiresIn", 3600)) - 120

    def _token(self) -> str:
        if self._id_token and time.time() < self._expires_at:
            return self._id_token
        status, body = _request(
            "POST", f"https://securetoken.googleapis.com/v1/token?key={self.settings['api_key']}",
            form={"grant_type": "refresh_token", "refresh_token": self.refresh_token},
        )
        if status != 200:
            raise _fail("relay sign-in refresh", status, body)
        self.refresh_token, self.machine_uid = body["refresh_token"], body["user_id"]
        self._id_token, self._expires_at = body["id_token"], time.time() + int(body.get("expires_in", 3600)) - 120
        return self._id_token

    def _call(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        return _request(method, f"{self._documents}/{path}", body=body,
                        headers={"Authorization": f"Bearer {self._token()}"})

    def machine_document(self) -> dict[str, Any] | None:
        status, body = self._call("GET", f"machines/{self.machine_uid}")
        if status == 404:
            return None
        if status != 200:
            raise _fail("reading this machine's pairing", status, body)
        return _fields(body)

    def phone_records(self) -> list[tuple[str, str]]:
        status, body = self._call("GET", f"machines/{self.machine_uid}/phones?pageSize=50")
        if status == 404:
            return []
        if status != 200:
            raise _fail("reading phone records", status, body)
        records = []
        for document in (body or {}).get("documents", []):
            sealed = _fields(document).get("sealed")
            if isinstance(sealed, str):
                records.append((document["name"].rsplit("/", 1)[-1], sealed))
        return records

    def create_request(self, request_id: str, sealed: str, expires: datetime) -> None:
        name = f"{self._documents.removeprefix('https://firestore.googleapis.com/v1/')}/machines/{self.machine_uid}/requests/{request_id}"
        expires_text = expires.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        status, body = _request(
            "POST", f"{self._documents}:commit",
            body={"writes": [{
                "update": {"name": name, "fields": {
                    "sealed": {"stringValue": sealed}, "expiresAt": {"timestampValue": expires_text},
                }},
                "updateTransforms": [{"fieldPath": "createdAt", "setToServerValue": "REQUEST_TIME"}],
                "currentDocument": {"exists": False},
            }]},
            headers={"Authorization": f"Bearer {self._token()}"},
        )
        if status != 200:
            raise _fail("sending the request to the relay", status, body)

    def request_answer(self, request_id: str) -> tuple[bool, dict[str, Any] | None]:
        """(exists, answer or None)."""
        status, body = self._call("GET", f"machines/{self.machine_uid}/requests/{request_id}")
        if status == 404:
            return False, None
        if status != 200:
            raise _fail("reading the request", status, body)
        answer = _fields(body).get("answer")
        return True, answer if isinstance(answer, dict) else None

    def delete_request(self, request_id: str) -> None:
        status, body = self._call("DELETE", f"machines/{self.machine_uid}/requests/{request_id}")
        if status not in (200, 404):
            raise _fail("deleting the request", status, body)


def send_push(phone: bridge.Phone, site: str) -> str:
    """An empty Web Push to `phone`. Returns a short outcome for the operator; never raises."""
    headers = bridge.vapid_headers(phone, site, datetime.now(timezone.utc))
    if headers is None:
        return "notifications not enabled on this phone"
    try:
        status, _ = _request("POST", phone.subscription["endpoint"], headers=headers)
    except RelayError as error:
        return str(error)
    if status in (200, 201, 202):
        return "notified"
    if status in (404, 410):
        return "subscription expired: re-enable notifications on the phone"
    return f"push service answered {status}"


# --- flows --------------------------------------------------------------------------------------------------------


def start_pairing(registry_path: Path, name: str) -> tuple[bridge.MachineState, str, str]:
    """Sign in anonymously and make the pairing key. Returns the (unsaved) state, the pairing URL for the QR code
    and the check code to show."""
    settings = bridge.relay_settings(read_registry(registry_path))
    relay = Relay(settings)
    relay.sign_up()
    key = bridge.new_pairing_key()
    state = bridge.MachineState(relay.machine_uid, relay.refresh_token, key, name, settings)
    return state, bridge.pairing_url(settings["site"], relay.machine_uid, key, name), bridge.check_code(key)


def collect_phones(state: bridge.MachineState) -> tuple[bridge.MachineState, list[str]]:
    """Open every phone record with `K`; keep the ones that pass, report the ones that don't. Keeps each known
    phone's signature counter."""
    relay = Relay(state.relay, state.refresh_token, state.machine_uid)
    problems, phones = [], dict(state.phones)
    for phone_id, sealed in relay.phone_records():
        try:
            plaintext = bridge.open_sealed(state.key, bridge.phone_aad(state.machine_uid, phone_id), sealed)
            phone = bridge.parse_phone_record(state.machine_uid, phone_id, plaintext)
        except bridge.BridgeError as error:
            problems.append(f"phone {phone_id[:8]}…: {error}")
            continue
        known = phones.get(phone_id)
        phones[phone_id] = replace(phone, sign_count=known.sign_count) if known else phone
    return replace(state, phones=phones, refresh_token=relay.refresh_token), problems


def wait_for_pairing(state: bridge.MachineState, *, timeout: float = 600, interval: float = 3,
                     sleep: Callable[[float], None] = time.sleep) -> tuple[bridge.MachineState, list[str]]:
    """Poll until a phone has paired (its record opens with `K`) or `timeout` passes."""
    deadline = time.monotonic() + timeout
    problems: list[str] = []
    while time.monotonic() < deadline:
        state, problems = collect_phones(state)
        if state.paired:
            return state, problems
        sleep(interval)
    return state, problems


@dataclass(frozen=True)
class PhoneDecision:
    decision: str  # "approve" | "deny" | "expired" | "rejected"
    detail: str


def ask_phone_to_trust(
    registry_path: Path, repository_id: str, repository: Path, *, timeout: float | None = None,
    interval: float = 3, sleep: Callable[[float], None] = time.sleep, report: Callable[[str], None] = print,
) -> PhoneDecision:
    """Send the repository's unapproved command surface to the paired phones and wait for a signed answer. On a
    verified approval, records it exactly as `esc-exec trust` would -- and only if the repository still has the
    surface that was shown."""
    state = bridge.load_machine(registry_path)
    if state is None or not state.paired:
        raise RelayError("no phone is paired: run `esc-exec bridge pair` first")
    status, lines, surface = trust_status(registry_path, repository_id, repository)
    if status == "trusted":
        return PhoneDecision("approve", "already approved; nothing to ask")
    state, problems = collect_phones(state)  # pick up a newly enabled subscription
    for problem in problems:
        report(f"ignored {problem}")
    relay = Relay(state.relay, state.refresh_token, state.machine_uid)
    request_id = bridge.random_id()
    now = datetime.now(timezone.utc)
    plaintext, expires = bridge.repository_trust_request(
        state.machine_uid, request_id, repository=repository_id, state=status, lines=lines,
        fingerprint=fingerprint(surface), now=now,
    )
    relay.create_request(
        request_id, bridge.seal(state.key, bridge.request_aad(state.machine_uid, request_id), plaintext), expires,
    )
    for phone in state.phones.values():
        report(f"{phone.label or phone.phone_id[:8]}: {send_push(phone, state.relay['site'])}")
    deadline = time.monotonic() + (timeout if timeout is not None else (expires - now).total_seconds())
    try:
        while time.monotonic() < deadline:
            exists, answer = relay.request_answer(request_id)
            if not exists:
                return PhoneDecision("expired", "the request was removed before it was answered")
            if answer is not None:
                return _act_on(registry_path, state, relay, request_id, plaintext, answer,
                               repository_id, repository, surface)
            sleep(interval)
        return PhoneDecision("expired", "no answer before the request expired")
    finally:
        bridge.save_machine(registry_path, replace(state, refresh_token=relay.refresh_token))
        try:
            relay.delete_request(request_id)
        except RelayError as error:
            report(f"could not delete the request (it expires on its own): {error}")


def _act_on(registry_path: Path, state: bridge.MachineState, relay: Relay, request_id: str, plaintext: bytes,
            answer: dict[str, Any], repository_id: str, repository: Path, surface: dict[str, Any]) -> PhoneDecision:
    try:
        verified = bridge.verify_answer(
            answer, machine_uid=state.machine_uid, request_id=request_id, plaintext=plaintext, phones=state.phones,
        )
    except bridge.BridgeError as error:
        return PhoneDecision("rejected", f"an answer arrived but failed verification, so it was ignored: {error}")
    phone = state.phones[verified.phone_id]
    state.phones[verified.phone_id] = replace(phone, sign_count=verified.sign_count)
    bridge.save_machine(registry_path, replace(state, refresh_token=relay.refresh_token))
    who = phone.label or verified.phone_id[:8]
    if verified.decision == "deny":
        return PhoneDecision("deny", f"denied on {who}")
    approve(registry_path, repository_id, repository, surface)  # refuses if the repository changed meanwhile
    return PhoneDecision("approve", f"approved on {who}")
