"""A host connecting their own Swiggy account: start, callback, encrypted tokens,
renewal, disconnect, and the ways it must refuse."""

import base64
import hashlib
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography.fernet import Fernet
from django.core.cache import caches
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts import erasure
from apps.oauth import swiggy
from apps.oauth.models import SwiggyAuthRequest, SwiggyConnection
from tests.conftest import client_for, make_user


@pytest.fixture(autouse=True)
def fresh_counts():
    caches["throttle"].clear()


@pytest.fixture
def on(settings):
    settings.SWIGGY_OAUTH_AUTHORIZE_URL = "https://auth.swiggy.test/authorize"
    settings.SWIGGY_OAUTH_TOKEN_URL = "https://auth.swiggy.test/token"
    settings.SWIGGY_OAUTH_REVOKE_URL = ""
    settings.SWIGGY_OAUTH_CLIENT_ID = "tiffmate"
    settings.SWIGGY_OAUTH_CLIENT_SECRET = ""
    settings.SWIGGY_OAUTH_SCOPE = "food"
    settings.SWIGGY_TOKEN_KEY = Fernet.generate_key().decode()
    settings.APP_URL = "https://tiffmate.test"
    settings.SWIGGY_OAUTH_REDIRECT_URI = ""
    return settings


class FakeSwiggy:
    """Stands in for Swiggy's token endpoint and records what it was sent."""

    def __init__(self, monkeypatch):
        self.calls: list[dict] = []
        self.status = 200
        self.body = {
            "access_token": "sw-access-1",
            "refresh_token": "sw-refresh-1",
            "expires_in": 3600,
            "scope": "food",
        }
        monkeypatch.setattr(httpx, "post", self.post)

    def post(self, url, data=None, **kwargs):
        self.calls.append({"url": url, **(data or {})})
        return httpx.Response(self.status, json=self.body)


@pytest.fixture
def fake(monkeypatch):
    return FakeSwiggy(monkeypatch)


@pytest.fixture
def hari(company):
    return make_user(company, "Hari")


def start(user):
    response = client_for(user).post("/api/swiggy/connection")
    assert response.status_code == 200, response.data
    return urlsplit(response.data["url"]), parse_qs(
        urlsplit(response.data["url"]).query
    )


def callback(**params):
    return APIClient().get("/api/swiggy/callback", params)


def test_not_switched_on_until_swiggy_gives_the_settings(hari):
    state = client_for(hari).get("/api/swiggy/connection").data
    assert state == {"available": False, "connected": False, "since": None}
    response = client_for(hari).post("/api/swiggy/connection")
    assert response.status_code == 503
    assert "isn't switched on" in response.data["detail"]


def test_start_sends_the_host_to_swiggy_with_pkce(on, hari):
    parts, q = start(hari)
    assert (
        f"{parts.scheme}://{parts.netloc}{parts.path}" == on.SWIGGY_OAUTH_AUTHORIZE_URL
    )
    assert q["response_type"] == ["code"]
    assert q["client_id"] == ["tiffmate"]
    assert q["redirect_uri"] == ["https://tiffmate.test/api/swiggy/callback"]
    assert q["code_challenge_method"] == ["S256"]
    assert q["scope"] == ["food"]
    assert len(q["state"][0]) >= 40 and len(q["code_challenge"][0]) == 43
    # The verifier is kept encrypted, and the state only as a hash.
    row = SwiggyAuthRequest.objects.get()
    assert q["state"][0] not in (row.state_hash, row.code_verifier)
    verifier = swiggy.unseal(row.code_verifier)
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    assert digest.rstrip(b"=").decode() == q["code_challenge"][0]


def test_callback_trades_the_code_and_keeps_encrypted_tokens(on, fake, hari):
    _, q = start(hari)
    verifier = swiggy.unseal(SwiggyAuthRequest.objects.get().code_verifier)
    response = callback(state=q["state"][0], code="abc")
    assert response.status_code == 302
    assert response["Location"] == "https://tiffmate.test/#/account?swiggy=connected"
    sent = fake.calls[0]
    assert sent["grant_type"] == "authorization_code"
    assert sent["code"] == "abc"
    assert sent["code_verifier"] == verifier
    assert sent["redirect_uri"] == "https://tiffmate.test/api/swiggy/callback"
    row = SwiggyConnection.objects.get(user=hari)
    assert (
        "sw-access-1" not in row.access_token
        and "sw-refresh-1" not in row.refresh_token
    )
    assert swiggy.access_token(hari) == "sw-access-1"
    assert not SwiggyAuthRequest.objects.exists()  # one use
    state = client_for(hari).get("/api/swiggy/connection").data
    assert state["connected"] is True and "sw-access" not in str(state)


def test_the_state_works_once(on, fake, hari):
    _, q = start(hari)
    callback(state=q["state"][0], code="abc")
    again = callback(state=q["state"][0], code="abc")
    assert "swiggy=failed" in again["Location"]
    assert len(fake.calls) == 1


def test_an_unknown_state_is_refused(on, fake, hari):
    response = callback(state="made-up", code="abc")
    assert "swiggy=failed" in response["Location"]
    assert fake.calls == [] and not SwiggyConnection.objects.exists()


def test_an_old_request_is_refused(on, fake, hari):
    _, q = start(hari)
    SwiggyAuthRequest.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
    response = callback(state=q["state"][0], code="abc")
    assert "swiggy=failed" in response["Location"]
    assert fake.calls == [] and not SwiggyConnection.objects.exists()


def test_the_host_saying_no_is_told_plainly(on, fake, hari):
    _, q = start(hari)
    response = callback(state=q["state"][0], error="access_denied")
    assert "swiggy=declined" in response["Location"]
    assert not SwiggyConnection.objects.exists()


def test_swiggy_refusing_the_code_connects_nothing(on, fake, hari):
    _, q = start(hari)
    fake.status, fake.body = 400, {"error": "invalid_grant"}
    response = callback(state=q["state"][0], code="abc")
    assert "swiggy=failed" in response["Location"]
    assert not SwiggyConnection.objects.exists()


def test_connecting_again_replaces_the_old_tokens(on, fake, hari):
    for token in ("one", "two"):
        _, q = start(hari)
        fake.body = {"access_token": token, "expires_in": 3600}
        callback(state=q["state"][0], code="abc")
    assert SwiggyConnection.objects.filter(user=hari).count() == 1
    assert swiggy.access_token(hari) == "two"


def test_an_ended_token_is_renewed_and_the_refresh_token_kept(on, fake, hari):
    _, q = start(hari)
    callback(state=q["state"][0], code="abc")
    SwiggyConnection.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
    fake.body = {"access_token": "sw-access-2", "expires_in": 3600}  # no new refresh
    assert swiggy.access_token(hari) == "sw-access-2"
    assert fake.calls[-1]["grant_type"] == "refresh_token"
    assert fake.calls[-1]["refresh_token"] == "sw-refresh-1"
    assert swiggy.unseal(SwiggyConnection.objects.get().refresh_token) == "sw-refresh-1"


def test_a_refused_renewal_ends_the_connection(on, fake, hari):
    _, q = start(hari)
    callback(state=q["state"][0], code="abc")
    SwiggyConnection.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
    fake.status, fake.body = 400, {"error": "invalid_grant"}
    with pytest.raises(swiggy.SwiggyDeclined):
        swiggy.access_token(hari)
    assert not SwiggyConnection.objects.exists()


def test_without_a_connection_there_is_nothing_to_use(on, hari):
    with pytest.raises(swiggy.SwiggyDeclined):
        swiggy.access_token(hari)


def test_disconnect_forgets_the_tokens_and_tells_swiggy(on, fake, hari):
    on.SWIGGY_OAUTH_REVOKE_URL = "https://auth.swiggy.test/revoke"
    _, q = start(hari)
    callback(state=q["state"][0], code="abc")
    assert client_for(hari).delete("/api/swiggy/connection").status_code == 204
    assert not SwiggyConnection.objects.exists()
    assert fake.calls[-1]["url"] == "https://auth.swiggy.test/revoke"
    assert fake.calls[-1]["token"] == "sw-refresh-1"


def test_a_key_change_makes_old_tokens_unreadable_not_a_crash(on, fake, hari):
    _, q = start(hari)
    callback(state=q["state"][0], code="abc")
    on.SWIGGY_TOKEN_KEY = Fernet.generate_key().decode()
    with pytest.raises(swiggy.SwiggyDeclined):
        swiggy.access_token(hari)


def test_connect_needs_a_signed_in_person(on, db):
    assert APIClient().post("/api/swiggy/connection").status_code in (401, 403)


def test_deleting_the_account_removes_the_swiggy_connection(on, fake, hari):
    _, q = start(hari)
    callback(state=q["state"][0], code="abc")
    start(hari)  # and an unfinished one
    erasure.delete_account(hari)
    assert not SwiggyConnection.objects.exists()
    assert not SwiggyAuthRequest.objects.exists()
