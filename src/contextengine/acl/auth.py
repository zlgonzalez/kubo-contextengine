"""Verified OIDC / JWT authentication and principal extraction (FR-046, FR-058)."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

import jwt
from jwt import InvalidTokenError, PyJWKClient, PyJWKClientError

from contextengine.config import Settings

logger = logging.getLogger("contextengine.acl.auth")

_UNSAFE_PRINCIPAL_RE = re.compile(r"[,\r\n\x00]")


class AuthError(Exception):
    """Raised when an end-user Bearer JWT is missing, malformed, expired, or invalid."""


@dataclass(frozen=True)
class VerifiedPrincipal:
    user_id: str
    email: str | None
    principals: tuple[str, ...]


class OIDCVerifier:
    """Validates end-user Bearer JWTs against the organization's OIDC JWKS (or local test key)."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        public_key: Any = None,
        algorithms: list[str] | None = None,
        principal_resolver: Any = None,
    ) -> None:
        self.settings = settings or Settings()
        self._public_key = public_key
        self._algorithms = algorithms or ["RS256", "ES256"]
        self._jwks_client = (
            PyJWKClient(self.settings.oidc_jwks_url, timeout=5)
            if (public_key is None and self.settings.oidc_jwks_url)
            else None
        )
        self._principal_resolver = principal_resolver

    def verify_bearer_header(self, authorization: str | None) -> VerifiedPrincipal:
        if not authorization or not authorization.lower().startswith("bearer "):
            raise AuthError("Missing or malformed Authorization Bearer token")
        token = authorization.split(" ", 1)[1].strip()
        if not token:
            raise AuthError("Empty Bearer token")
        return self.verify_token(token)

    def _get_signing_key(self, token: str) -> Any:
        if self._public_key is not None:
            return self._public_key
        if self._jwks_client is not None:
            try:
                return self._jwks_client.get_signing_key_from_jwt(token).key
            except (PyJWKClientError, InvalidTokenError, Exception) as exc:
                logger.warning("JWKS signing key lookup failed: %s", type(exc).__name__)
                raise AuthError("Unable to verify token signature") from exc
        raise AuthError("OIDC verifier is not configured with JWKS URL or public key")

    @staticmethod
    def _sanitize_principal(value: str) -> str:
        norm = value.strip().lower()
        if not norm or _UNSAFE_PRINCIPAL_RE.search(norm):
            raise AuthError("Invalid principal claim format")
        return norm

    def verify_token(self, token: str) -> VerifiedPrincipal:
        key = self._get_signing_key(token)
        issuer = self.settings.oidc_issuer or None
        audience = self.settings.oidc_audience or None

        if self.settings.env.lower() != "dev" and self._public_key is None:
            if not issuer or not audience:
                raise AuthError("OIDC_ISSUER and OIDC_AUDIENCE must be configured in production")

        required_claims = ["exp", "sub"]
        if issuer:
            required_claims.append("iss")
        if audience:
            required_claims.append("aud")

        try:
            claims = jwt.decode(
                token,
                key=key,
                algorithms=self._algorithms,
                audience=audience,
                issuer=issuer,
                options={
                    "require": required_claims,
                    "verify_aud": bool(audience),
                    "verify_iss": bool(issuer),
                },
            )
        except InvalidTokenError as exc:
            logger.info("JWT validation failed: %s", type(exc).__name__)
            raise AuthError("Invalid or expired authentication token") from exc

        sub = str(claims.get("sub") or "").strip().lower()
        if not sub:
            raise AuthError("Token missing subject claim")

        raw_email = claims.get("email")
        email_verified = claims.get("email_verified")
        email: str | None = None
        if isinstance(raw_email, str) and raw_email.strip():
            if not self.settings.oidc_require_email_verified or email_verified is True:
                email = self._sanitize_principal(raw_email)

        principals: set[str] = {"public", self._sanitize_principal(f"user:{sub}")}
        if email:
            principals.add(self._sanitize_principal(f"user:{email}"))
            if "@" in email:
                domain = email.split("@", 1)[1]
                allowed = {d.strip().lower() for d in self.settings.oidc_allowed_domains if d.strip()}
                if domain in allowed or (not allowed and self.settings.env.lower() == "dev"):
                    principals.add(self._sanitize_principal(f"domain:{domain}"))

        raw_groups = claims.get("groups")
        if isinstance(raw_groups, list):
            for grp in raw_groups:
                if isinstance(grp, str) and grp.strip():
                    norm_grp = self._sanitize_principal(grp)
                    principals.add(norm_grp if norm_grp.startswith("group:") else f"group:{norm_grp}")

        if self._principal_resolver is not None:
            try:
                resolved_extra = self._principal_resolver(sub, email)
            except TypeError:
                resolved_extra = self._principal_resolver(email or sub)
            if resolved_extra:
                for p in resolved_extra:
                    principals.add(self._sanitize_principal(str(p)))

        return VerifiedPrincipal(
            user_id=email or sub,
            email=email,
            principals=tuple(sorted(principals)),
        )
