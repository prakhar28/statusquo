"""Who is asking. The only place a person id comes from.

The browser signs in with Firebase Auth (email + password) and sends the Firebase ID
token as `Authorization: Bearer <token>`. The API verifies the token with firebase-admin
and reads the `person` custom claim, which only the server can set (seed_users below).
Nothing in a request body, query string or model output can choose the viewer.

Locally the token comes from the Firebase Auth emulator. Its tokens are unsigned, which
is why settings.check() only allows the emulator with a demo- project id.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Protocol

from .settings import ApiSettings

EMAIL_DOMAIN = "kestrel.test"   # .test is reserved (RFC 2606): these addresses can't receive mail


class AuthError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


@dataclass(frozen=True)
class Principal:
    person: str
    uid: str
    email: str | None


class Verifier(Protocol):
    def __call__(self, token: str) -> Principal: ...


def demo_users(world: dict) -> list[dict]:
    """One Firebase user per synthetic person. uid = person id, so the emulator's user list
    reads like world.json."""
    return [{"uid": p["id"], "email": f"{p['id']}@{EMAIL_DOMAIN}", "display_name": p["name"],
             "person": p["id"], "role": p["role"], "team": p.get("team")} for p in world["people"]]


def _app(settings: ApiSettings):
    import firebase_admin

    if settings.emulator_host:
        os.environ["FIREBASE_AUTH_EMULATOR_HOST"] = settings.emulator_host
    name = f"statusquo-{settings.firebase_project}"
    try:
        return firebase_admin.get_app(name)
    except ValueError:
        opts = {"projectId": settings.firebase_project}
        if settings.emulator_host:  # the emulator needs no credentials; don't look for ADC
            from firebase_admin import credentials
            from google.auth.credentials import AnonymousCredentials

            class _Anon(credentials.Base):
                def get_credential(self):
                    return AnonymousCredentials()
            return firebase_admin.initialize_app(_Anon(), opts, name=name)
        return firebase_admin.initialize_app(options=opts, name=name)


class FirebaseVerifier:
    def __init__(self, settings: ApiSettings, people: set[str]):
        self.settings, self.people = settings, people
        self.app = _app(settings)

    def __call__(self, token: str) -> Principal:
        from firebase_admin import auth

        try:
            claims = auth.verify_id_token(token, app=self.app, clock_skew_seconds=10)
        except Exception as e:  # expired, wrong project, malformed, revoked...
            raise AuthError(401, f"invalid sign-in token ({type(e).__name__})") from None
        person = claims.get("person")
        if not person or person not in self.people:
            raise AuthError(403, "this account isn't linked to anyone at Kestrel")
        return Principal(person=person, uid=claims["uid"], email=claims.get("email"))


def seed_users(settings: ApiSettings, world: dict) -> dict:
    """Create the demo users in the Auth emulator if they're missing, and (re)set their
    password and `person` claim. Idempotent. Emulator only."""
    if not settings.emulator_host:
        raise RuntimeError("seed_users only runs against the Auth emulator")
    from firebase_admin import auth

    app = _app(settings)
    created = updated = 0
    for u in demo_users(world):
        try:
            auth.get_user(u["uid"], app=app)
            auth.update_user(u["uid"], email=u["email"], password=settings.demo_password,
                             display_name=u["display_name"], email_verified=True, app=app)
            updated += 1
        except auth.UserNotFoundError:
            auth.create_user(uid=u["uid"], email=u["email"], password=settings.demo_password,
                             display_name=u["display_name"], email_verified=True, app=app)
            created += 1
        auth.set_custom_user_claims(u["uid"], {"person": u["person"]}, app=app)
    return {"created": created, "updated": updated}
