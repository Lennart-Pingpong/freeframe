"""Sign-in through an OpenID Connect provider (#748).

A provider answers in place of `httpx.request`, with real keys, so the id_token
checks run for real. The accounts live in the real Postgres: the unique
constraint is what keeps one login from opening two accounts.
"""
import base64
import gzip
import hashlib
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.orm import Session

from apps.api.config import Settings, settings
from apps.api.models.user import User, UserStatus
from apps.api.routers import auth as auth_router, oidc as oidc_router
from apps.api.services import oidc_service, s3_service
from apps.api.routers.users import AVATAR_MAX_BYTES
from apps.api.services.auth_service import create_access_token, create_refresh_token, decode_token, verify_password

ISSUER = "https://id.example.com/realm"
CLIENT_ID = "freeframe"
CODE = "one-time-code"
ACCESS_TOKEN = "the-access-token"
GROUP = "FreeFrame"


def _rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


KEY, OTHER_KEY = _rsa_key(), _rsa_key()


def _jwk(key, kid="k1", **extra):
    algorithm = jwt.algorithms.RSAAlgorithm if isinstance(key, rsa.RSAPrivateKey) else jwt.algorithms.ECAlgorithm
    return {**algorithm.to_jwk(key.public_key(), as_dict=True), "kid": kid, "use": "sig", **extra}


class Provider:
    """What the identity provider answers. Tests change one thing about it."""

    def __init__(self):
        self.metadata = {
            "issuer": ISSUER,
            "authorization_endpoint": f"{ISSUER}/authorize",
            "token_endpoint": f"{ISSUER}/token",
            "jwks_uri": f"{ISSUER}/jwks",
        }
        self.keys = [_jwk(KEY)]
        self.claims = {}
        self.signing = {"key": KEY, "algorithm": "RS256", "headers": {"kid": "k1"}}
        self.nonce = None
        self.challenge = None
        self.token_answer = None
        self.userinfo = {}
        self.down = None
        self.during_exchange = lambda: None
        self.requests = []

    def id_token(self):
        now = int(time.time())
        claims = {
            "iss": ISSUER, "sub": "alice", "aud": CLIENT_ID, "nonce": self.nonce,
            "iat": now, "exp": now + 300, **self.claims,
        }
        return jwt.encode({k: v for k, v in claims.items() if v is not None}, **self.signing)

    def request(self, method, url, *, timeout, follow_redirects, data=None, auth=None, headers=None):
        self.requests.append((method, url, data, auth))
        assert timeout and not follow_redirects
        path = url.removeprefix(ISSUER)
        if self.down and path == self.down[0]:
            if isinstance(self.down[1], Exception):
                raise self.down[1]
            return self.down[1]
        if path == "/.well-known/openid-configuration":
            return httpx.Response(200, json=self.metadata)
        if path == "/jwks":
            return httpx.Response(200, json={"keys": self.keys})
        if path == "/userinfo":
            assert (method, headers) == ("GET", {"Authorization": f"Bearer {ACCESS_TOKEN}"})
            return httpx.Response(200, json={k: v for k, v in self.userinfo.items() if v is not None})
        assert (method, path) == ("POST", "/token")
        self.during_exchange()
        if self.token_answer:
            return self.token_answer
        digest = hashlib.sha256(data["code_verifier"].encode()).digest()
        assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == self.challenge
        assert data["grant_type"] == "authorization_code" and data["code"] == CODE
        assert data["redirect_uri"] == "http://localhost:3000/login/oidc"
        return httpx.Response(200, json={"id_token": self.id_token(), "access_token": ACCESS_TOKEN})

    def fetched(self, path):
        return sum(1 for _, url, _, _ in self.requests if url == ISSUER + path)


@pytest.fixture
def provider(monkeypatch):
    fake = Provider()
    monkeypatch.setattr(oidc_service.httpx, "request", fake.request)
    monkeypatch.setattr(oidc_service, "_documents", {})
    monkeypatch.setattr(settings, "oidc_issuer", ISSUER)
    monkeypatch.setattr(settings, "oidc_client_id", CLIENT_ID)
    monkeypatch.setattr(settings, "oidc_client_secret", "")
    monkeypatch.setattr(settings, "frontend_url", "http://localhost:3000")
    return fake


@pytest.fixture
def db():
    """A real session whose commits and rollbacks stay inside one outer transaction."""
    from apps.api.database import engine
    with engine.connect() as conn:
        outer = conn.begin()
        with Session(bind=conn, join_transaction_mode="create_savepoint") as session:
            yield session
        outer.rollback()


@pytest.fixture
def api(db):
    from fastapi.testclient import TestClient
    from apps.api.database import get_db
    with patch("apps.api.services.s3_service.ensure_bucket_exists"), \
         patch("apps.api.services.s3_service.get_s3_client", return_value=MagicMock()):
        from apps.api.main import app
        app.dependency_overrides[get_db] = lambda: db
        yield TestClient(app, raise_server_exceptions=False)
        app.dependency_overrides.clear()


@pytest.fixture
def person(db):
    def make(subject=None, issuer=ISSUER, **fields):
        user = User(**{
            "email": f"oidc-{uuid.uuid4()}@test.local", "name": "Person",
            "oidc_issuer": issuer if subject else None, "oidc_subject": subject, **fields,
        })
        db.add(user)
        db.commit()
        return user
    return make


def bearer(user):
    return {"Authorization": f"Bearer {create_access_token(str(user.id), user.token_version)}"}


def begin(api, provider, purpose="login", headers=None):
    """Start an attempt; returns what the browser posts once the provider sends it back."""
    answer = api.post("/auth/oidc/start", json={"purpose": purpose}, headers=headers)
    assert answer.status_code == 200, answer.text
    query = dict(parse_qsl(urlsplit(answer.json()["authorization_url"]).query))
    provider.nonce, provider.challenge = query["nonce"], query["code_challenge"]
    return {"code": CODE, "state": query["state"], "ticket": answer.json()["ticket"]}


def sign_in(api, provider, **changes):
    return api.post("/auth/oidc/login", json={**begin(api, provider), **changes})


# ── start ────────────────────────────────────────────────────────────────────

def test_start_asks_for_a_code_with_pkce_and_only_the_openid_scope(api, provider):
    answer = api.post(
        "/auth/oidc/start", json={"purpose": "login"},
        headers={"Host": "evil.example", "X-Forwarded-Host": "evil.example"},
    )
    url = urlsplit(answer.json()["authorization_url"])
    query = parse_qs(url.query)
    assert f"{url.scheme}://{url.netloc}{url.path}" == f"{ISSUER}/authorize"
    assert query["response_type"] == ["code"]
    assert query["client_id"] == [CLIENT_ID]
    assert query["scope"] == ["openid"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["redirect_uri"] == ["http://localhost:3000/login/oidc"]
    assert query["state"] != query["nonce"]


def test_start_keeps_a_sub_path_and_the_endpoints_own_query(api, provider, monkeypatch):
    monkeypatch.setattr(settings, "frontend_url", "https://example.com/freeframe/")
    provider.metadata["authorization_endpoint"] += "?tenant=a"
    url = api.post("/auth/oidc/start", json={"purpose": "login"}).json()["authorization_url"]
    query = parse_qs(urlsplit(url).query)
    assert query["tenant"] == ["a"]
    assert query["redirect_uri"] == ["https://example.com/freeframe/login/oidc"]


def test_only_connecting_makes_the_provider_ask_who_is_there(api, provider, person):
    def prompt(purpose, headers=None):
        answer = api.post("/auth/oidc/start", json={"purpose": purpose}, headers=headers)
        return parse_qs(urlsplit(answer.json()["authorization_url"]).query).get("prompt")

    assert prompt("connect", bearer(person())) == ["login"]
    assert prompt("login") is None


def test_start_connect_needs_a_session(api, provider):
    assert api.post("/auth/oidc/start", json={"purpose": "connect"}).status_code == 401


# ── login ────────────────────────────────────────────────────────────────────

def test_login_signs_in_the_connected_account(api, provider, person):
    user = person("alice")
    person("bob")
    answer = sign_in(api, provider)
    assert answer.status_code == 200, answer.text
    assert decode_token(answer.json()["access_token"])["sub"] == str(user.id)
    assert decode_token(answer.json()["refresh_token"])["type"] == "refresh"


def test_login_gives_the_web_app_its_refresh_cookie_and_refuses_other_origins(api, provider, person):
    person("alice")
    body = begin(api, provider)
    web = {"X-FF-Client": "web", "Sec-Fetch-Site": "same-origin"}
    assert api.post("/auth/oidc/login", json=body, headers={**web, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    answer = api.post("/auth/oidc/login", json=body, headers=web)
    assert "refresh_token" not in answer.json()
    assert "__Host-ff_refresh_token=" in answer.headers["set-cookie"]


def test_an_equal_email_address_does_not_connect_anyone(api, provider, person):
    user = person()
    provider.claims = {"email": user.email, "email_verified": True, "sub": user.email}
    answer = sign_in(api, provider)
    assert answer.status_code == 403
    assert answer.json()["detail"]["code"] == "oidc_not_connected"


def test_a_connection_made_at_another_issuer_does_not_count(api, provider, person):
    user = person("alice", issuer="https://old.example.com")
    assert sign_in(api, provider).status_code == 403
    assert api.get("/auth/me", headers=bearer(user)).json()["oidc_connected"] is False


@pytest.mark.parametrize("fields, status", [
    ({"status": UserStatus.deactivated}, 403),
    ({"status": UserStatus.pending_invite}, 403),
    ({"status": UserStatus.pending_invite, "email_verified": True}, 200),
    ({"deleted_at": datetime.now(timezone.utc)}, 403),
])
def test_login_follows_the_account_status(api, provider, person, fields, status):
    person("alice", **fields)
    answer = sign_in(api, provider)
    assert answer.status_code == status, answer.text
    assert ("access_token" in answer.json()) is (status == 200)


def test_login_does_not_accept_an_open_invite(api, provider, person):
    user = person("alice", status=UserStatus.pending_invite)
    assert "pending invite" in sign_in(api, provider).json()["detail"]
    assert user.status == UserStatus.pending_invite and not user.email_verified


# ── signing up, with OIDC_SIGNUP_GROUP ──────────────────────────────────────

@pytest.fixture
def members(provider, monkeypatch):
    """The provider of an instance that takes in the members of GROUP."""
    monkeypatch.setattr(settings, "oidc_signup_group", GROUP)
    provider.metadata["userinfo_endpoint"] = f"{ISSUER}/userinfo"
    provider.userinfo = {
        "sub": "alice", "name": "Alice Example", "preferred_username": "alice",
        "email": f"alice-{uuid.uuid4()}@example.com", "groups": ["staff", GROUP],
    }
    return provider


def count(db, *conditions):
    return db.scalar(select(func.count()).select_from(User).where(*conditions))


def refused_as_not_connected(answer):
    return (answer.status_code, answer.json().get("detail")) == (403, oidc_router.NOT_CONNECTED_DETAIL)


def test_without_a_group_nothing_is_asked_about_the_person(api, provider, person, db):
    provider.metadata["userinfo_endpoint"] = f"{ISSUER}/userinfo"
    provider.userinfo = {"sub": "alice", "email": "new@example.com", "groups": ["", GROUP]}
    before = count(db)
    assert refused_as_not_connected(sign_in(api, provider))
    person("alice")
    assert sign_in(api, provider).status_code == 200
    assert provider.fetched("/userinfo") == 0
    assert count(db) == before + 1


@pytest.mark.parametrize("supported, scope", [
    (["openid", "groups"], "openid profile email groups"),
    (["openid", "groups_v2"], "openid profile email"),
    (None, "openid profile email"),
    ("groups", "openid profile email"),
    (7, "openid profile email"),
], ids=str)
def test_a_group_asks_for_the_scopes_the_provider_has(api, members, supported, scope):
    members.metadata["scopes_supported"] = supported
    answer = api.post("/auth/oidc/start", json={"purpose": "login"})
    assert parse_qs(urlsplit(answer.json()["authorization_url"]).query)["scope"] == [scope]


def test_a_member_nobody_knows_gets_an_ordinary_account(api, members, db):
    address = members.userinfo["email"]
    members.userinfo["email"] = address.replace("alice", "Alice")
    answer = sign_in(api, members)
    assert answer.status_code == 200, answer.text
    user = db.scalars(select(User).where(User.oidc_subject == "alice")).one()
    assert decode_token(answer.json()["access_token"])["sub"] == str(user.id)
    assert (user.email, user.name, user.oidc_issuer) == (address, "Alice Example", ISSUER)
    assert (user.status, user.email_verified) == (UserStatus.active, True)
    assert (user.is_superadmin, user.password_hash, user.invite_token) == (False, None, None)

    # From now on the login counts, not the address.
    members.userinfo["email"] = "moved@example.com"
    again = sign_in(api, members)
    assert decode_token(again.json()["access_token"])["sub"] == str(user.id)
    assert (count(db, User.email == "moved@example.com"), user.email) == (0, address)


@pytest.mark.parametrize("fields", [
    {}, {"invite_token_expires_at": datetime.now(timezone.utc) - timedelta(days=1)},
], ids=["open", "expired"])
def test_an_open_invite_is_accepted_by_its_address_in_any_case(api, members, person, fields):
    user = person(
        email=members.userinfo["email"].replace("alice", "ALICE"), name="As invited",
        status=UserStatus.pending_invite,
        **{"invite_token": "link", "invite_token_expires_at": datetime.now(timezone.utc) + timedelta(days=7), **fields},
    )
    user_id = user.id
    answer = sign_in(api, members)
    assert answer.status_code == 200, answer.text
    assert decode_token(answer.json()["access_token"])["sub"] == str(user_id)
    assert (user.oidc_issuer, user.oidc_subject) == (ISSUER, "alice")
    assert (user.status, user.email_verified) == (UserStatus.active, True)
    assert (user.invite_token, user.invite_token_expires_at) == (None, None)
    assert (user.name, user.password_hash) == ("As invited", None)
    assert api.get("/auth/invite/link").status_code == 404


def _membership(db, user):
    from apps.api.models.project import Project, ProjectMember, ProjectRole
    owner = User(email=f"owner-{uuid.uuid4()}@example.com", name="Owner")
    db.add(owner)
    db.flush()
    project = Project(name="Film", created_by=owner.id)
    db.add(project)
    db.flush()
    member = ProjectMember(project_id=project.id, user_id=user.id, role=ProjectRole.editor)
    db.add(member)
    db.commit()
    return member, ProjectRole.editor


def test_an_accepted_invite_keeps_its_projects(api, members, person, db):
    user = person(email=members.userinfo["email"], status=UserStatus.pending_invite)
    member, role = _membership(db, user)
    assert sign_in(api, members).status_code == 200
    db.refresh(member)
    assert (member.user_id, member.role, member.deleted_at) == (user.id, role, None)


INVITED = {"status": UserStatus.pending_invite}


@pytest.mark.parametrize("fields", [
    {},
    {"email_verified": True},
    {"is_superadmin": True},
    {"status": UserStatus.deactivated},
    {"status": UserStatus.pending_verification},
    {"deleted_at": datetime.now(timezone.utc)},
    {**INVITED, "deleted_at": datetime.now(timezone.utc)},
    {**INVITED, "email_verified": True},
    {**INVITED, "is_superadmin": True},
    {**INVITED, "subject": "bob"},
    {**INVITED, "subject": "bob", "issuer": "https://old.example.com"},
], ids=lambda fields: ",".join(f"{k}={getattr(v, 'value', v)}"[:35] for k, v in fields.items()) or "active")
def test_an_address_never_opens_any_other_account(api, members, person, db, fields):
    # Even though the provider vouches for the address.
    members.userinfo["email_verified"] = True
    user = person(email=members.userinfo["email"], invite_token="link", **fields)
    columns = [c.key for c in User.__table__.columns]
    before, people = {c: getattr(user, c) for c in columns}, count(db)
    assert refused_as_not_connected(sign_in(api, members))
    db.refresh(user)
    assert {c: getattr(user, c) for c in columns} == before
    assert count(db) == people


@pytest.mark.parametrize("fields, status", [
    ({}, 200), ({"status": UserStatus.deactivated}, 403), (INVITED, 403),
])
def test_a_connected_member_is_treated_as_before(api, members, person, db, fields, status):
    person("alice", **fields)
    members.userinfo.pop("email")
    people = count(db)
    assert sign_in(api, members).status_code == status
    assert count(db) == people


def test_a_deleted_account_is_not_opened_or_replaced(api, members, person, db):
    person("alice", email=members.userinfo["email"], deleted_at=datetime.now(timezone.utc))
    assert refused_as_not_connected(sign_in(api, members))
    # Its login is still taken, too.
    members.userinfo["email"] = "another@example.com"
    assert refused_as_not_connected(sign_in(api, members))


@pytest.mark.parametrize("groups", [
    None, [], ["staff"], ["freeframe"], [f" {GROUP}", f"{GROUP} "], [f"x{GROUP}y"], f"x{GROUP}y", GROUP, {GROUP: True}, [[GROUP]], 7,
], ids=str)
def test_only_members_of_the_group_sign_in_or_connect(api, members, person, db, groups):
    members.userinfo["groups"] = groups
    people = count(db)

    def refused(answer):
        return (answer.status_code, answer.json()["detail"]) == (403, oidc_service.GROUP_REQUIRED_DETAIL)

    assert refused(sign_in(api, members))
    assert count(db) == people
    other = person()
    body = begin(api, members, "connect", bearer(other))
    assert refused(api.post("/auth/oidc/connect", json=body, headers=bearer(other)))
    assert other.oidc_subject is None
    person("alice")
    assert refused(sign_in(api, members))


def test_the_group_is_read_without_the_spaces_around_it():
    assert Settings(_env_file=None, oidc_signup_group=f" {GROUP}\t").oidc_signup_group == GROUP


@pytest.mark.parametrize("groups, told", [(None, True), (GROUP, True), (["staff"], False), ([GROUP], False)], ids=str)
def test_the_log_names_a_missing_list_of_groups_and_nothing_about_the_person(api, members, caplog, groups, told):
    caplog.set_level(logging.DEBUG)
    members.userinfo.update(groups=groups, phone_number="+49 555 0100")
    sign_in(api, members)
    assert ("no list of groups" in caplog.text) is told
    for private in (members.userinfo["email"], "Alice Example", "+49 555 0100", ACCESS_TOKEN):
        assert private not in caplog.text


def test_a_member_connects_an_account_whatever_its_address(api, members, person):
    user = person()
    body = begin(api, members, "connect", bearer(user))
    assert api.post("/auth/oidc/connect", json=body, headers=bearer(user)).status_code == 204
    assert user.oidc_subject == "alice"


@pytest.mark.parametrize("subject", ["bob", "", None])
def test_userinfo_has_to_be_about_the_person_who_signed_in(api, members, person, subject):
    person("alice")
    person("bob")
    members.userinfo["sub"] = subject
    answer = sign_in(api, members)
    assert (answer.status_code, answer.json()) == (400, {"detail": oidc_service.REFUSED_DETAIL})


@pytest.mark.parametrize("answer, status", [
    (httpx.ReadTimeout("slow"), 503), (httpx.Response(500, json={}), 503),
    (httpx.Response(200, text="a.signed.jwt"), 503),
    (httpx.Response(302, headers={"location": "http://169.254.169.254/"}), 503),
    (httpx.Response(401, json={"sub": "alice", "groups": [GROUP]}), 400),
], ids=repr)
def test_without_userinfo_nobody_signs_in(api, members, person, caplog, answer, status):
    caplog.set_level(logging.DEBUG)
    person("alice")
    members.down = ("/userinfo", answer)
    refused = sign_in(api, members)
    assert refused.status_code == status
    assert ACCESS_TOKEN not in caplog.text + refused.text


def test_a_group_needs_a_provider_with_userinfo(api, members, caplog):
    del members.metadata["userinfo_endpoint"]
    assert api.post("/auth/oidc/start", json={"purpose": "login"}).status_code == 503
    assert "userinfo_endpoint" in caplog.text


@pytest.mark.parametrize("address", [None, "", "alice", "a@b@example.com", 7, ["a@example.com"], "a\x00@example.com", "a" * 250 + "@example.com"], ids=lambda a: str(a)[:20])
def test_an_account_needs_a_usable_address(api, members, db, address):
    members.userinfo["email"] = address
    people = count(db)
    answer = sign_in(api, members)
    assert (answer.status_code, answer.json()) == (403, {"detail": oidc_router.NO_EMAIL_DETAIL})
    assert count(db) == people


@pytest.mark.parametrize("name, username, shown", [
    ("  Alice  ", "alice", "Alice"),
    (None, "alice", "alice"),
    ("   ", "alice", "alice"),
    ("a" * 256, "alice", "alice"),
    ("Al\x00ice", "alice", "alice"),
    (["Alice"], None, None),
    (None, None, None),
], ids=lambda v: str(v)[:12])
def test_an_account_always_gets_a_name(api, members, db, name, username, shown):
    members.userinfo.update(name=name, preferred_username=username)
    assert sign_in(api, members).status_code == 200
    user = db.scalars(select(User).where(User.oidc_subject == "alice")).one()
    assert user.name == (shown or members.userinfo["email"].split("@")[0])


@pytest.mark.parametrize("invited", [False, True], ids=["new", "invited"])
@pytest.mark.parametrize("first", ["race-a", "race-b"], ids=["the same login", "another login"])
def test_two_first_sign_ins_at_once_end_in_one_account(members, monkeypatch, invited, first):
    """The first one runs in full while the second has just looked the address up."""
    from fastapi.testclient import TestClient
    from apps.api.database import SessionLocal
    from apps.api.main import app

    address, owner_of, answers = members.userinfo["email"], oidc_router.get_email_owner, {}
    # The browser's code says whose login it is.
    monkeypatch.setattr(oidc_service, "redeem", lambda ticket, state, code, purpose: (
        (ISSUER, code), {**members.userinfo, "sub": code},
    ))

    def post(subject):
        client = TestClient(app, raise_server_exceptions=False)
        return client.post("/auth/oidc/login", json={"code": subject, "state": "s", "ticket": "t"})

    def look_then_be_overtaken(db, email):
        owner = owner_of(db, email)
        monkeypatch.setattr(oidc_router, "get_email_owner", owner_of)
        answers["first"] = post(first)
        return owner

    monkeypatch.setattr(oidc_router, "get_email_owner", look_then_be_overtaken)
    try:
        with SessionLocal() as db:
            if invited:
                db.add(User(email=address, name="Invited", **INVITED))
                db.commit()
            second = post("race-a")
            user = db.scalars(select(User).where(User.email == address)).one()
        # With two people behind one unconfirmed address, never both in one account.
        assert user.oidc_subject == first
        assert decode_token(answers["first"].json()["access_token"])["sub"] == str(user.id)
        if first == "race-a":
            assert decode_token(second.json()["access_token"])["sub"] == str(user.id)
        else:
            assert refused_as_not_connected(second)
    finally:
        with SessionLocal() as db:
            db.execute(delete(User).where(User.email == address))
            db.commit()


@pytest.mark.parametrize("meanwhile", [True, False], ids=["while the password is hashed", "afterwards"])
def test_an_invite_accepted_by_its_link_is_not_shared_with_a_member(members, monkeypatch, meanwhile):
    """Two people, one address: the invitee uses the link, a member signs in."""
    from fastapi.testclient import TestClient
    from apps.api.database import SessionLocal, engine
    from apps.api.main import app

    address, token, answers = members.userinfo["email"], uuid.uuid4().hex, []
    member = threading.Thread(target=lambda: answers.append(
        sign_in(TestClient(app, raise_server_exceptions=False), members)))

    def member_waits():
        with engine.connect() as conn:
            return conn.scalar(text(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND cardinality(pg_blocking_pids(pid)) > 0"))

    hash_password = auth_router.hash_password

    def hash_while_the_member_signs_in(password):
        member.start()
        deadline = time.monotonic() + 10
        # Until the member is through, or cannot get any further before this is.
        while member.is_alive() and not member_waits():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        return hash_password(password)

    if meanwhile:
        monkeypatch.setattr(auth_router, "hash_password", hash_while_the_member_signs_in)
    try:
        with SessionLocal() as db:
            db.add(User(email=address, name="Invited", invite_token=token, **INVITED))
            db.commit()
        accepted = TestClient(app, raise_server_exceptions=False).post(
            "/auth/accept-invite", json={"token": token, "password": "invitees-password", "name": "Invitee"})
        if not meanwhile:
            member.start()
        member.join(10)
        assert accepted.status_code == 200, accepted.text
        assert refused_as_not_connected(answers[0])
        with SessionLocal() as db:
            user = db.scalars(select(User).where(User.email == address)).one()
        assert (user.oidc_issuer, user.oidc_subject, user.status) == (None, None, UserStatus.active)
        assert verify_password("invitees-password", user.password_hash)
    finally:
        with SessionLocal() as db:
            db.execute(delete(User).where(User.email == address))
            db.commit()


# ── the profile picture ──────────────────────────────────────────────────────

PNG = b"\x89PNG\r\n\x1a\n" + b"pixels"
JPEG = b"\xff\xd8\xff" + b"pixels"
WEBP = b"RIFF\x10\x00\x00\x00WEBPpixels"


@pytest.fixture
def pictures(members, monkeypatch):
    """The provider also serves a picture; `stored` is what reached the bucket."""
    members.userinfo["picture"] = f"{ISSUER}/avatar/alice"
    members.picture = lambda: httpx.Response(200, content=iter([PNG[:5], PNG[5:]]), headers={"content-type": "text/html"})
    members.asked, members.stored = [], []

    @contextmanager
    def stream(method, url, *, timeout, follow_redirects, headers):
        assert timeout and not follow_redirects
        assert headers == {"Accept-Encoding": "identity"}  # and no access token
        members.asked.append((method, str(url)))
        yield members.picture()

    monkeypatch.setattr(oidc_service.httpx, "stream", stream)
    monkeypatch.setattr(s3_service, "put_object", lambda *args, **kwargs: members.stored.append((args, kwargs)))
    return members


def _alice(db):
    return db.scalars(select(User).where(User.oidc_subject == "alice")).one()


@pytest.mark.parametrize("content, extension, content_type", [
    (PNG, "png", "image/png"), (JPEG, "jpg", "image/jpeg"), (WEBP, "webp", "image/webp"),
])
def test_a_new_account_starts_with_its_picture(api, pictures, db, content, extension, content_type):
    pictures.picture = lambda: httpx.Response(200, content=iter([content]), headers={"content-type": "text/html"})
    assert sign_in(api, pictures).status_code == 200
    user = _alice(db)
    assert user.avatar_url.startswith(f"avatars/{user.id}/") and user.avatar_url.endswith(f".{extension}")
    assert pictures.asked == [("GET", f"{ISSUER}/avatar/alice")]
    assert pictures.stored == [((user.avatar_url, content), {"content_type": content_type, "quick": True})]


@pytest.mark.parametrize("own", [None, "avatars/mine.png"])
def test_an_invite_and_a_connected_account_get_it_unless_they_have_one(api, pictures, person, db, own):
    invited = person(email=pictures.userinfo["email"], avatar_url=own, **INVITED)
    assert sign_in(api, pictures).status_code == 200
    pictures.userinfo["sub"], pictures.claims = "bob", {"sub": "bob"}
    member = person(avatar_url=own)
    body = begin(api, pictures, "connect", bearer(member))
    assert api.post("/auth/oidc/connect", json=body, headers=bearer(member)).status_code == 204
    assert len(pictures.asked) == len(pictures.stored) == (0 if own else 2)
    for user in (invited, member):
        db.refresh(user)
        assert user.avatar_url == own if own else user.avatar_url.startswith(f"avatars/{user.id}/")


def test_a_removed_picture_does_not_come_back_with_the_next_sign_in(api, pictures, db):
    headers = {"Authorization": f"Bearer {sign_in(api, pictures).json()['access_token']}"}
    assert api.delete(f"/users/{_alice(db).id}/avatar", headers=headers).status_code == 200
    assert sign_in(api, pictures).status_code == 200
    assert (_alice(db).avatar_url, len(pictures.asked)) == (None, 1)


def test_nobody_who_is_refused_makes_the_server_fetch_a_picture(api, pictures, person):
    person(email=pictures.userinfo["email"])
    assert refused_as_not_connected(sign_in(api, pictures))
    pictures.userinfo["groups"] = []
    assert sign_in(api, pictures).status_code == 403
    assert pictures.asked == []


@pytest.mark.parametrize("address", [
    "https://evil.example.com/a.png", "http://id.example.com/a.png", "https://id.example.com:8443/a.png",
    "https://id.example.com@evil.example.com/a.png", "https://id.example.com.evil.example.com/a.png",
    "http://169.254.169.254/latest", "//evil.example.com/a.png", "/avatar/alice", "file:///etc/passwd",
    "data:image/png;base64,AAAA", "https://[", "", None, 7, [f"{ISSUER}/avatar/alice"],
], ids=str)
def test_only_the_providers_own_address_is_asked_for_a_picture(api, pictures, db, address):
    pictures.userinfo["picture"] = address
    assert sign_in(api, pictures).status_code == 200
    assert (pictures.asked, pictures.stored, _alice(db).avatar_url) == ([], [], None)


def test_the_providers_address_may_name_its_default_port(api, pictures, db):
    pictures.userinfo["picture"] = "https://ID.example.com:443/avatar/alice"
    assert sign_in(api, pictures).status_code == 200
    assert _alice(db).avatar_url


def _raise(error):
    raise error


@pytest.mark.parametrize("answer", [
    lambda: _raise(httpx.ConnectError("down")), lambda: _raise(RuntimeError("anything")),
    lambda: httpx.Response(404, content=iter([PNG])),
    lambda: httpx.Response(302, content=iter([PNG]), headers={"location": "http://169.254.169.254/"}),
    lambda: httpx.Response(200, content=iter([b"<svg/>"]), headers={"content-type": "image/png"}),
    lambda: httpx.Response(200, content=iter([b"RIFF\x10\x00\x00\x00WAVE"]), headers={"content-type": "image/webp"}),
    lambda: httpx.Response(200, content=iter([b"GIF89a"])), lambda: httpx.Response(200, content=iter([])),
    lambda: httpx.Response(200, content=iter([PNG, b"x" * AVATAR_MAX_BYTES])),
], ids=["down", "crash", "404", "302", "svg", "wav", "gif", "empty", "too large"])
def test_a_picture_that_does_not_work_out_does_not_stop_the_sign_in(api, pictures, db, answer):
    pictures.picture = answer
    assert sign_in(api, pictures).status_code == 200
    assert (len(pictures.asked), pictures.stored, _alice(db).avatar_url) == (1, [], None)


def test_storage_that_is_down_does_not_stop_the_sign_in(api, pictures, db, monkeypatch):
    monkeypatch.setattr(s3_service, "put_object", lambda *a, **k: _raise(RuntimeError("storage")))
    assert sign_in(api, pictures).status_code == 200
    assert _alice(db).avatar_url is None


def test_a_picture_holds_no_connection_and_gives_way_to_an_uploaded_one(api, pictures, db, monkeypatch):
    held, deleted = [], []
    served = pictures.picture

    def meanwhile():
        held.append(db.in_transaction())
        db.get_bind().execute(update(User).where(User.oidc_subject == "alice").values(avatar_url="uploaded"))
        return served()

    pictures.picture = meanwhile
    monkeypatch.setattr(s3_service, "delete_object", deleted.append)
    assert sign_in(api, pictures).status_code == 200
    assert held == [False]
    assert _alice(db).avatar_url == "uploaded"
    assert deleted == [pictures.stored[0][0][0]]


@pytest.fixture
def server(monkeypatch):
    """A real provider on this machine, for what the HTTP client itself does."""
    paths = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            self.send_response(302 if self.path == "/moved" else 200)
            if self.path == "/moved":
                self.send_header("Location", "/ok")
            if self.path == "/packed":
                self.send_header("Content-Encoding", "gzip")
            self.end_headers()
            if self.path == "/slow":
                try:
                    for byte in PNG * 100:
                        self.wfile.write(bytes([byte]))
                        time.sleep(0.05)
                except OSError:
                    pass
            else:
                self.wfile.write(gzip.compress(PNG) if self.path == "/packed" else PNG)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        origin = f"http://127.0.0.1:{httpd.server_port}"
        monkeypatch.setattr(settings, "oidc_issuer", origin + "/realm")
        yield lambda path: oidc_service.picture({"picture": origin + path}, 1000), paths
        httpd.shutdown()


def test_a_picture_is_read_as_sent_without_redirects_and_in_bounded_time(server, monkeypatch):
    fetch, paths = server
    assert fetch("/ok") == (PNG, "image/png")
    assert fetch("/moved") is None
    assert fetch("/packed") is None
    assert paths == ["/ok", "/moved", "/packed"]
    # Every byte arrives in time, the picture as a whole does not.
    monkeypatch.setattr(oidc_service, "REQUEST_TIMEOUT_SECONDS", 0.5)
    started = time.monotonic()
    assert fetch("/slow") is None
    assert 0.4 < time.monotonic() - started < 3


# ── the id_token ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("claims", [
    {"nonce": "someone-elses"},
    {"nonce": None},
    {"iss": "https://id.example.com/other"},
    {"iss": None},
    {"aud": "another-client"},
    {"aud": None},
    {"aud": [CLIENT_ID, "another-client"]},
    {"aud": [CLIENT_ID, "another-client"], "azp": "another-client"},
    {"azp": "another-client"},
    {"exp": 1_700_000_000},
    {"exp": None},
    {"iat": None},
    {"sub": None},
    {"sub": ""},
    {"sub": "a" * 256},
], ids=lambda claims: str(claims)[:60])
def test_an_id_token_with_a_bad_claim_is_refused(api, provider, person, claims):
    person("alice")
    person("a" * 255)
    provider.claims = claims
    answer = sign_in(api, provider)
    assert answer.status_code == 400
    assert answer.json() == {"detail": oidc_service.REFUSED_DETAIL}


@pytest.mark.parametrize("claims", [
    {"azp": CLIENT_ID},
    {"aud": [CLIENT_ID]},
    {"aud": [CLIENT_ID, "another-client"], "azp": CLIENT_ID},
], ids=lambda claims: str(claims)[:60])
def test_an_id_token_for_several_audiences_names_this_client(api, provider, person, claims):
    person("alice")
    provider.claims = claims
    assert sign_in(api, provider).status_code == 200


@pytest.mark.parametrize("claim, seconds, status", [
    ("exp", -30, 200), ("exp", -120, 400), ("iat", 30, 200), ("iat", 120, 400),
])
def test_the_clocks_may_differ_by_a_minute(api, provider, person, claim, seconds, status):
    person("alice")
    provider.claims = {claim: int(time.time()) + seconds}
    assert sign_in(api, provider).status_code == status


def test_an_id_token_signed_with_another_key_is_refused(api, provider, person):
    person("alice")
    provider.signing["key"] = OTHER_KEY
    assert sign_in(api, provider).status_code == 400


@pytest.mark.parametrize("algorithm, key", [("none", None), ("HS256", "k" * 64)])
def test_unsigned_and_hmac_tokens_are_refused(api, provider, person, algorithm, key):
    person("alice")
    # The published set even offers the shared key, the worst case for HMAC.
    secret = base64.urlsafe_b64encode(b"k" * 64).rstrip(b"=").decode()
    provider.keys = [{"kty": "oct", "k": secret, "kid": "k1"}]
    provider.signing.update(key=key, algorithm=algorithm)
    assert sign_in(api, provider).status_code == 400


def test_an_elliptic_curve_key_works(api, provider, person):
    person("alice")
    key = ec.generate_private_key(ec.SECP256R1())
    provider.keys = [_jwk(KEY), _jwk(key, kid="k2", alg="ES256")]
    provider.signing.update(key=key, algorithm="ES256", headers={"kid": "k2"})
    assert sign_in(api, provider).status_code == 200


def test_without_a_kid_the_key_has_to_be_the_only_one(api, provider, person):
    person("alice")
    provider.signing["headers"] = {}
    provider.keys = [_jwk(KEY), _jwk(OTHER_KEY, kid="enc", use="enc")]
    assert sign_in(api, provider).status_code == 200
    provider.keys = [_jwk(KEY), _jwk(OTHER_KEY, kid="k2")]
    oidc_service._documents.clear()
    assert sign_in(api, provider).status_code == 400


@pytest.mark.parametrize("new_kid", ["k1", "k2"])
def test_a_key_change_is_picked_up_without_waiting_for_the_cache(api, provider, person, new_kid):
    person("alice")
    assert sign_in(api, provider).status_code == 200
    assert sign_in(api, provider).status_code == 200
    assert provider.fetched("/jwks") == provider.fetched("/.well-known/openid-configuration") == 1

    provider.keys = [_jwk(OTHER_KEY, kid=new_kid)]
    provider.signing.update(key=OTHER_KEY, headers={"kid": new_kid})
    assert sign_in(api, provider).status_code == 200
    assert provider.fetched("/jwks") == 2


# ── state and ticket ─────────────────────────────────────────────────────────

def test_a_ticket_lasts_ten_minutes(api, provider):
    expires = decode_token(begin(api, provider)["ticket"])["exp"]
    assert 595 <= expires - time.time() <= 600


def _forged_ticket(body, **changes):
    claims = jwt.decode(body["ticket"], options={"verify_signature": False})
    return jwt.encode({**claims, **changes}, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def test_a_wrong_state_is_refused_before_the_code_is_spent(api, provider, person):
    person("alice")
    answer = sign_in(api, provider, state="attackers-state")
    assert answer.status_code == 400
    assert answer.json() == {"detail": oidc_service.EXPIRED_DETAIL}
    assert provider.fetched("/token") == 0


@pytest.mark.parametrize("changes", [
    {"exp": 1_700_000_000}, {"type": "access"}, {"type": "refresh"}, {"purpose": "connect"},
], ids=lambda claims: str(claims)[:60])
def test_a_stale_or_misused_ticket_is_refused(api, provider, person, changes):
    person("alice")
    body = begin(api, provider)
    answer = api.post("/auth/oidc/login", json={**body, "ticket": _forged_ticket(body, **changes)})
    assert answer.status_code == 400
    assert provider.fetched("/token") == 0


def test_a_ticket_signed_with_another_secret_is_refused(api, provider, person):
    person("alice")
    body = begin(api, provider)
    claims = jwt.decode(body["ticket"], options={"verify_signature": False})
    body["ticket"] = jwt.encode(claims, "x" * 64, algorithm="HS256")
    assert api.post("/auth/oidc/login", json=body).status_code == 400


def test_a_ticket_is_no_session_and_a_session_is_no_ticket(api, provider, person):
    user = person("alice")
    body = begin(api, provider, "connect", bearer(user))
    # Even with a `sub`, so that only the type stands between it and a session.
    ticket = _forged_ticket(body, sub=str(user.id))
    assert api.get("/auth/me", headers={"Authorization": f"Bearer {ticket}"}).status_code == 401
    assert api.post("/auth/refresh", json={"refresh_token": ticket}).status_code == 401
    for make in (create_access_token, create_refresh_token):
        answer = api.post("/auth/oidc/login", json={**body, "ticket": make(str(user.id))})
        assert answer.status_code == 400


# ── connect and disconnect ───────────────────────────────────────────────────

def test_connect_sign_in_disconnect(api, provider, person):
    user = person()
    assert api.get("/auth/me", headers=bearer(user)).json()["oidc_connected"] is False
    answer = api.post("/auth/oidc/connect", json=begin(api, provider, "connect", bearer(user)), headers=bearer(user))
    assert (answer.status_code, answer.content) == (204, b"")
    assert (user.oidc_issuer, user.oidc_subject) == (ISSUER, "alice")
    assert api.get("/auth/me", headers=bearer(user)).json()["oidc_connected"] is True
    assert sign_in(api, provider).status_code == 200

    assert api.post("/auth/oidc/disconnect", headers=bearer(user)).status_code == 204
    assert (user.oidc_issuer, user.oidc_subject) == (None, None)
    assert sign_in(api, provider).status_code == 403


def test_connect_and_disconnect_need_a_session(api, provider, person):
    body = begin(api, provider, "connect", bearer(person()))
    assert api.post("/auth/oidc/connect", json=body).status_code == 401
    assert api.post("/auth/oidc/disconnect").status_code == 401
    assert provider.fetched("/token") == 0


def test_connect_refuses_the_ticket_of_another_account_or_purpose(api, provider, person):
    alice, bob = person(), person()
    for body in (begin(api, provider, "connect", bearer(alice)), begin(api, provider)):
        assert api.post("/auth/oidc/connect", json=body, headers=bearer(bob)).status_code == 400
    # A login ticket that names the right account is still no connect ticket.
    ticket = _forged_ticket(body, user_id=str(bob.id))
    assert api.post("/auth/oidc/connect", json={**body, "ticket": ticket}, headers=bearer(bob)).status_code == 400
    assert bob.oidc_subject is None


@pytest.mark.parametrize("change", [
    {"deleted_at": datetime.now(timezone.utc)}, {"status": UserStatus.deactivated},
], ids=["deleted", "deactivated"])
def test_connect_looks_again_after_waiting_for_the_provider(api, provider, person, db, change):
    user = person()
    user_id, headers = user.id, bearer(user)
    held = []

    def meanwhile():
        held.append(db.in_transaction())
        # Past the session, as another request would.
        db.get_bind().execute(update(User).where(User.id == user_id).values(**change))

    provider.during_exchange = meanwhile
    answer = api.post("/auth/oidc/connect", json=begin(api, provider, "connect", headers), headers=headers)
    assert answer.status_code == 401
    assert held == [False]  # no database connection while the provider answers
    assert user.oidc_subject is None


@pytest.mark.parametrize("path", ["start", "login", "connect"])
def test_the_calls_that_reach_the_provider_are_limited(api, provider, person, path):
    headers = bearer(person())
    body = {"purpose": "login"} if path == "start" else begin(api, provider, path, headers)
    provider.requests.clear()
    with patch(
        "apps.api.middleware.rate_limit.check_rate_limit",
        side_effect=lambda ip, action, *limits: (action != f"oidc_{path}", 7),
    ):
        answer = api.post(f"/auth/oidc/{path}", json=body, headers=headers)
    assert (answer.status_code, answer.headers["Retry-After"]) == (429, "7")
    assert provider.requests == []


def test_a_login_that_is_taken_stays_where_it_is(api, provider, person):
    owner, other = person("alice"), person()
    answer = api.post("/auth/oidc/connect", json=begin(api, provider, "connect", bearer(other)), headers=bearer(other))
    assert answer.status_code == 409
    assert owner.oidc_subject == "alice"
    assert other.oidc_subject is None


def test_a_connected_account_is_not_moved_to_another_login(api, provider, person):
    user = person("first")
    answer = api.post("/auth/oidc/connect", json=begin(api, provider, "connect", bearer(user)), headers=bearer(user))
    assert answer.status_code == 409
    assert user.oidc_subject == "first"


def test_a_connection_from_an_earlier_provider_is_replaced(api, provider, person):
    user = person("first", issuer="https://old.example.com")
    answer = api.post("/auth/oidc/connect", json=begin(api, provider, "connect", bearer(user)), headers=bearer(user))
    assert answer.status_code == 204
    assert (user.oidc_issuer, user.oidc_subject) == (ISSUER, "alice")


def test_deleting_an_account_frees_its_login(api, provider, person):
    admin = person(is_superadmin=True)
    gone = person("alice", status=UserStatus.deactivated)
    assert api.delete(f"/users/{gone.id}", headers=bearer(admin)).status_code == 204
    assert (gone.oidc_issuer, gone.oidc_subject) == (None, None)
    answer = api.post("/auth/oidc/connect", json=begin(api, provider, "connect", bearer(admin)), headers=bearer(admin))
    assert answer.status_code == 204


# ── the provider's side ──────────────────────────────────────────────────────

@pytest.mark.parametrize("answer", [
    httpx.ConnectError("down"), httpx.ReadTimeout("slow"),
    httpx.Response(500, json={}), httpx.Response(200, text="<html>"), httpx.Response(200, json=[]),
    httpx.Response(302, headers={"location": "http://169.254.169.254/"}),
    httpx.Response(404, json={}), httpx.Response(200, text="[" * 200_000),
], ids=repr)
def test_an_unreachable_provider_is_reported_as_such(api, provider, person, answer):
    person("alice")
    body = begin(api, provider)
    for path in ("/.well-known/openid-configuration", "/jwks"):
        oidc_service._documents.clear()
        provider.down = (path, answer)
        result = api.post("/auth/oidc/login", json=body)
        assert (result.status_code, result.json()) == (503, {"detail": oidc_service.UNAVAILABLE_DETAIL})


def test_an_unreachable_token_endpoint_is_reported_as_such(api, provider, person):
    person("alice")
    provider.down = ("/token", httpx.ReadTimeout("slow"))
    assert sign_in(api, provider).status_code == 503


@pytest.mark.parametrize("keys", [None, 7, ["not-a-key"]], ids=str)
def test_a_malformed_key_set_is_refused(api, provider, person, keys):
    person("alice")
    provider.keys = keys
    answer = sign_in(api, provider)
    assert (answer.status_code, answer.json()) == (400, {"detail": oidc_service.REFUSED_DETAIL})


@pytest.mark.parametrize("issuer", [ISSUER + "/", "https://evil.example.com", None])
def test_discovery_has_to_name_the_configured_issuer(api, provider, caplog, issuer):
    provider.metadata["issuer"] = issuer
    assert api.post("/auth/oidc/start", json={"purpose": "login"}).status_code == 503
    assert "OIDC_ISSUER" in caplog.text


def test_the_client_secret_goes_where_the_provider_takes_it(api, provider, person, monkeypatch):
    person("alice")

    def token_request():
        oidc_service._documents.clear()
        assert sign_in(api, provider).status_code == 200
        _, _, form, auth = next(r for r in reversed(provider.requests) if r[1].endswith("/token"))
        return form.get("client_id"), form.get("client_secret"), auth

    assert token_request() == (CLIENT_ID, None, None)
    monkeypatch.setattr(settings, "oidc_client_secret", "s3cret/+")
    assert token_request() == (None, None, (CLIENT_ID, "s3cret%2F%2B"))
    provider.metadata["token_endpoint_auth_methods_supported"] = ["client_secret_post"]
    assert token_request() == (CLIENT_ID, "s3cret/+", None)


@pytest.mark.parametrize("error, detail", [
    ("invalid_grant", oidc_service.EXPIRED_DETAIL),
    ("invalid_client", oidc_service.REFUSED_DETAIL),
    (CODE, oidc_service.REFUSED_DETAIL),
])
def test_nothing_secret_is_logged_or_answered(api, provider, monkeypatch, caplog, error, detail):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(settings, "oidc_client_secret", "the-client-secret")
    body = begin(api, provider)
    verifier = decode_token(body["ticket"])["verifier"]
    provider.token_answer = httpx.Response(400, json={"error": error, "error_description": f"bad {CODE} {verifier}"})
    refused = api.post("/auth/oidc/login", json=body)
    assert refused.json() == {"detail": detail}
    provider.token_answer = None
    provider.claims = {"nonce": "wrong"}
    assert api.post("/auth/oidc/login", json=body).status_code == 400
    malformed = api.post("/auth/oidc/login", json={"code": CODE, "ticket": body["ticket"]})
    assert malformed.status_code == 422
    assert "refused an id_token" in caplog.text
    for secret in (CODE, verifier, body["ticket"], body["state"], "the-client-secret"):
        assert secret not in caplog.text + refused.text + malformed.text


# ── not configured ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("unset", ["oidc_issuer", "oidc_client_id"])
def test_every_endpoint_is_off_until_configured(api, provider, person, monkeypatch, unset):
    user = person("alice")
    body = begin(api, provider)
    monkeypatch.setattr(settings, unset, "")
    provider.requests.clear()
    for path, payload in (
        ("start", {"purpose": "login"}), ("login", body), ("connect", body), ("disconnect", None),
    ):
        assert api.post(f"/auth/oidc/{path}", json=payload, headers=bearer(user)).status_code == 404
    assert user.oidc_subject == "alice"
    assert provider.requests == []


def test_the_default_sign_in_method_can_be_the_provider_only_while_configured(api, provider, person, monkeypatch):
    headers = bearer(person(is_superadmin=True))
    monkeypatch.setattr(settings, "oidc_button_label", "Sign in with Example")
    saved = api.put("/instance/branding", json={"default_login_mode": "oidc"}, headers=headers)
    assert saved.status_code == 200, saved.text
    shown = api.get("/instance/branding").json()
    assert (shown["default_login_mode"], shown["oidc_button_label"]) == ("oidc", "Sign in with Example")
    monkeypatch.setattr(settings, "oidc_button_label", "")
    assert api.get("/instance/branding").json()["oidc_button_label"] == "Sign in with single sign-on"

    assert shown["oidc_button_icon_url"] is None
    monkeypatch.setattr(settings, "oidc_button_icon_url", "https://id.example.com/icon.svg")
    assert api.get("/instance/branding").json()["oidc_button_icon_url"] == "https://id.example.com/icon.svg"

    monkeypatch.setattr(settings, "oidc_issuer", "")
    shown = api.get("/instance/branding").json()
    assert (shown["default_login_mode"], shown["oidc_button_label"]) == ("magic_code", None)
    assert shown["oidc_button_icon_url"] is None
    assert api.put("/instance/branding", json={"default_login_mode": "oidc"}, headers=headers).status_code == 422
