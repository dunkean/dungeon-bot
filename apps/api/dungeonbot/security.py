import hashlib
import secrets
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic

from argon2 import PasswordHasher
from fastapi import HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .config import Settings
from .models import AuthSession, Person, User, now

password_hasher = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=2)
DUMMY_HASH = password_hasher.hash("unusable-dummy-password")


def digest(value: str | bytes):
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def aware(value: datetime):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def secret():
    return secrets.token_urlsafe(32)


@dataclass
class Principal:
    auth: AuthSession
    person: Person
    user: User | None

    @property
    def user_id(self):
        return self.user.id if self.user else None


async def authenticate(request: Request, db: AsyncSession, optional=False):
    token = request.cookies.get("db_session", "")
    auth = (
        await db.scalar(select(AuthSession).where(AuthSession.token_hash == digest(token))) if token else None
    )
    if auth is None or aware(auth.expires_at) <= now():
        if optional:
            return None
        raise HTTPException(401, "Connexion requise")
    person = await db.get(Person, auth.person_id)
    user = await db.get(User, auth.user_id) if auth.user_id else None
    if person is None or (user and not user.is_active):
        raise HTTPException(401, "Compte indisponible")
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        csrf = request.headers.get("x-csrf-token", "")
        if not csrf or not secrets.compare_digest(digest(csrf), auth.csrf_hash):
            raise HTTPException(403, "Jeton CSRF invalide")
    return Principal(auth, person, user)


async def create_auth(db: AsyncSession, response: Response, config: Settings, person: Person, user=None,
                      hours: int | None = None):
    token, csrf = secret(), secret()
    hours = hours or (config.session_ttl_hours if user else config.guest_ttl_hours)
    auth = AuthSession(
        token_hash=digest(token),
        csrf_hash=digest(csrf),
        person_id=person.id,
        user_id=user.id if user else None,
        expires_at=now() + timedelta(hours=hours),
    )
    db.add(auth)
    response.set_cookie(
        "db_session",
        token,
        httponly=True,
        secure=config.cookie_secure,
        samesite="strict",
        max_age=hours * 3600,
        path="/",
    )
    response.set_cookie(
        "db_csrf",
        csrf,
        httponly=False,
        secure=config.cookie_secure,
        samesite="strict",
        max_age=hours * 3600,
        path="/",
    )
    return auth


class RateLimiter:
    """Bounded single-process limiter. Deploy exactly one API process or use a shared gateway limit."""

    def __init__(self):
        self.buckets: dict[str, deque[float]] = defaultdict(deque)

    def check(self, key: str, limit=10, window=60):
        current = monotonic()
        if len(self.buckets) > 10000:
            self.buckets = defaultdict(
                deque, {k: v for k, v in self.buckets.items() if v and v[-1] > current - 3600}
            )
        bucket = self.buckets[key]
        while bucket and bucket[0] <= current - window:
            bucket.popleft()
        if len(bucket) >= limit:
            raise HTTPException(
                429, "Trop de tentatives. Réessayez plus tard.", headers={"Retry-After": str(window)}
            )
        bucket.append(current)
