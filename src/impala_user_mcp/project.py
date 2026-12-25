"""Who may change the settings: the CAI project's Owner and its collaborators with the Admin permission.

CAI is asked with the key it gives every running application, so there is no list to maintain here. Nobody is
an admin while CAI cannot be asked.
"""

import os
import time
from urllib.parse import urlsplit

import httpx

CACHE_SECONDS = 10  # one page load asks more than once; a removed admin loses access after this
_cache: tuple[float, frozenset] = (0.0, frozenset())


class ProjectError(Exception):
    pass


def _client() -> tuple[httpx.Client, str]:
    domain, key, pid = (os.getenv(n, "") for n in ("CDSW_DOMAIN", "CDSW_APIV2_KEY", "CDSW_PROJECT_ID"))
    if not (domain and key and pid):
        raise ProjectError("CAI 앱으로 실행하지 않아 프로젝트 권한을 확인할 수 없습니다.")
    scheme = urlsplit(os.getenv("CDSW_API_URL", "")).scheme or "https"
    client = httpx.Client(timeout=10, headers={"Authorization": f"Bearer {key}"}, verify=os.getenv("REQUESTS_CA_BUNDLE") or True)
    return client, f"{scheme}://{domain}/api/v2/projects/{pid}"


def _load() -> frozenset:
    names = set()
    client, url = _client()
    with client as c:
        def get(path: str, **params) -> dict:
            r = c.get(url + path, params=params)
            r.raise_for_status()
            return r.json()

        names.add(get("")["owner"]["username"])
        token = ""
        while True:
            page = get("/collaborators", page_size=100, **({"page_token": token} if token else {}))
            names |= {p["user"]["username"] for p in page.get("collaborators") or [] if p.get("permission") == "admin"}
            following = page.get("next_page_token") or ""
            if not following or following == token:
                return frozenset(n for n in names if n)
            token = following


def admins() -> frozenset:
    global _cache
    if time.monotonic() < _cache[0]:
        return _cache[1]
    try:
        found = _load()
    except httpx.HTTPStatusError as e:
        raise ProjectError(f"CAI에서 프로젝트 권한을 확인하지 못했습니다 (HTTP {e.response.status_code}).") from e
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise ProjectError(f"CAI에서 프로젝트 권한을 확인하지 못했습니다 ({type(e).__name__}).") from e
    _cache = (time.monotonic() + CACHE_SECONDS, found)
    return found
