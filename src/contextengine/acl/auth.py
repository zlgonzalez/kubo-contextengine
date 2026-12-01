"""OIDC / JWT verified end-user authentication and principal resolution (FR-058)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import jwt
from jwt import PyJWKClient

from contextengine.config import Settings


class AuthError(PermissionError):
    """Raised when a query request has a missing, expired, or invalid user credential."""

    def __init__(self, message: str, code: str = "FORBIDDEN") -> None:
        super().__init__(message)
        self.code = code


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
            PyJWKClient(self.settings.oidc_jwks_url)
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

    def verify_token(self, token: str) -> VerifiedPrincipal:
        if self._public_key is None and self._jwks_client is None:
            raise AuthError("OIDC verifier is not configured with JWKS or public key")
        try:
            if self._public_key is not None:
                key = self._public_key
            else:
                assert self._jwks_client is not None
                key = self._jwks_client.get_signing_key_from_jwt(token).key
            decode_kwargs: dict[str, Any] = {
                "algorithms": self._algorithms,
                "options": {"require": ["exp", "sub"]},
            }
            if self.settings.oidc_issuer:
                decode_kwargs["issuer"] = self.settings.oidc_issuer
            if self.settings.oidc_audience:
                decode_kwargs["audience"] = self.settings.oidc_audience
            claims = jwt.decode(token, key, **decode_kwargs)
        except jwt.ExpiredSignatureError as exc:
            raise AuthError("User credential has expired") from exc
        except jwt.InvalidTokenError as exc:
            raise AuthError(f"Invalid user credential: {exc}") from exc

        sub = str(claims["sub"])
        email = claims.get("email")
        principals: set[str] = {"public", f"user:{sub}"}
        if email:
            principals.add(f"user:{email.lower()}")
            if "@" in email:
                principals.add(f"domain:{email.split('@', 1)[1].lower()}")
        for group in claims.get("groups", []) or []:
            principals.add(f"group:{group}")
        if self._principal_resolver is not None:
            principals.update(self._principal_resolver(sub, email))
        return VerifiedPrincipal(
            user_id=email or sub,
            email=email,
            principals=tuple(sorted(principals)),
        )
