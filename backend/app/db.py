"""SQLite database setup and small query helpers."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Iterator

from sqlmodel import Session as SQLSession, SQLModel, create_engine, select

from .config import settings
from .models import AuthSession, Device, PairingKey, User, utcnow
from .security import hash_password, new_session_token


settings.ensure_dirs()
engine = create_engine(
    settings.db_url,
    connect_args={"check_same_thread": False} if settings.db_url.startswith("sqlite") else {},
)


def init_db() -> None:
    SQLModel.metadata.create_all(engine)
    with db_session() as db:
        user = db.exec(select(User).where(User.username == settings.seed_user)).first()
        if user is None:
            db.add(
                User(
                    username=settings.seed_user,
                    password_hash=hash_password(settings.seed_password),
                )
            )
            db.commit()


@contextmanager
def db_session() -> Iterator[SQLSession]:
    with SQLSession(engine) as session:
        yield session


def get_user(db: SQLSession, username: str) -> User | None:
    return db.exec(select(User).where(User.username == username)).first()


def get_or_seed_user(db: SQLSession) -> User:
    user = db.exec(select(User).where(User.username == settings.seed_user)).first()
    if user is None:
        user = User(
            username=settings.seed_user,
            password_hash=hash_password(settings.seed_password),
        )
        db.add(user)
        db.commit()
        db.refresh(user)
    return user


def create_auth_session(db: SQLSession, user: User, app_sn: str = "") -> AuthSession:
    session = AuthSession(
        token=new_session_token(),
        user_id=user.id or 0,
        app_sn=app_sn,
        expires_at=utcnow() + timedelta(seconds=settings.session_ttl_seconds),
    )
    db.add(session)
    db.commit()
    db.refresh(session)
    return session


def resolve_session(db: SQLSession, token: str) -> AuthSession | None:
    session = db.get(AuthSession, token)
    if session is None:
        return None
    expires = session.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if expires < utcnow():
        return None
    return session


def get_device_by_sn(db: SQLSession, sn: str) -> Device | None:
    return db.exec(select(Device).where(Device.sn == sn)).first()


def get_device_by_udid(db: SQLSession, udid: str) -> Device | None:
    return db.exec(select(Device).where(Device.udid == udid)).first()


def ensure_device(
    db: SQLSession,
    *,
    user_id: int,
    sn: str,
    udid: str = "",
    name: str = "Camera",
    timezone_name: str | None = None,
) -> Device:
    device = get_device_by_sn(db, sn) or (get_device_by_udid(db, udid) if udid else None)
    if device is None:
        device = Device(
            user_id=user_id,
            sn=sn,
            udid=udid or sn,
            name=name,
            timezone=timezone_name or settings.timezone,
            endpoint=settings.oss_endpoint,
            bucket=settings.oss_bucket,
            oss_from_id=settings.oss_from_id,
            state=1,
            last_seen=utcnow(),
        )
        db.add(device)
        db.commit()
        db.refresh(device)
        return device

    device.user_id = user_id
    if udid:
        device.udid = udid
    if name and name != "Camera":
        device.name = name
    if timezone_name:
        device.timezone = timezone_name
    device.state = 1
    device.last_seen = utcnow()
    device.updated_at = utcnow()
    db.add(device)
    db.commit()
    db.refresh(device)
    return device


def consume_pairing_key(db: SQLSession, key: str) -> PairingKey | None:
    pairing = db.get(PairingKey, key)
    if pairing is None:
        return None
    expires = pairing.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if expires < utcnow():
        return None
    return pairing
