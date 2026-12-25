"""Impala login gateway (runs as a CAI Application).

Browser (end user, behind CAI SSO):
    GET  /         login form (username pre-filled from the CAI `Remote-User` header)
    POST /login    verify LDAP credentials against Impala -> issue session token
    POST /logout   revoke a token

MCP server (machine-to-machine, needs X-Gateway-Key):
    POST /api/whoami   {token}
    POST /api/execute  {token, sql}   -> runs as the token's user
    POST /api/catalog/{search,tables,lineage,access}   -> Atlas / Ranger, read-only, reduced to that user

Workflow app front proxy (cai/run_app_sso.py, needs X-Issuer-Key, a DIFFERENT secret from the MCP's):
    POST /api/issue    {username}     -> short-lived token for a user CAI SSO already authenticated
"""

import datetime as dt
import hmac
import html
import logging
import os
import re
import threading
import time
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Form, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .backends import AuthError, get_backend
from .catalog import Catalog, CatalogError, NotConfigured
from .sessions import LoginRateLimiter, SessionStore
from .sql_guard import QueryRejected, check_read_only

log = logging.getLogger("impala_gateway")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


def _env_bool(name: str, default: str) -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "y"}


SSO_USER_HEADER = os.getenv("SSO_USER_HEADER", "Remote-User")
ENFORCE_SSO_USER_MATCH = _env_bool("ENFORCE_SSO_USER_MATCH", "true")
MAX_ROWS = int(os.getenv("MAX_ROWS", "1000"))

store = SessionStore(
    ttl_seconds=int(os.getenv("SESSION_TTL_MINUTES", "480")) * 60,
    idle_seconds=int(os.getenv("SESSION_IDLE_MINUTES", "60")) * 60,
)
limiter = LoginRateLimiter()
_backend = None
catalog = Catalog()


def backend():
    global _backend
    if _backend is None:
        _backend = get_backend()
    return _backend


@asynccontextmanager
async def _lifespan(_: FastAPI):
    if os.getenv("ATLAS_URL"):
        threading.Thread(target=catalog.warm, daemon=True).start()  # keep all of Atlas in memory from the start
    yield


app = FastAPI(title="Impala Per-User Login Gateway", docs_url=None, redoc_url=None, lifespan=_lifespan)


# ---------------------------------------------------------------- HTML pages
_CSS = """
body{font-family:-apple-system,'Apple SD Gothic Neo','Segoe UI',sans-serif;background:#f4f6f8;margin:0}
.card{max-width:460px;margin:8vh auto;background:#fff;border-radius:12px;padding:32px;
box-shadow:0 2px 12px rgba(0,0,0,.08)}
h1{font-size:20px;margin:0 0 4px}.sub{color:#667;font-size:13px;margin-bottom:24px}
label{display:block;font-size:13px;color:#334;margin:14px 0 6px}
input{width:100%;box-sizing:border-box;padding:10px;border:1px solid #ccd;border-radius:8px;font-size:14px}
input[readonly]{background:#f0f2f5}
button{margin-top:20px;width:100%;padding:11px;border:0;border-radius:8px;background:#f96702;color:#fff;
font-size:15px;cursor:pointer}button.sec{background:#556}
.err{background:#fdecea;color:#a12;padding:10px;border-radius:8px;font-size:13px;margin-top:12px}
.tok{font-family:monospace;font-size:13px;background:#111;color:#7f7;padding:12px;border-radius:8px;
word-break:break-all;margin-top:8px}.meta{font-size:13px;color:#445;line-height:1.7}
"""


def _page(body: str) -> HTMLResponse:
    return HTMLResponse(
        f"<!doctype html><html lang='ko'><head><meta charset='utf-8'>"
        f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>Impala Login</title><style>{_CSS}</style></head><body><div class='card'>{body}</div></body></html>",
        headers={"Cache-Control": "no-store"},
    )


def _login_form(sso_user: str | None, error: str = "") -> HTMLResponse:
    user_attr = f"value='{html.escape(sso_user)}' readonly" if sso_user and ENFORCE_SSO_USER_MATCH else (
        f"value='{html.escape(sso_user)}'" if sso_user else "")
    err = f"<div class='err'>{html.escape(error)}</div>" if error else ""
    sso = f"CAI 로그인 사용자: <b>{html.escape(sso_user)}</b>" if sso_user else "CAI SSO 헤더 없음 (로컬 실행)"
    return _page(f"""
<h1>Impala 사용자 로그인</h1><div class='sub'>{sso}<br>입력한 LDAP 계정 권한으로 Agent 쿼리가 실행됩니다.</div>
<form method='post' action='login' autocomplete='off'>
<label>LDAP ID</label><input name='username' {user_attr} required>
<label>Password</label><input name='password' type='password' required>
<button type='submit'>로그인 &amp; 세션 토큰 발급</button></form>{err}""")


def _sso_user(request: Request) -> str | None:
    v = request.headers.get(SSO_USER_HEADER)
    return v.strip() if v else None


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return _login_form(_sso_user(request))


@app.post("/login", response_class=HTMLResponse)
def login(request: Request, username: str = Form(...), password: str = Form(...)):
    username = username.strip()
    sso_user = _sso_user(request)
    if ENFORCE_SSO_USER_MATCH and sso_user and username.lower() != sso_user.lower():
        return _login_form(sso_user, f"CAI 로그인 사용자({sso_user})와 같은 ID만 사용할 수 있습니다.")
    if limiter.blocked(username):
        return _login_form(sso_user, "로그인 실패가 많아 5분간 잠겼습니다.")
    try:
        backend().verify(username, password)
    except AuthError:
        limiter.fail(username)
        log.warning("login failed user=%s sso_user=%s", username, sso_user)
        return _login_form(sso_user, "ID 또는 비밀번호가 올바르지 않습니다.")
    except Exception as e:
        log.exception("impala connection error during login")
        return _login_form(sso_user, f"Impala 연결 오류: {e}")
    limiter.reset(username)
    token, exp = store.create(username, password)
    log.info("login ok user=%s sso_user=%s", username, sso_user)
    exp_s = time.strftime("%Y-%m-%d %H:%M", time.localtime(exp))
    return _page(f"""
<h1>세션 토큰 발급 완료</h1>
<div class='meta'>사용자: <b>{html.escape(username)}</b><br>만료: {exp_s} (미사용 {store.idle // 60}분 후 자동 만료)</div>
<label>Agent Studio 워크플로 입력 <code>impala_session</code> 에 붙여넣으세요</label>
<div class='tok' id='t'>{token}</div>
<button onclick="navigator.clipboard.writeText(document.getElementById('t').innerText);this.innerText='복사됨'">
토큰 복사</button>
<form method='post' action='logout'><input type='hidden' name='token' value='{token}'>
<button class='sec' type='submit'>로그아웃 (토큰 폐기)</button></form>""")


@app.post("/logout", response_class=HTMLResponse)
def logout(request: Request, token: str = Form(...)):
    store.revoke(token)
    return _login_form(_sso_user(request), "로그아웃 되었습니다. 토큰이 폐기되었습니다.")


@app.get("/healthz")
def healthz():
    return {"ok": True}


# ------------------------------------------------------------ machine API
def require_gateway_key(x_gateway_key: str = Header(default="")):
    expected = os.getenv("GATEWAY_SHARED_SECRET", "")
    if not expected:
        raise HTTPException(503, "GATEWAY_SHARED_SECRET is not configured on the gateway")
    if not hmac.compare_digest(x_gateway_key, expected):
        raise HTTPException(401, "Invalid gateway key")


def require_issuer_key(x_issuer_key: str = Header(default="")):
    expected = os.getenv("SSO_ISSUER_SECRET", "")
    if not expected or expected == os.getenv("GATEWAY_SHARED_SECRET", ""):
        raise HTTPException(503, "SSO_ISSUER_SECRET is missing or equal to GATEWAY_SHARED_SECRET")
    if not hmac.compare_digest(x_issuer_key, expected):
        raise HTTPException(401, "Invalid issuer key")


class IssueBody(BaseModel):
    username: str


@app.post("/api/issue", dependencies=[Depends(require_issuer_key)])
def issue(body: IssueBody):
    user = body.username.strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._\-]{0,127}", user):
        raise HTTPException(400, "Unsupported username")
    token, exp = store.create_delegated(user, int(os.getenv("SSO_TOKEN_MINUTES", "30")) * 60)
    log.info("sso token issued user=%s", user)
    return {"token": token, "expires_at": int(exp)}


class TokenBody(BaseModel):
    token: str


class ExecuteBody(TokenBody):
    sql: str


def _resolve(token: str) -> tuple[str, str | None, float]:
    s = store.resolve(token)
    if not s:
        raise HTTPException(401, "Impala session token is invalid or expired. Ask the user to log in again.")
    return s


@app.post("/api/whoami", dependencies=[Depends(require_gateway_key)])
def whoami(body: TokenBody):
    user, _, exp = _resolve(body.token)
    return {"username": user, "expires_at": int(exp)}


_dates_cache: tuple[float, dict] = (0.0, {})


def _dates(run) -> dict:
    """Real dates for the agent, which otherwise guesses the year. Taken from Impala, so they match current_date() in SQL."""
    global _dates_cache
    if time.time() - _dates_cache[0] < 300:
        return {"dates": _dates_cache[1]}
    try:
        today = dt.date.fromisoformat(str(run("SELECT CAST(current_date() AS STRING)")["rows"][0][0])[:10])
    except Exception as e:  # never fail a query because of this
        log.warning("current date not available: %s", type(e).__name__)
        return {}
    first = today.replace(day=1)
    last_end = first - dt.timedelta(days=1)
    _dates_cache = (time.time(), {
        "today": str(today), "this_month_starts": str(first),
        "last_month": f"{last_end.replace(day=1)} ~ {last_end}",
        "note": "Actual dates. Use them when you state a period in the answer; never guess the year.",
    })
    return {"dates": _dates_cache[1]}


@app.post("/api/execute", dependencies=[Depends(require_gateway_key)])
def execute(body: ExecuteBody):
    user, password, _ = _resolve(body.token)
    try:
        sql = check_read_only(body.sql)
    except QueryRejected as e:
        raise HTTPException(400, str(e))

    def run(statement: str):
        if password is None:
            return backend().run_as(user, statement, MAX_ROWS)
        return backend().run(user, password, statement, MAX_ROWS)

    t0 = time.time()
    try:
        result = run(sql)
    except AuthError:
        if password is None:
            raise HTTPException(503, "Impala rejected the gateway service account.")
        store.revoke(body.token)  # password changed / locked in LDAP
        raise HTTPException(401, "LDAP authentication failed. Session revoked; ask the user to log in again.")
    except Exception as e:
        log.info("query error user=%s sql=%r err=%s", user, sql[:500], e)
        raise HTTPException(422, f"Query failed: {e}")
    log.info("query ok user=%s rows=%d %.2fs sql=%r", user, result["row_count"], time.time() - t0, sql[:500])
    return {"username": user, **_dates(run), **result}


class CatalogBody(TokenBody):
    keywords: str = ""
    database: str = ""
    table: str = ""


def _catalog(action: str, body: CatalogBody, call):
    """Run a catalog lookup; every visibility check inside runs in Impala as the token's user."""
    user, password, _ = _resolve(body.token)

    def run(sql: str):
        if password is None:
            return backend().run_as(user, sql, 100_000)
        return backend().run(user, password, sql, 100_000)

    t0 = time.time()
    try:
        result = call(user, run)
    except NotConfigured as e:
        raise HTTPException(503, str(e))
    except (CatalogError, QueryRejected) as e:
        log.info("catalog %s failed user=%s err=%s", action, user, e)
        raise HTTPException(422, str(e))
    except AuthError:
        raise HTTPException(503, "Impala rejected the account used for the permission check.")
    except Exception as e:
        log.exception("catalog %s error user=%s", action, user)
        raise HTTPException(500, f"Catalog lookup failed ({type(e).__name__}). See the gateway log.")
    log.info("catalog %s ok user=%s %.2fs", action, user, time.time() - t0)
    return {**_dates(run), **result}


@app.post("/api/catalog/search", dependencies=[Depends(require_gateway_key)])
def catalog_search(body: CatalogBody):
    return _catalog("search", body, lambda u, run: catalog.search(u, body.keywords, body.database, run))


@app.post("/api/catalog/tables", dependencies=[Depends(require_gateway_key)])
def catalog_tables(body: CatalogBody):
    return _catalog("tables", body, lambda u, run: catalog.tables(u, body.table, run))


@app.post("/api/catalog/lineage", dependencies=[Depends(require_gateway_key)])
def catalog_lineage(body: CatalogBody):
    return _catalog("lineage", body, lambda u, run: catalog.lineage(u, body.table, run))


@app.post("/api/catalog/access", dependencies=[Depends(require_gateway_key)])
def catalog_access(body: CatalogBody):
    return _catalog("access", body, lambda u, run: catalog.access(u, body.table, run))


def main():
    """Local run: `uv run impala-gateway`. In CAI use cai/launch_gateway.py."""
    import uvicorn

    host = os.getenv("GATEWAY_HOST", "127.0.0.1")
    port = int(os.getenv("CDSW_APP_PORT") or os.getenv("GATEWAY_PORT", "8090"))
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
