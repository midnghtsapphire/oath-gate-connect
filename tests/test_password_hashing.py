"""Regression tests for password hashing and legacy bcrypt compatibility."""
import json
import os

os.environ.setdefault("DATABASE_URL", "sqlite:///./test-ordainchurch.db")
os.environ.setdefault("JWT_SECRET", "ci-test-secret-not-for-production")
os.environ.setdefault("APP_URL", "http://localhost:8001")

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from server.database import Base, get_db
from server.main import app
from server.models import User
from server.routes import auth

# Synthetic passwords and hashes generated with passlib 1.7.4 and bcrypt 4.0.1.
# The last case splits a two-byte character at the old 72-byte boundary.
LEGACY_HASHES = [
    ("legacy-password", "$2b$12$ALQLC9FQq8wC/8gVb5bFuu9dUgzRI3WVyKBLvsweOe8x.DPml8fP."),
    ("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaasuffix", "$2b$12$wklW9ySccVBoAys.buBnbOa/FSJxQoAPr.2FJ/AfxuLS20o2dfhVi"),
    ("🔐🔐🔐🔐🔐🔐🔐🔐🔐🔐🔐🔐🔐🔐🔐🔐🔐🔐🔐", "$2b$12$ZLpbqATOjySLLFjb7kTcjenZl8W6sHneUQN32TIjxQSoFGCHL.Pzy"),
    ("aéééééééééééééééééééééééééééééééééééé", "$2b$12$M3oWzLwkU7lh.VQfSi/RyuJ8YlNQ/PLCwPsSjtjTjbRofy7iVt5xi"),
]

LONG_PASSWORDS = [
    "a" * 73,
    "a" * 200,
    "é" * 37,
    "🔐" * 19,
    "a" + "é" * 36,
]


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()

    def override_get_db():
        yield session

    app.dependency_overrides[get_db] = override_get_db
    try:
        yield session
    finally:
        app.dependency_overrides.pop(get_db, None)
        session.close()
        engine.dispose()


@pytest.fixture
def client(db: Session):
    # Don't start the app lifespan, which initializes the shared database.
    c = TestClient(app)
    yield c
    c.close()


def post_json(client: TestClient, path: str, payload: dict) -> Response:
    return client.post(
        path,
        content=json.dumps(payload),
        headers={"Content-Type": "application/json"},
    )


def register(client: TestClient, password: str) -> Response:
    return post_json(
        client,
        "/api/auth/register",
        {"email": "user@example.com", "password": password, "full_name": "Test User"},
    )


def login(client: TestClient, password: str) -> Response:
    return post_json(
        client,
        "/api/auth/login",
        {"email": "user@example.com", "password": password},
    )


def add_legacy_user(db: Session, hashed: str) -> User:
    user = User(
        email="user@example.com",
        hashed_password=hashed,
        full_name="Legacy User",
        role="user",
        is_active=True,
    )
    db.add(user)
    db.commit()
    return user


@pytest.mark.parametrize("password", ["short-password", "a" * 72, "é" * 36] + LONG_PASSWORDS)
def test_register_and_login(client: TestClient, db: Session, password: str) -> None:
    assert register(client, password).status_code == 200

    user = db.query(User).one()
    assert auth.pwd_context.identify(user.hashed_password) == "bcrypt_sha256"
    assert len(user.hashed_password) <= 255
    assert auth.verify_password(password, user.hashed_password) is True
    assert auth.verify_password("wrong-password", user.hashed_password) is False

    assert login(client, password).status_code == 200
    assert login(client, "wrong-password").status_code == 401


@pytest.mark.parametrize("prefix", ["a" * 72, "🔐" * 18])
def test_new_hashes_distinguish_passwords_after_72_bytes(prefix: str) -> None:
    hashed = auth.get_password_hash(prefix + "first")
    assert auth.verify_password(prefix + "first", hashed) is True
    assert auth.verify_password(prefix + "second", hashed) is False


@pytest.mark.parametrize("password,legacy_hash", LEGACY_HASHES)
def test_legacy_hash_verifies(password: str, legacy_hash: str) -> None:
    assert auth.pwd_context.identify(legacy_hash) == "bcrypt"
    assert auth.verify_password(password, legacy_hash) is True
    assert auth.verify_password("wrong" + "z" * 80, legacy_hash) is False
    assert auth.verify_password("wrong-password", legacy_hash) is False


@pytest.mark.parametrize("password,legacy_hash", LEGACY_HASHES)
def test_legacy_login_upgrades_only_after_success(
    client: TestClient, db: Session, password: str, legacy_hash: str
) -> None:
    user = add_legacy_user(db, legacy_hash)

    failed = login(client, "wrong-" + "🔐" * 25)
    assert failed.status_code == 401
    db.refresh(user)
    assert user.hashed_password == legacy_hash

    assert login(client, password).status_code == 200
    db.refresh(user)
    upgraded = user.hashed_password
    assert auth.pwd_context.identify(upgraded) == "bcrypt_sha256"
    assert auth.verify_password(password, upgraded) is True

    assert login(client, password).status_code == 200
    db.refresh(user)
    assert user.hashed_password == upgraded


def test_inactive_legacy_user_is_not_upgraded(client: TestClient, db: Session) -> None:
    password, legacy_hash = LEGACY_HASHES[0]
    user = add_legacy_user(db, legacy_hash)
    user.is_active = False
    db.commit()

    assert login(client, password).status_code == 403
    db.refresh(user)
    assert user.hashed_password == legacy_hash


@pytest.mark.parametrize("suffix", ["\x00", "\ud800"])
def test_legacy_invalid_password_returns_false(suffix: str) -> None:
    password, legacy_hash = LEGACY_HASHES[1]
    assert auth.verify_password(password + suffix, legacy_hash) is False


@pytest.mark.parametrize("password", ["a" * 4097, "é" * 2049])
def test_registration_rejects_password_above_safety_limit(
    client: TestClient, db: Session, password: str
) -> None:
    response = register(client, password)
    assert response.status_code == 422
    assert "4096 bytes" in response.json()["detail"]
    assert db.query(User).count() == 0


@pytest.mark.parametrize("password", ["a" * 4097, "\ud800"])
@pytest.mark.parametrize("legacy", [False, True])
def test_login_rejects_unsupported_password(
    client: TestClient, db: Session, password: str, legacy: bool
) -> None:
    hashed = LEGACY_HASHES[1][1] if legacy else auth.get_password_hash("some-password")
    add_legacy_user(db, hashed)
    assert auth.verify_password(password, hashed) is False
    response = login(client, password)
    assert response.status_code in (401, 422)


@pytest.mark.parametrize("stored", ["", "not-a-hash", "$2b$12$bad", "$bcrypt-sha256$bad"])
@pytest.mark.parametrize("password", ["password", "p" * 80])
def test_unreadable_hash_returns_false(stored: str, password: str) -> None:
    assert auth.verify_password(password, stored) is False
