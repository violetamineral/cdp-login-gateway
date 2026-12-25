"""Gateway settings that can be changed on the web page without restarting the app.

Order of precedence: a value under test (draft) > saved on the page > environment variable > default.
Saved values live in SETTINGS_FILE (outside the source folder, mode 0600). Secrets in it are NOT encrypted:
anyone who can read the CAI project files can read them, exactly like the application's environment variables.
"""

import json
import logging
import os
import re
import tempfile
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("impala_gateway.settings")


@dataclass(frozen=True)
class Field:
    name: str
    group: str
    label: str
    default: str = ""
    kind: str = "text"  # text | host | url | path | int | user | list
    secret: bool = False
    help: str = ""
    low: int = 1
    high: int = 1


FIELDS = [
    Field("IMPALA_HOST", "impala", "Coordinator 호스트", kind="host", help="https:// 없이 호스트 이름만"),
    Field("IMPALA_PORT", "impala", "포트", "443", "int", low=1, high=65535),
    Field("IMPALA_HTTP_PATH", "impala", "HTTP 경로", "cliservice"),
    Field("IMPALA_DATABASE", "impala", "기본 데이터베이스", "default"),
    Field("IMPALA_SERVICE_USER", "impala", "서비스 계정", kind="user", help="위임(doAs)이 허용된 LDAP 계정"),
    Field("IMPALA_SERVICE_PASSWORD", "impala", "서비스 계정 비밀번호", secret=True),
    Field("IMPALA_CA_CERT", "impala", "CA 인증서 파일", kind="path", help="비우면 시스템 인증서 사용"),
    Field("IMPALA_TIMEOUT_SECONDS", "impala", "조회 제한 시간(초)", "120", "int", low=5, high=3600),
    Field("MAX_ROWS", "impala", "최대 조회 행 수", "1000", "int", low=1, high=100000),
    Field("ATLAS_URL", "catalog", "Atlas 주소", kind="url", help="비우면 Atlas를 사용하지 않음"),
    Field("RANGER_URL", "catalog", "Ranger 주소", kind="url", help="비우면 권한 조회를 사용하지 않음"),
    Field("CATALOG_USER", "catalog", "Atlas, Ranger 계정", kind="user", help="비우면 Impala 서비스 계정 사용"),
    Field("CATALOG_PASSWORD", "catalog", "Atlas, Ranger 비밀번호", secret=True, help="비우면 Impala 서비스 계정 사용"),
    Field("CATALOG_CA_BUNDLE", "catalog", "CA 인증서 파일", kind="path"),
    Field("RANGER_SERVICE", "catalog", "Ranger 서비스", "cm_hive"),
    Field("RANGER_TAG_SERVICE", "catalog", "Ranger 태그 서비스", "cm_tag"),
    Field("CATALOG_REFRESH_SECONDS", "catalog", "Atlas 새로 읽는 주기(초)", "3600", "int", low=60, high=86400),
    Field("CATALOG_TIMEOUT_SECONDS", "catalog", "응답 제한 시간(초)", "30", "int", low=1, high=300),
    Field("SSO_TOKEN_MINUTES", "token", "토큰 유효 시간(분)", "30", "int", low=1, high=1440),
    Field("GATEWAY_SHARED_SECRET", "token", "MCP 공유 비밀값", secret=True,
          help="바꾸면 Agent Studio MCP의 같은 값도 바꾸고 재배포해야 합니다"),
    Field("SSO_ISSUER_SECRET", "token", "SSO 발급 비밀값", secret=True,
          help="바꾸면 워크플로 앱의 같은 값도 바꿔야 합니다"),
]
BY_NAME = {f.name: f for f in FIELDS}
_draft: ContextVar[dict[str, str] | None] = ContextVar("draft", default=None)


class SettingsError(Exception):
    """errors: {field name: message}"""

    def __init__(self, errors: dict[str, str]) -> None:
        super().__init__("; ".join(f"{k}: {v}" for k, v in errors.items()))
        self.errors = errors


class Conflict(Exception):
    pass


def _path() -> Path:
    return Path(os.getenv("SETTINGS_FILE") or Path.home() / ".cdp-login-gateway" / "settings.json")


class _Store:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.saved: dict[str, str] = {}
        self.revision = 0
        self.load()

    def load(self) -> None:
        self.saved, self.revision = {}, 0
        try:
            raw = json.loads(_path().read_text("utf-8"))
            self.saved = {k: str(v) for k, v in raw["values"].items() if k in BY_NAME}
            self.revision = int(raw["revision"])
        except FileNotFoundError:
            pass
        except Exception as e:  # start with the environment variables rather than not at all
            log.error("settings file is not readable, using environment variables: %s", type(e).__name__)

    def write(self, values: dict[str, str]) -> None:
        path = _path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent)  # created with mode 0600
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"revision": self.revision + 1, "values": values}, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
        except BaseException:
            os.unlink(tmp)
            raise
        self.saved, self.revision = values, self.revision + 1


store = _Store()


def getenv(name: str, default: str = "") -> str:
    """Like os.getenv, but values set on the page win."""
    for source in (_draft.get(), store.saved):
        if source is not None and name in source:
            return source[name]
    return os.getenv(name, default)


def _source(name: str) -> str:
    return "saved" if name in store.saved else "env" if os.getenv(name) else "default"


def public() -> list[dict]:
    """Everything the settings page needs. Secret values never leave the gateway."""
    return [{"name": f.name, "group": f.group, "label": f.label, "help": f.help, "kind": f.kind, "secret": f.secret,
             "default": f.default, "source": _source(f.name), "is_set": bool(getenv(f.name, f.default)),
             "value": "" if f.secret else getenv(f.name, f.default)} for f in FIELDS]


def _check(f: Field, v: str) -> str | None:
    if re.search(r"[\x00-\x1f\x7f]", v):
        return "줄바꿈이나 제어 문자는 넣을 수 없습니다"
    if f.secret:
        if v != v.strip():
            return "앞뒤에 공백이 있습니다"
        if f.name in ("GATEWAY_SHARED_SECRET", "SSO_ISSUER_SECRET") and (len(v) < 16 or not v.isascii()):
            return "영문, 숫자로 16자 이상 넣어 주세요"
        return None
    if not v:
        return "값이 필요합니다" if f.default or f.name == "IMPALA_HOST" else None
    if f.kind == "int":
        if not re.fullmatch(r"\d{1,9}", v) or not f.low <= int(v) <= f.high:
            return f"{f.low}부터 {f.high} 사이의 숫자를 넣어 주세요"
    elif f.kind == "host" and not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9.\-]*[A-Za-z0-9])?", v):
        return "호스트 이름만 넣어 주세요. https://와 /는 뺍니다"
    elif f.kind == "url" and not re.fullmatch(r"https://[A-Za-z0-9.\-]+(:\d{1,5})?(/[A-Za-z0-9._\-/]*)?", v):
        return "https://로 시작하는 주소를 넣어 주세요"
    elif f.kind == "path" and not (v.startswith("/") and os.path.isfile(v)):
        return "이 경로에 파일이 없습니다"
    return None


def merge(changes: dict[str, str], resets: list[str]) -> dict[str, str]:
    """Saved values after the change. Raises SettingsError; nothing is written."""
    errors = {k: "바꿀 수 없는 항목입니다" for k in [*changes, *resets] if k not in BY_NAME}
    if errors:
        raise SettingsError(errors)
    values = {k: v for k, v in store.saved.items() if k not in resets}
    for k, v in changes.items():
        f = BY_NAME[k]
        v = v if f.secret else v.strip()
        if f.secret and not v and not k.startswith("CATALOG_"):
            errors[k] = "값이 필요합니다"
        elif (msg := _check(f, v)) and (v or not f.secret):
            errors[k] = msg
        values[k] = v
    get = lambda k: values.get(k, os.getenv(k, ""))  # noqa: E731
    if get("GATEWAY_SHARED_SECRET") and get("GATEWAY_SHARED_SECRET") == get("SSO_ISSUER_SECRET"):
        errors.setdefault("SSO_ISSUER_SECRET", "MCP 공유 비밀값과 달라야 합니다")
    if errors:
        raise SettingsError(errors)
    return values


def save(changes: dict[str, str], resets: list[str], revision: int) -> list[str]:
    """Returns the names whose effective value changed."""
    with store.lock:
        if revision != store.revision:
            raise Conflict
        before = {f.name: getenv(f.name, f.default) for f in FIELDS}
        store.write(merge(changes, resets))
        return [f.name for f in FIELDS if getenv(f.name, f.default) != before[f.name]]


@contextmanager
def draft(changes: dict[str, str], resets: list[str]):
    """Objects created inside this block use the changed values; nothing is saved."""
    values = merge(changes, resets)
    # a reset must reveal the environment variable, not the saved value
    values |= {k: os.getenv(k, BY_NAME[k].default) for k in resets if k not in values}
    token = _draft.set(values)
    try:
        yield
    finally:
        _draft.reset(token)
