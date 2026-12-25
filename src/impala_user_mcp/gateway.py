"""CDP Login Gateway (runs as a CAI Application).

Browser (end user, behind CAI SSO):
    GET  /         connection test for the signed-in user, and settings for the CAI project's Owner and Admins
    *    /api/ui/* used by that page
    GET  /ldap     login form (username pre-filled from the CAI `Remote-User` header)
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
import secrets
import threading
import time
from contextlib import asynccontextmanager
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from fastapi import Depends, FastAPI, Form, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from . import project, settings
from .backends import AuthError, get_backend
from .catalog import Catalog, CatalogError, NotConfigured
from .sessions import LoginRateLimiter, SessionStore
from .settings import getenv
from .sql_guard import QueryRejected, check_read_only

log = logging.getLogger("impala_gateway")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


def _env_bool(name: str, default: str) -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "y"}


SSO_USER_HEADER = os.getenv("SSO_USER_HEADER", "Remote-User")
ENFORCE_SSO_USER_MATCH = _env_bool("ENFORCE_SSO_USER_MATCH", "true")
APP_NAME = "CDP Login Gateway"

_USERNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-]{0,127}")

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
    if getenv("ATLAS_URL"):
        threading.Thread(target=catalog.warm, daemon=True).start()  # keep all of Atlas in memory from the start
    yield


app = FastAPI(title=APP_NAME, docs_url=None, redoc_url=None, lifespan=_lifespan)


# ---------------------------------------------------------------- HTML pages
_CSS = """
body{font:15px/1.6 'Plus Jakarta Sans','Apple SD Gothic Neo','Malgun Gothic',sans-serif;background:#f4f4f8;margin:0;color:#14102e}
header{background:#0d0142;color:#fff;padding:18px 24px;font-weight:700}header a{color:inherit;text-decoration:none}
.card{max-width:460px;margin:6vh auto;background:#fff;border:1px solid #dcdbe6;border-radius:10px;padding:28px}
h1{font-size:20px;margin:0 0 6px}.sub{color:#5a5672;font-size:13px;margin-bottom:20px}
label{display:block;font-size:13px;margin:14px 0 6px}
input{width:100%;box-sizing:border-box;padding:10px;border:1px solid #8f8ca6;border-radius:6px;font:inherit}
input[readonly]{background:#f4f4f8}
button{margin-top:18px;width:100%;padding:11px;border:0;border-radius:6px;background:#4344d6;color:#fff;font:inherit;font-weight:600;cursor:pointer}
button.sec{background:#fff;color:#14102e;border:1px solid #8f8ca6}:focus-visible{outline:3px solid #ec622e;outline-offset:2px}
.err{background:#fdeceb;color:#8f1d14;padding:10px;border-radius:6px;font-size:13px;margin-top:12px}
.tok{font-family:monospace;font-size:13px;background:#0d0142;color:#fff;padding:12px;border-radius:6px;word-break:break-all;margin-top:8px}
.meta{font-size:13px;line-height:1.7}
"""
_HEADERS = {"Cache-Control": "no-store", "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer"}


def _page(body: str) -> HTMLResponse:
    return HTMLResponse(
        f"<!doctype html><html lang='ko'><head><meta charset='utf-8'>"
        f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{APP_NAME}</title><style>{_CSS}</style></head><body><header><a href='./'>{APP_NAME}</a></header><div class='card'>{body}</div></body></html>",
        headers=_HEADERS,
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
    v = request.headers.getlist(SSO_USER_HEADER)
    return v[0].strip() or None if len(v) == 1 else None  # two values: one of them did not come from CAI


@app.get("/ldap", response_class=HTMLResponse)
def ldap(request: Request):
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


# --------------------------------------------------------------- web page
_UI = (Path(__file__).parent / "ui.html").read_text("utf-8")


@app.get("/", response_class=HTMLResponse)
def index():
    nonce = secrets.token_urlsafe(16)
    csp = (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; "
           "img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
    return HTMLResponse(_UI.replace("__NONCE__", nonce), headers={**_HEADERS, "Content-Security-Policy": csp})


def ui_user(request: Request) -> str:
    """The person CAI signed in. API keys and other sites cannot use the page's API."""
    user = _sso_user(request)
    if not user or not _USERNAME.fullmatch(user):
        raise HTTPException(401, "CAI 로그인 사용자를 확인할 수 없습니다.")
    if request.headers.get("Authorization") or request.headers.get("X-Requested-With") != "cdp-login-gateway":
        raise HTTPException(403, "이 화면에서만 사용할 수 있습니다.")
    return user


def ui_admin(user: str = Depends(ui_user)) -> str:
    try:
        allowed = user in project.admins()
    except project.ProjectError as e:
        log.error("project permissions not read: %s", e)
        raise HTTPException(503, str(e))
    if not allowed:
        raise HTTPException(403, "설정은 CAI 프로젝트의 Owner와 Admin만 바꿀 수 있습니다.")
    return user


def _version() -> str:
    try:
        return version("impala-per-user-mcp")
    except PackageNotFoundError:
        return ""


@app.get("/api/ui/state")
def ui_state(user: str = Depends(ui_user)):
    admin, error = False, ""
    try:
        admin = user in project.admins()
    except project.ProjectError as e:
        log.error("project permissions not read: %s", e)
        error = str(e)
    out = {"user": user, "admin": admin, "admin_error": error, "version": _version(),
           "atlas": {"configured": bool(getenv("ATLAS_URL")), **catalog.status()}}
    if admin:
        out |= {"revision": settings.store.revision, "fields": settings.public()}
    return out


def _step(name: str, call) -> dict:
    t0 = time.time()
    try:
        ok, detail = True, call()
    except NotConfigured:
        ok, detail = None, "설정하지 않아 건너뛰었습니다"
    except AuthError:
        ok, detail = False, "서비스 계정의 ID 또는 비밀번호가 올바르지 않습니다"
    except Exception as e:
        ok, detail = False, str(e)[:400] or type(e).__name__
    return {"name": name, "ok": ok, "detail": detail, "ms": int((time.time() - t0) * 1000)}


def _check_impala(b, user: str) -> str:
    try:
        b.run_as(user, "SELECT 1", 1)  # also proves that effective_user() is this user
    except Exception as e:
        if re.search(r"\b401\b|unauthori[sz]ed|authentication|credentials", str(e), re.I):
            raise AuthError from e
        if isinstance(e, (AttributeError, OSError)):  # impyla hides a failed connection behind an AttributeError
            log.warning("impala not reachable: %s", e)
            raise RuntimeError("Impala에 연결하지 못했습니다. Coordinator 호스트와 포트를 확인하세요") from e
        raise
    return f"{user} 권한으로 접속했습니다"


class ChangeBody(BaseModel):
    changes: dict[str, str] = Field(default_factory=dict, max_length=50)
    resets: list[str] = Field(default_factory=list, max_length=50)
    revision: int = 0


@app.post("/api/ui/check")
def ui_check(body: ChangeBody, user: str = Depends(ui_admin)):
    """Try the values on the page without saving them."""
    try:
        with settings.draft(body.changes, body.resets):
            c = Catalog(*catalog._transports.values())
            return {"steps": [
                _step("Impala", lambda: _check_impala(get_backend(), user)),
                _step("Atlas", c.check_atlas),
                _step("Ranger", lambda: c.check_ranger(user)),
            ]}
    except settings.SettingsError as e:
        raise HTTPException(422, {"errors": e.errors})


@app.post("/api/ui/settings")
def ui_save(body: ChangeBody, user: str = Depends(ui_admin)):
    global _backend, catalog, _dates_cache
    try:
        changed = settings.save(body.changes, body.resets, body.revision)
    except settings.Conflict:
        raise HTTPException(409, "다른 곳에서 설정이 먼저 바뀌었습니다. 화면을 새로 고친 뒤 다시 바꿔 주세요.")
    except settings.SettingsError as e:
        raise HTTPException(422, {"errors": e.errors})
    except OSError as e:
        log.error("settings not saved: %s", e)
        raise HTTPException(500, "설정 파일을 저장하지 못했습니다. 게이트웨이 로그를 확인해 주세요.")
    log.info("settings changed by=%s names=%s", user, ",".join(changed))  # never the values
    groups = {settings.BY_NAME[n].group for n in changed}
    if "impala" in groups:
        _backend, _dates_cache = None, (0.0, {})
    if groups & {"impala", "catalog"}:  # the catalog can use the Impala service account
        catalog = Catalog(*catalog._transports.values())
        if getenv("ATLAS_URL"):
            threading.Thread(target=catalog.warm, daemon=True).start()
    return {"changed": changed, "revision": settings.store.revision}


@app.post("/api/ui/refresh")
def ui_refresh(user: str = Depends(ui_admin)):
    try:
        catalog.renew()
    except CatalogError as e:
        raise HTTPException(502, str(e))
    log.info("atlas renewed by=%s", user)
    return catalog.status()


@app.post("/api/ui/token/test")
def ui_token_test(user: str = Depends(ui_user)):
    """Issue a token for the signed-in user, use it the way the MCP does, and revoke it."""
    token = ""
    info: dict = {}

    def secrets_ok() -> str:
        a, b = getenv("GATEWAY_SHARED_SECRET"), getenv("SSO_ISSUER_SECRET")
        if not a or not b or a == b:
            raise RuntimeError("MCP 공유 비밀값과 SSO 발급 비밀값이 없거나 서로 같습니다")
        return "두 비밀값이 있고 서로 다릅니다"

    def issue_token() -> str:
        nonlocal token
        token, exp = store.create_delegated(user, int(getenv("SSO_TOKEN_MINUTES", "30")) * 60)
        info.update(token=token[:8] + "…" + token[-4:], expires_at=int(exp))
        return f"{getenv('SSO_TOKEN_MINUTES', '30')}분 동안 유효한 토큰을 발급했습니다"

    def resolve() -> str:
        owner = _resolve(token)[0]
        if owner != user:
            raise RuntimeError("토큰의 사용자가 로그인한 사용자와 다릅니다")
        return f"토큰의 사용자는 {owner}입니다"

    def databases() -> str:
        rows = backend().run_as(_resolve(token)[0], "SHOW DATABASES", 1000)["rows"]
        names = [str(r[0]) for r in rows]
        return f"{len(names)}개가 보입니다: " + ", ".join(names[:8]) + (" 외" if len(names) > 8 else "")

    def atlas() -> str:
        if not getenv("ATLAS_URL"):
            raise NotConfigured
        s = catalog.status()
        if not s["loaded"]:
            return catalog.check_atlas() + ". 전체 정보는 아직 읽는 중입니다"
        return f"테이블 {s['tables']}개, 컬럼 {s['columns']}개, 용어 {s['terms']}개를 보관하고 있습니다"

    try:
        steps = [_step("비밀값", secrets_ok), _step("토큰 발급", issue_token), _step("토큰 확인", resolve)]
        impala = _step("Impala 접속", lambda: _check_impala(backend(), user))
        steps.append(impala)
        if impala["ok"]:
            steps.append(_step("데이터베이스", databases))
        steps += [_step("Atlas", atlas), _step("Ranger", lambda: catalog.check_ranger(user))]
    finally:
        store.revoke(token)
    log.info("token test user=%s ok=%s", user, all(s["ok"] is not False for s in steps))
    return {"user": user, **info, "steps": steps}


# ------------------------------------------------------------ machine API
def require_gateway_key(x_gateway_key: str = Header(default="")):
    expected = getenv("GATEWAY_SHARED_SECRET", "")
    if not expected:
        raise HTTPException(503, "GATEWAY_SHARED_SECRET is not configured on the gateway")
    if not hmac.compare_digest(x_gateway_key, expected):
        raise HTTPException(401, "Invalid gateway key")


def require_issuer_key(x_issuer_key: str = Header(default="")):
    expected = getenv("SSO_ISSUER_SECRET", "")
    if not expected or expected == getenv("GATEWAY_SHARED_SECRET", ""):
        raise HTTPException(503, "SSO_ISSUER_SECRET is missing or equal to GATEWAY_SHARED_SECRET")
    if not hmac.compare_digest(x_issuer_key, expected):
        raise HTTPException(401, "Invalid issuer key")


class IssueBody(BaseModel):
    username: str


@app.post("/api/issue", dependencies=[Depends(require_issuer_key)])
def issue(body: IssueBody):
    user = body.username.strip()
    if not _USERNAME.fullmatch(user):
        raise HTTPException(400, "Unsupported username")
    token, exp = store.create_delegated(user, int(getenv("SSO_TOKEN_MINUTES", "30")) * 60)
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

    max_rows = int(getenv("MAX_ROWS", "1000"))

    def run(statement: str):
        if password is None:
            return backend().run_as(user, statement, max_rows)
        return backend().run(user, password, statement, max_rows)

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
