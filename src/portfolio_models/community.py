"""Topluluk portföyleri: Google ile giriş, oturum çerezi ve kullanıcıların kendi model portföyleri.

- Giriş: tarayıcı Google Identity Services ile bir kimlik belgesi (ID token) alır ve API'ye gönderir. API belgeyi
  Google'ın açık anahtarlarıyla doğrular (imza, hedef kitle = PM_GOOGLE_CLIENT_ID, yayıncı, süre, doğrulanmış e-posta).
  Şifre ya da Google erişim anahtarı saklanmaz.
- Oturum: HMAC ile imzalı, HttpOnly + Secure + SameSite=Lax bir çerez (PM_SESSION_SECRET). Değiştiren isteklerde
  Origin başlığı PM_SITE_ORIGINS içinde olmalıdır.
- Portföyler: kullanıcının e-postası altında, model portföy tablosunda saklanır. Performans, portföy (ya da yeni
  dağılımı) kaydedildiği günden başlar; geçmişe tarih verilemez. "public" olanlar arşivin topluluk bölümünde görünür.
  Kullanıcının e-postası hiçbir yanıtta yer almaz; görünen ad kullanıcının seçtiği addır.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import threading
import time
from collections import defaultdict, deque
from datetime import date

from . import model_portfolios as mp
from . import store

COOKIE = "pm_session"
SESSION_DAYS = 30
MAX_PER_USER = int(os.environ.get("PM_COMMUNITY_MAX_PORTFOLIOS", "20"))
MAX_HOLDINGS = 30
NAME_MAX = 60
DISPLAY_MAX = 40
WRITES_PER_HOUR = 30
COMMUNITY_KINDS = {"bist", "yahoo", "gold", "cash"}  # TEFAS fonları için fiyat geçmişi gerekir, toplulukta yok
PROFILE = "community_profile"
GOOGLE_ISSUERS = ("accounts.google.com", "https://accounts.google.com")
GOOGLE_JWKS = "https://www.googleapis.com/oauth2/v3/certs"


class AuthError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


# --- Ayarlar ---------------------------------------------------------------------------------------------


def client_id() -> str | None:
    return os.environ.get("PM_GOOGLE_CLIENT_ID") or None


def _secret() -> bytes | None:
    s = os.environ.get("PM_SESSION_SECRET")
    return s.encode() if s and len(s) >= 32 else None


def enabled() -> bool:
    return bool(client_id() and _secret())


def allowed_origins() -> set[str]:
    return {o.strip().rstrip("/") for o in os.environ.get("PM_SITE_ORIGINS", "https://portfolio.orbitcashflow.com")
            .split(",") if o.strip()}


def admins() -> set[str]:
    return {e.strip().lower() for e in os.environ.get("PM_ADMIN_EMAILS", "").split(",") if e.strip()}


def cookie_secure() -> bool:
    return os.environ.get("PM_COOKIE_SECURE", "1") != "0"


# --- Google kimlik belgesi --------------------------------------------------------------------------------

_jwks = None
_jwks_lock = threading.Lock()


def verify_google(credential: str) -> dict:
    """Google ID token'ı doğrular; {sub, email, name, given_name, family_name} döner."""
    import jwt

    global _jwks
    cid = client_id()
    if not cid:
        raise AuthError(503, "Sign-in is not configured.")
    with _jwks_lock:
        if _jwks is None:
            _jwks = jwt.PyJWKClient(GOOGLE_JWKS, cache_keys=True, lifespan=3600)
    try:
        key = _jwks.get_signing_key_from_jwt(credential)
        claims = jwt.decode(credential, key.key, algorithms=["RS256"], audience=cid,
                            options={"require": ["exp", "iat", "iss", "sub", "aud"]}, leeway=30)
    except Exception as exc:  # noqa: BLE001
        raise AuthError(401, f"Invalid Google credential ({exc.__class__.__name__}).") from None
    if claims.get("iss") not in GOOGLE_ISSUERS:
        raise AuthError(401, "Invalid issuer.")
    if not claims.get("email") or not claims.get("email_verified"):
        raise AuthError(401, "Google account e-mail is not verified.")
    return claims


# --- Oturum çerezi ----------------------------------------------------------------------------------------


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def make_session(email: str) -> str:
    secret = _secret()
    if not secret:
        raise AuthError(503, "Sign-in is not configured.")
    body = _b64(json.dumps({"e": email.lower(), "x": int(time.time()) + SESSION_DAYS * 86400}).encode())
    sig = _b64(hmac.new(secret, body.encode(), hashlib.sha256).digest())
    return f"{body}.{sig}"


def read_session(token: str | None) -> str | None:
    """Geçerli oturumun e-postası, yoksa None."""
    secret = _secret()
    if not token or not secret or "." not in token:
        return None
    body, sig = token.rsplit(".", 1)
    good = _b64(hmac.new(secret, body.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, good):
        return None
    try:
        data = json.loads(_unb64(body))
    except Exception:  # noqa: BLE001
        return None
    return data["e"] if data.get("x", 0) > time.time() else None


# --- Hız sınırı ---------------------------------------------------------------------------------------------

_writes: dict[str, deque] = defaultdict(deque)
_writes_lock = threading.Lock()


def check_rate(email: str) -> None:
    now = time.time()
    with _writes_lock:
        q = _writes[email]
        while q and q[0] < now - 3600:
            q.popleft()
        if len(q) >= WRITES_PER_HOUR:
            raise AuthError(429, "Too many changes; try again later.")
        q.append(now)


# --- Profil -----------------------------------------------------------------------------------------------


def default_display_name(claims: dict) -> str:
    given = (claims.get("given_name") or claims.get("name") or "").strip()
    family = (claims.get("family_name") or "").strip()
    name = f"{given} {family[:1]}." if given and family else given or "Investor"
    return name[:DISPLAY_MAX]


def get_profile(engine, email: str) -> dict:
    return store.load_portfolio(engine, email, PROFILE, kind="settings") or {}


def ensure_profile(engine, email: str, claims: dict) -> dict:
    prof = get_profile(engine, email)
    if not prof.get("display_name"):
        prof = {"display_name": default_display_name(claims), "created": f"{date.today()}"}
        store.save_portfolio(engine, email, PROFILE, prof, kind="settings")
    return prof


def set_display_name(engine, email: str, name: str) -> dict:
    name = " ".join(str(name or "").split())[:DISPLAY_MAX]
    if len(name) < 2:
        raise AuthError(400, "Display name must be at least 2 characters.")
    prof = get_profile(engine, email) | {"display_name": name}
    store.save_portfolio(engine, email, PROFILE, prof, kind="settings")
    for pname, cfg in my_configs(engine, email).items():  # görünen ad portföylerde de güncellensin
        store.save_portfolio(engine, email, pname, cfg | {"author": name, "provider": name}, kind=mp.STORE_KIND)
    return prof


# --- Kullanıcı portföyleri -----------------------------------------------------------------------------------


def my_configs(engine, email: str) -> dict[str, dict]:
    return {p["name"]: store.load_portfolio(engine, email, p["name"], kind=mp.STORE_KIND) or {}
            for p in store.list_portfolios(engine, email, kind=mp.STORE_KIND)}


def _clean_categories(cats) -> list[str]:
    cats = [c for c in dict.fromkeys(cats or []) if c]
    bad = [c for c in cats if c not in mp.CATEGORIES]
    if bad:
        raise AuthError(400, f"Unknown categories: {', '.join(bad)}")
    return cats[:4]


def _clean_holdings(holdings) -> list[dict]:
    if not isinstance(holdings, list) or not holdings:
        raise AuthError(400, "Give at least one holding.")
    if len(holdings) > MAX_HOLDINGS:
        raise AuthError(400, f"At most {MAX_HOLDINGS} holdings.")
    out = []
    for h in holdings:
        kind = str((h or {}).get("kind", "")).strip()
        kind = mp._kind(kind) if kind else ""
        if kind not in COMMUNITY_KINDS:
            raise AuthError(400, "Holding kind must be bist, yahoo, gold or cash.")
        out.append({"kind": kind, "symbol": h.get("symbol"), "weight": h.get("weight")})
    try:
        rows, _ = mp.validate_holdings(out)
    except ValueError as exc:
        raise AuthError(400, str(exc)) from None
    return rows


def check_symbols(rows: list[dict], known: set[str], fetch=None) -> None:
    """Yahoo'da fiyatı olmayan sembolleri reddeder (arşivde zaten fiyatı olanlar atlanır)."""
    from .holdings import KIND_YAHOO, KIND_BIST, make_position

    todo = []
    for h in rows:
        if h["kind"] not in ("bist", "yahoo"):
            continue
        p = make_position(KIND_BIST if h["kind"] == "bist" else KIND_YAHOO, h["symbol"], 1.0)
        if p.label not in known:
            todo.append((p.label, p.ticker))
    if not todo:
        return
    if fetch is None:
        import yfinance as yf

        def fetch(tickers):
            data = yf.download(tickers, period="1mo", progress=False, auto_adjust=True, threads=False)
            close = data["Close"] if "Close" in data else data
            if hasattr(close, "columns"):
                return {t for t in tickers if t in close and close[t].dropna().shape[0] > 0}
            return set(tickers) if len(close.dropna()) else set()
    found = fetch([t for _, t in todo])
    missing = [lab for lab, t in todo if t not in found]
    if missing:
        raise AuthError(400, f"No price data for: {', '.join(missing)}")


def save_my_portfolio(engine, email: str, body: dict, known_symbols: set[str], old_name: str | None = None,
                      fetch=None) -> dict:
    """Oluşturur ya da günceller. Dağılım değiştiyse bugünün tarihiyle yeni revizyon eklenir."""
    check_rate(email)
    name = " ".join(str(body.get("name") or "").split())[:NAME_MAX]
    if len(name) < 3:
        raise AuthError(400, "Name must be at least 3 characters.")
    if name == PROFILE:
        raise AuthError(400, "Reserved name.")
    visibility = body.get("visibility", "private")
    if visibility not in ("public", "private"):
        raise AuthError(400, "visibility must be public or private.")
    note = " ".join(str(body.get("description") or "").split())
    if len(note) > mp.NOTE_MAX:
        raise AuthError(400, f"Description is limited to {mp.NOTE_MAX} characters.")
    cats = _clean_categories(body.get("categories"))
    mine = my_configs(engine, email)
    cfg = mine.get(old_name or name)
    if old_name and cfg is None:
        raise AuthError(404, "No such portfolio.")
    if cfg is None and len(mine) >= MAX_PER_USER:
        raise AuthError(400, f"At most {MAX_PER_USER} portfolios per user.")
    if old_name and name != old_name and name in mine:
        raise AuthError(400, "You already have a portfolio with this name.")
    author = get_profile(engine, email).get("display_name") or "Investor"
    cfg = dict(cfg or {})
    if "holdings" in body or not cfg.get("revisions"):
        rows = _clean_holdings(body.get("holdings"))
        check_symbols(rows, known_symbols, fetch)
        current = cfg.get("revisions", [{}])[-1].get("holdings") if cfg.get("revisions") else None
        if rows != current:
            cfg, _ = mp.add_revision(cfg or None, f"{date.today()}", rows)
    cfg |= {"source": "community", "author": author, "provider": author, "visibility": visibility,
            "categories": cats, "note": note or None, "country": None, "source_url": None}
    cfg.setdefault("created", f"{date.today()}")
    if old_name and name != old_name:
        store.delete_portfolio(engine, email, old_name, kind=mp.STORE_KIND)
    store.save_portfolio(engine, email, name, cfg, kind=mp.STORE_KIND)
    return my_view(name, cfg)


def delete_my_portfolio(engine, email: str, name: str) -> None:
    check_rate(email)
    if not store.delete_portfolio(engine, email, name, kind=mp.STORE_KIND):
        raise AuthError(404, "No such portfolio.")


def delete_account(engine, email: str) -> int:
    n = 0
    for name in list(my_configs(engine, email)):
        n += int(store.delete_portfolio(engine, email, name, kind=mp.STORE_KIND))
    store.delete_portfolio(engine, email, PROFILE, kind="settings")
    return n


def my_view(name: str, cfg: dict) -> dict:
    revs = cfg.get("revisions", [])
    return {"name": name, "visibility": cfg.get("visibility", "private"), "categories": cfg.get("categories", []),
            "description": cfg.get("note"), "created": cfg.get("created"), "hidden": bool(cfg.get("hidden")),
            "since": revs[0]["date"] if revs else None, "updated": revs[-1]["date"] if revs else None,
            "revision_count": len(revs),
            "holdings": [{"kind": h["kind"], "symbol": h.get("symbol"), "weight": h["weight"] / 100}
                         for h in (revs[-1]["holdings"] if revs else [])]}


def set_hidden(engine, owner: str, name: str, hidden: bool) -> None:
    cfg = store.load_portfolio(engine, owner, name, kind=mp.STORE_KIND)
    if cfg is None:
        raise AuthError(404, "No such portfolio.")
    store.save_portfolio(engine, owner, name, cfg | {"hidden": bool(hidden)}, kind=mp.STORE_KIND)
