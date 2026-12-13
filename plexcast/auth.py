"""LAN/WireGuard trust boundary, QR pairing challenges, session cookies, and WebAuthn Passkeys."""

from __future__ import annotations

import base64
import json
import os
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

from fastapi import HTTPException, Request
from webauthn import verify_authentication_response

from plexcast.config import Settings, logger


class AuthManager:
    """Handles LAN/WireGuard checks, QR pairing challenges, session cookies, and WebAuthn Passkeys."""

    def __init__(self, settings: Settings) -> None:
        self.cfg = settings
        self.pair_challenges: dict[str, dict[str, Any]] = {}
        self.active_sessions: dict[str, float] = {}
        self.webauthn_challenges: dict[str, tuple[bytes, float]] = {}

    def is_lan_ip(self, ip: str) -> bool:
        return bool(ip) and ip.startswith(self.cfg.lan_prefixes)

    def client_ip(self, headers: Any, client_host: str = "") -> str:
        # Only honor X-Forwarded-For when the direct TCP peer is a trusted reverse proxy,
        # walking right-to-left to the first non-proxy hop so clients cannot spoof 127.0.0.1.
        if client_host in self.cfg.trusted_proxies:
            xff = headers.get("x-forwarded-for", "")
            if xff:
                hops = [h.strip() for h in xff.split(",") if h.strip()]
                for hop in reversed(hops):
                    if hop not in self.cfg.trusted_proxies:
                        return hop
                if hops:
                    return hops[-1]
        return client_host

    def is_lan(self, request: Request) -> bool:
        ip = self.client_ip(request.headers, request.client.host if request.client else "")
        return self.is_lan_ip(ip)

    def has_valid_session(self, cookies: Any, headers: Any, client_host: str = "", token_param: str = "") -> bool:
        now = time.time()
        for k in [k for k, exp in self.active_sessions.items() if exp < now]:
            self.active_sessions.pop(k, None)
        sess = cookies.get("car_session", "")
        if sess and self.active_sessions.get(sess, 0) > now:
            return True
        tok = self.cfg.player_token
        if tok and tok in (token_param, headers.get("x-car-token", ""), cookies.get("car_token", "")):
            return True
        return self.is_lan_ip(self.client_ip(headers, client_host))

    def require_session(self, request: Request, token: str = "") -> None:
        host = request.client.host if request.client else ""
        if not self.has_valid_session(request.cookies, request.headers, host, token):
            raise HTTPException(status_code=401, detail="Unauthorized — scan QR to unlock")

    def require_lan(self, request: Request) -> None:
        if not self.is_lan(request):
            raise HTTPException(status_code=403, detail="Action requires LAN/WireGuard")

    def load_passkeys(self) -> list[dict[str, Any]]:
        if self.cfg.passkeys_file.exists():
            try:
                return json.loads(self.cfg.passkeys_file.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.warning("Failed to load passkeys from %s: %s", self.cfg.passkeys_file, exc)
                return []
        return []

    def save_passkeys(self, creds: list[dict[str, Any]]) -> None:
        self.cfg.passkeys_file.parent.mkdir(parents=True, exist_ok=True)
        self.cfg.passkeys_file.write_text(json.dumps(creds, indent=2), encoding="utf-8")
        os.chmod(self.cfg.passkeys_file, 0o600)

    def new_pair(self) -> tuple[str, int]:
        now = time.time()
        for k in [k for k, v in self.pair_challenges.items() if v["expires"] < now]:
            self.pair_challenges.pop(k, None)
        pid = secrets.token_urlsafe(12)
        self.pair_challenges[pid] = {
            "code": secrets.token_urlsafe(16),
            "expires": now + self.cfg.pair_ttl_s,
            "approved": False,
            "claimed": False,
        }
        return pid, int(self.cfg.pair_ttl_s)

    def store_webauthn_challenge(self, kind: str, challenge: bytes, ttl_s: float = 60.0) -> str:
        now = time.time()
        for k in [k for k, (_, exp) in self.webauthn_challenges.items() if exp < now]:
            self.webauthn_challenges.pop(k, None)
        cid = f"{kind}:{secrets.token_urlsafe(12)}"
        self.webauthn_challenges[cid] = (challenge, now + ttl_s)
        return cid

    def pop_webauthn_challenge(self, kind: str, challenge_id: str = "") -> bytes | None:
        now = time.time()
        for k in [k for k, (_, exp) in self.webauthn_challenges.items() if exp < now]:
            self.webauthn_challenges.pop(k, None)
        if challenge_id and challenge_id.startswith(f"{kind}:"):
            entry = self.webauthn_challenges.pop(challenge_id, None)
            return entry[0] if entry else None
        # Fallback to most recent unexpired challenge of this kind
        matching = [k for k in self.webauthn_challenges if k.startswith(f"{kind}:")]
        if not matching:
            return None
        return self.webauthn_challenges.pop(matching[-1])[0]

    def verify_assertion(self, assertion: str, challenge_id: str = "") -> bool:
        creds = self.load_passkeys()
        if not creds:
            return False
        challenge = self.pop_webauthn_challenge("auth", challenge_id)
        if not assertion or not challenge:
            raise HTTPException(status_code=401, detail="Face ID Passkey assertion required")
        ass_obj = json.loads(assertion)
        raw_id = (ass_obj.get("rawId") or ass_obj.get("id", "")).rstrip("=")
        matched = next((c for c in creds if c["credential_id"].rstrip("=") == raw_id), None)
        if not matched:
            raise HTTPException(status_code=401, detail="Unknown Passkey")
        ver = verify_authentication_response(
            credential=ass_obj,
            expected_challenge=challenge,
            expected_origin=self.cfg.rp_origin,
            expected_rp_id=self.cfg.rp_id,
            credential_public_key=base64.urlsafe_b64decode(matched["public_key"]),
            credential_current_sign_count=int(matched.get("sign_count", 0)),
            require_user_verification=True,
        )
        matched["sign_count"] = ver.new_sign_count
        self.save_passkeys(creds)
        return True

    @staticmethod
    def parse_pair_token(text: str) -> tuple[str, str]:
        line = (text or "").strip().splitlines()[0] if text else ""
        if "pair=" in line:
            line = (parse_qs(urlparse(line).query).get("pair") or [""])[0]
        parts = line.split(":", 1)
        if len(parts) != 2 or not all(parts):
            raise HTTPException(status_code=400, detail="Malformed pairing payload")
        return parts[0], parts[1]
