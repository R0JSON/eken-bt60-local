"""SQLModel tables for the local AIWIT backend."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Column, Text
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class User(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    username: str = Field(index=True, unique=True)
    password_hash: str
    created_at: datetime = Field(default_factory=utcnow)


class AuthSession(SQLModel, table=True):
    token: str = Field(primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    app_sn: str = Field(default="", index=True)
    created_at: datetime = Field(default_factory=utcnow)
    expires_at: datetime


class PairingKey(SQLModel, table=True):
    key: str = Field(primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    app_sn: str = Field(default="")
    device_name: str = Field(default="Camera")
    timezone: str = Field(default="Europe/Warsaw")
    lat: str = Field(default="0")
    lng: str = Field(default="0")
    created_at: datetime = Field(default_factory=utcnow)
    expires_at: datetime
    used: bool = Field(default=False)
    device_id: int | None = Field(default=None, foreign_key="device.id")


class Device(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    sn: str = Field(index=True, unique=True)
    udid: str = Field(default="", index=True)
    name: str = Field(default="Camera")
    model: str = Field(default="EKEN-DB-BT60PLUS")
    oem: str = Field(default="EKEN")
    mac: str = Field(default="")
    firmware_ver: str = Field(default="")
    battery_level: int = Field(default=0)
    state: int = Field(default=0)
    timezone: str = Field(default="Europe/Warsaw")
    cloud_service: int = Field(default=0)
    oss_from_id: int = Field(default=9)
    endpoint: str = Field(default="http://oss-eu-central-1.aliyuncs.com")
    bucket: str = Field(default="de1-aiwit")
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    last_seen: datetime | None = Field(default=None)


class Recording(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    device_id: int = Field(foreign_key="device.id", index=True)
    file_name: str = Field(index=True)
    bucket: str = Field(default="de1-aiwit")
    endpoint: str = Field(default="http://oss-eu-central-1.aliyuncs.com")
    oss_from_id: int = Field(default=9)
    length: int = Field(default=0)
    duration: int = Field(default=0)
    type: str = Field(default="PIR")
    pk: str = Field(default="")
    time: str = Field(default="")
    created_at: datetime = Field(default_factory=utcnow)


class Event(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    device_id: int = Field(foreign_key="device.id", index=True)
    event: str = Field(default="PIR")
    file_name: str = Field(default="")
    body: str = Field(default="", sa_column=Column(Text, default=""))
    created_at: datetime = Field(default_factory=utcnow)
