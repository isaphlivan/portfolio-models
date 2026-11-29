from datetime import date

import pytest
from starlette.testclient import TestClient

from portfolio_models import api, community, store
from portfolio_models import model_portfolios as mp

from test_api import market  # noqa: F401  (sahte piyasa verisi)

ORIGIN = {"Origin": "https://testserver"}
USERS = {
    "tok-ada": {"email": "ada@example.com", "email_verified": True, "given_name": "Ada", "family_name": "Lovelace",
                "sub": "1"},
    "tok-bob": {"email": "bob@example.com", "email_verified": True, "given_name": "Bob", "family_name": "Smith",
                "sub": "2"},
}


class FakeDate(date):
    @classmethod
    def today(cls):
        return cls(2026, 6, 1)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("PM_GOOGLE_CLIENT_ID", "test-client.apps.googleusercontent.com")
    monkeypatch.setenv("PM_SESSION_SECRET", "x" * 40)
    monkeypatch.setenv("PM_SITE_ORIGINS", "https://testserver")
    monkeypatch.setenv("PM_ADMIN_EMAILS", "admin@example.com")
    monkeypatch.setattr(community, "verify_google", lambda cred: (USERS | {"tok-admin": {
        "email": "admin@example.com", "email_verified": True, "given_name": "Admin", "sub": "9"}})[cred])
    monkeypatch.setattr(community, "date", FakeDate)
    monkeypatch.setattr(mp, "date", FakeDate)
    community._writes.clear()
    engine = store.make_engine(f"sqlite:///{tmp_path / 'p.db'}")
    cfg, _ = mp.add_revision(None, "2026-01-05", [{"kind": "yahoo", "symbol": "VOO", "weight": 100}],
                             provider="Acme", country="US", source_url="https://example.com")
    cfg["categories"] = ["global_equity", "all_in_one"]
    store.save_portfolio(engine, api.LOCAL_USER, "Acme · S&P", cfg, kind=mp.STORE_KIND)
    from test_api import market as mk
    arc = api.Archive(engine=engine, market=mk)
    monkeypatch.setattr(community, "check_symbols", lambda rows, known, fetch=None: None)
    return TestClient(api.create_app(arc, background=False), base_url="https://testserver"), arc


def login(client, tok):
    r = client.post("/api/auth/google", json={"credential": tok}, headers=ORIGIN)
    assert r.status_code == 200, r.text
    return r


PORT = {"name": "Teknoloji ağırlıklı", "visibility": "public", "categories": ["global_equity", "thematic"],
        "description": "QQQ ve VOO", "holdings": [{"kind": "yahoo", "symbol": "QQQ", "weight": 60},
                                                  {"kind": "yahoo", "symbol": "VOO", "weight": 40}]}


def test_meta_and_guards(setup):
    client, _ = setup
    m = client.get("/api/meta").json()
    assert m["auth"] == {"enabled": True, "google_client_id": "test-client.apps.googleusercontent.com"}
    assert {c["key"] for c in m["categories"]} == set(mp.CATEGORIES)
    assert m["counts"] == {"institution": 1, "community": 0}
    assert client.get("/api/me").json() == {"user": None}
    assert client.post("/api/me/portfolios", json=PORT, headers=ORIGIN).status_code == 401
    login(client, "tok-ada")
    assert client.post("/api/me/portfolios", json=PORT).status_code == 403  # Origin yok
    assert client.post("/api/me/portfolios", json=PORT, headers={"Origin": "https://evil.example"}).status_code == 403


def test_create_public_portfolio_and_privacy(setup):
    client, arc = setup
    r = login(client, "tok-ada")
    assert r.json()["user"]["display_name"] == "Ada L."
    assert "ada@example.com" not in r.text
    created = client.post("/api/me/portfolios", json=PORT, headers=ORIGIN)
    assert created.status_code == 200, created.text
    item = created.json()["item"]
    assert item["since"] == "2026-06-01" and item["visibility"] == "public"  # performans kayıt gününden başlar
    arc.refresh()
    lst = client.get("/api/portfolios?source=community").json()["items"]
    assert [i["name"] for i in lst] == ["Teknoloji ağırlıklı · Ada L."]
    assert lst[0]["author"] == "Ada L." and lst[0]["source"] == "community"
    assert lst[0]["categories"] == ["global_equity", "thematic"]
    assert [i["source"] for i in client.get("/api/portfolios?source=institution").json()["items"]] == ["institution"]
    assert len(client.get("/api/portfolios?category=thematic").json()["items"]) == 1
    assert len(client.get("/api/portfolios?category=global_equity").json()["items"]) == 2
    slug = lst[0]["slug"]
    for path in ("/api/portfolios", f"/api/portfolios/{slug}", "/api/leaderboard", "/api/analysis",
                 f"/api/portfolios/{slug}/analysis", "/api/me/portfolios"):
        assert "ada@example.com" not in client.get(path).text, path
    mine = client.get("/api/me/portfolios").json()["items"]
    assert mine[0]["slug"] == slug and mine[0]["holdings"][0]["symbol"] == "QQQ"


def test_private_update_rename_and_ownership(setup):
    client, arc = setup
    login(client, "tok-ada")
    client.post("/api/me/portfolios", json=PORT | {"visibility": "private"}, headers=ORIGIN)
    arc.refresh()
    assert client.get("/api/portfolios?source=community").json()["items"] == []
    up = client.put("/api/me/portfolios/Teknoloji ağırlıklı", headers=ORIGIN,
                    json={"name": "Teknoloji 2", "visibility": "public", "categories": ["thematic"],
                          "holdings": [{"kind": "yahoo", "symbol": "QQQ", "weight": 100}]})
    assert up.status_code == 200, up.text
    assert up.json()["item"]["name"] == "Teknoloji 2" and up.json()["item"]["revision_count"] == 1
    bob = TestClient(client.app, base_url="https://testserver")
    login(bob, "tok-bob")
    assert bob.delete("/api/me/portfolios/Teknoloji 2", headers=ORIGIN).status_code == 404  # başkasının değil
    assert bob.get("/api/me/portfolios").json()["items"] == []
    arc.refresh()
    assert [i["name"] for i in client.get("/api/portfolios?source=community").json()["items"]] == [
        "Teknoloji 2 · Ada L."]


def test_validation(setup):
    client, _ = setup
    login(client, "tok-ada")
    bad = [PORT | {"name": "x"}, PORT | {"visibility": "everyone"}, PORT | {"categories": ["moon"]},
           PORT | {"holdings": [{"kind": "fund", "symbol": "TTE", "weight": 100}]},
           PORT | {"holdings": []}, PORT | {"description": "a" * 300}]
    for b in bad:
        assert client.post("/api/me/portfolios", json=b, headers=ORIGIN).status_code == 400, b


def test_unknown_symbol_rejected(setup, monkeypatch):
    client, _ = setup
    monkeypatch.undo()  # check_symbols gerçek hali (sahte indirme ile)
    community._writes.clear()
    rows = [{"kind": "yahoo", "symbol": "NOPE", "weight": 100}]
    with pytest.raises(community.AuthError, match="NOPE"):
        community.check_symbols(rows, set(), fetch=lambda tickers: set())
    community.check_symbols(rows, set(), fetch=lambda tickers: {"NOPE"})
    community.check_symbols(rows, {"NOPE"}, fetch=lambda tickers: set())  # arşivde fiyatı varsa sormaz


def test_admin_hide_and_account_delete(setup):
    client, arc = setup
    login(client, "tok-ada")
    client.post("/api/me/portfolios", json=PORT, headers=ORIGIN)
    arc.refresh()
    slug = client.get("/api/portfolios?source=community").json()["items"][0]["slug"]
    assert client.post("/api/admin/hide", json={"slug": slug}, headers=ORIGIN).status_code == 403
    admin = TestClient(client.app, base_url="https://testserver")
    login(admin, "tok-admin")
    assert admin.post("/api/admin/hide", json={"slug": "acme-s-p"}, headers=ORIGIN).status_code == 400
    assert admin.post("/api/admin/hide", json={"slug": slug}, headers=ORIGIN).status_code == 200
    arc.refresh()
    assert client.get("/api/portfolios?source=community").json()["items"] == []
    assert client.get("/api/me/portfolios").json()["items"][0]["hidden"] is True
    d = client.delete("/api/me/account", headers=ORIGIN)
    assert d.json() == {"deleted_portfolios": 1}
    assert client.get("/api/me").json() == {"user": None}  # çerez silindi


def test_session_tampering(setup):
    tok = community.make_session("ada@example.com")
    assert community.read_session(tok) == "ada@example.com"
    body, sig = tok.rsplit(".", 1)
    assert community.read_session(body + "." + sig[::-1]) is None
    assert community.read_session("garbage") is None


def test_analysis_selection(setup):
    client, arc = setup
    login(client, "tok-ada")
    client.post("/api/me/portfolios", json=PORT, headers=ORIGIN)
    arc.refresh()
    items = client.get("/api/portfolios").json()["items"]
    inst = next(i["slug"] for i in items if i["source"] == "institution")
    r = client.get(f"/api/analysis?slugs={inst}").json()
    assert [i["slug"] for i in r["items"]] == [inst] and r["items"][0]["source"] == "institution"
    assert client.get("/api/analysis?source=community").json()["items"][0]["source"] == "community"
    assert client.get("/api/analysis?category=nope").status_code == 400
