"""Authlib OAuth2 client factory + profile fetcher for GitHub.

Kept in its own module so the plugin entrypoint (`plugin.py`)
stays small and the test suite can monkey-patch the HTTP layer
without touching the Blueprint code.
"""

from __future__ import annotations

from typing import Any

from authlib.integrations.flask_client import OAuth
from flask import Flask

from bragi.api import ExternalUser
from bragi.settings import settings

# Module-level OAuth instance: Authlib's Flask integration is happy
# to be a singleton, and we never need to re-register the client
# (the client_id / secret are pulled from `Settings` at
# `build_github_client` time).
_oauth = OAuth()
_REGISTERED = False


def init_oauth(app: Flask) -> None:
    """Bind Authlib to the admin app; without this it refuses to build a client."""
    _oauth.init_app(app)


def build_github_client() -> Any:
    """Return the Authlib OAuth client for GitHub.

    Registers the client on first call; subsequent calls reuse the
    same registration. Caller is responsible for ensuring
    `settings.github_client_id` / `_secret` are set; we don't
    raise here because the registration itself works fine with
    None, the failure surfaces at the actual /authorize call.
    """
    global _REGISTERED
    if not _REGISTERED:
        _oauth.register(
            name="github",
            client_id=settings.github_client_id,
            client_secret=settings.github_client_secret,
            access_token_url="https://github.com/login/oauth/access_token",
            authorize_url="https://github.com/login/oauth/authorize",
            api_base_url="https://api.github.com/",
            # No scope: the public profile has all we need. The timeout is in
            # seconds; without one a stalled GitHub would hold the worker.
            client_kwargs={"default_timeout": 5},
        )
        _REGISTERED = True
    return _oauth.github


def fetch_user_info(token: dict[str, Any]) -> ExternalUser:
    """Use the access token to fetch /user and return an `ExternalUser`.

    Raises `RequestException` or `ValueError` when GitHub does not
    answer with a profile.
    """
    client = build_github_client()
    profile_resp = client.get("user", token=token)
    profile_resp.raise_for_status()
    profile = profile_resp.json()
    if not isinstance(profile, dict) or "id" not in profile:
        raise ValueError("GitHub did not return a user profile")
    return ExternalUser(
        provider="github",
        provider_user_id=str(profile["id"]),
        provider_username=profile.get("login") or "",
        email=profile.get("email"),
        avatar_url=profile.get("avatar_url"),
        raw=profile,
    )
