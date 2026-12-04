"""Cognito JWT auth (same user pool as the rest of the platform). Disabled when COGNITO_USER_POOL_ID is empty."""
from __future__ import annotations

import functools

import jwt
from fastapi import Header, HTTPException

from . import config

LOCAL_USER = "local"


@functools.lru_cache(maxsize=1)
def _jwks() -> jwt.PyJWKClient:
    url = (f"https://cognito-idp.{config.COGNITO_REGION}.amazonaws.com/"
           f"{config.COGNITO_USER_POOL_ID}/.well-known/jwks.json")
    return jwt.PyJWKClient(url, cache_keys=True)


def verify_token(token: str) -> str:
    """Returns the user id (sub). Accepts Cognito id or access tokens issued for our app client."""
    issuer = f"https://cognito-idp.{config.COGNITO_REGION}.amazonaws.com/{config.COGNITO_USER_POOL_ID}"
    try:
        key = _jwks().get_signing_key_from_jwt(token).key
        claims = jwt.decode(token, key, algorithms=["RS256"], issuer=issuer,
                            options={"verify_aud": False})
    except jwt.PyJWTError as exc:
        raise HTTPException(401, f"invalid token: {exc}") from exc
    client = claims.get("aud") if claims.get("token_use") == "id" else claims.get("client_id")
    if config.COGNITO_APP_CLIENT_ID and client != config.COGNITO_APP_CLIENT_ID:
        raise HTTPException(401, "token issued for another client")
    _authorize(claims)
    return claims["sub"]


def _authorize(claims: dict) -> None:
    """Optional allow-list: membership in OSM_ALLOWED_GROUPS (Cognito groups) or an email in OSM_ALLOWED_EMAILS."""
    groups, emails = config.ALLOWED_GROUPS, config.ALLOWED_EMAILS
    if not groups and not emails:
        return
    if groups & set(claims.get("cognito:groups") or []):
        return
    if emails and str(claims.get("email", "")).lower() in emails:
        return
    raise HTTPException(403, "you do not have access to the OpenStudio module")


def current_user(authorization: str = Header(default="")) -> str:
    if not config.COGNITO_USER_POOL_ID:
        return LOCAL_USER
    if not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "missing bearer token")
    return verify_token(authorization[7:].strip())
