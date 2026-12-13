"""Session, QR pairing, and WebAuthn passkey routes."""

from __future__ import annotations

import base64
import io
import json
import secrets
import time

import qrcode
import qrcode.image.svg
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_registration_response,
)
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from plexcast.auth import AuthManager
from plexcast.config import Settings, logger


def make_auth_router(cfg: Settings, auth: AuthManager) -> APIRouter:
    router = APIRouter()

    @router.get("/car/api/session")
    async def api_session(request: Request, token: str = "") -> JSONResponse:
        host = request.client.host if request.client else ""
        return JSONResponse({"unlocked": auth.has_valid_session(request.cookies, request.headers, host, token)})

    @router.post("/car/api/pair/new")
    async def pair_new() -> JSONResponse:
        pid, ttl = auth.new_pair()
        return JSONResponse({"pair_id": pid, "expires_in": ttl})

    @router.get("/car/api/pair/qr/{pair_id}")
    async def pair_qr(pair_id: str) -> Response:
        ch = auth.pair_challenges.get(pair_id)
        if not ch or ch["expires"] < time.time():
            raise HTTPException(status_code=404, detail="QR expired")
        payload = f"{cfg.rp_origin}/car/remote?pair={pair_id}:{ch['code']}"
        buf = io.BytesIO()
        qrcode.make(payload, image_factory=qrcode.image.svg.SvgPathImage, box_size=12, border=2).save(buf)
        return Response(content=buf.getvalue(), media_type="image/svg+xml", headers={"Cache-Control": "no-store"})

    @router.get("/car/api/pair/status/{pair_id}")
    async def pair_status(pair_id: str) -> JSONResponse:
        ch = auth.pair_challenges.get(pair_id)
        if not ch or ch["expires"] < time.time():
            return JSONResponse({"approved": False, "expired": True})
        if ch["approved"] and not ch["claimed"]:
            ch["claimed"] = True
            tok = secrets.token_urlsafe(32)
            auth.active_sessions[tok] = time.time() + cfg.session_ttl_s
            resp = JSONResponse({"approved": True, "expired": False})
            resp.set_cookie("car_session", tok, httponly=True, secure=True, samesite="lax", max_age=int(cfg.session_ttl_s))
            return resp
        return JSONResponse({"approved": False, "expired": False})

    @router.post("/car/api/pair/approve", dependencies=[Depends(auth.require_lan)])
    async def pair_approve(request: Request) -> JSONResponse:
        body = await request.json()
        used_pk = auth.verify_assertion(body.get("assertion", ""), body.get("challenge_id", ""))
        pid, pcode = auth.parse_pair_token(body.get("pair", ""))
        ch = auth.pair_challenges.get(pid)
        if not ch or ch["expires"] < time.time():
            raise HTTPException(status_code=404, detail="QR code expired — refresh Tesla screen")
        if not secrets.compare_digest(ch["code"], pcode):
            raise HTTPException(status_code=403, detail="Invalid QR code")
        ch["approved"] = True
        logger.info("Approved PlexCast session via QR (passkey=%s)", used_pk)
        return JSONResponse({"approved": True, "message": "Tesla unlocked!"})

    @router.get("/car/api/passkey/status", dependencies=[Depends(auth.require_session)])
    async def passkey_status() -> JSONResponse:
        creds = auth.load_passkeys()
        return JSONResponse({"registered": bool(creds), "count": len(creds)})

    @router.post("/car/api/passkey/register/options", dependencies=[Depends(auth.require_lan)])
    async def passkey_register_options() -> JSONResponse:
        opts = generate_registration_options(
            rp_id=cfg.rp_id,
            rp_name="PlexCast",
            user_id=f"{cfg.passkey_user}-plexcast".encode(),
            user_name=cfg.passkey_user,
            user_display_name=cfg.passkey_user.title(),
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.PREFERRED,
                user_verification=UserVerificationRequirement.REQUIRED,
            ),
        )
        cid = auth.store_webauthn_challenge("reg", opts.challenge)
        data = json.loads(options_to_json(opts))
        data["challenge_id"] = cid
        return JSONResponse(data)

    @router.post("/car/api/passkey/register/verify", dependencies=[Depends(auth.require_lan)])
    async def passkey_register_verify(request: Request) -> JSONResponse:
        body = await request.json()
        cid = body.pop("challenge_id", "") if isinstance(body, dict) else ""
        challenge = auth.pop_webauthn_challenge("reg", cid)
        if not challenge:
            raise HTTPException(status_code=400, detail="Missing registration challenge")
        ver = verify_registration_response(
            credential=body,
            expected_challenge=challenge,
            expected_origin=cfg.rp_origin,
            expected_rp_id=cfg.rp_id,
            require_user_verification=True,
        )
        creds = auth.load_passkeys()
        creds.append({
            "credential_id": base64.urlsafe_b64encode(ver.credential_id).decode("ascii"),
            "public_key": base64.urlsafe_b64encode(ver.credential_public_key).decode("ascii"),
            "sign_count": ver.sign_count,
        })
        auth.save_passkeys(creds)
        return JSONResponse({"registered": True, "count": len(creds)})

    @router.post("/car/api/passkey/auth/options", dependencies=[Depends(auth.require_lan)])
    async def passkey_auth_options() -> JSONResponse:
        creds = auth.load_passkeys()
        if not creds:
            return JSONResponse({"required": False})
        opts = generate_authentication_options(
            rp_id=cfg.rp_id,
            allow_credentials=[PublicKeyCredentialDescriptor(id=base64.urlsafe_b64decode(c["credential_id"])) for c in creds],
            user_verification=UserVerificationRequirement.REQUIRED,
        )
        cid = auth.store_webauthn_challenge("auth", opts.challenge)
        data = json.loads(options_to_json(opts))
        data["required"] = True
        data["challenge_id"] = cid
        return JSONResponse(data)

    return router
