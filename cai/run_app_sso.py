"""Start a deployed Agent Studio workflow app behind a small SSO proxy.

Browser -> CAI SSO (adds Remote-User) -> this proxy on $CDSW_APP_PORT -> original workflow app.
Only the kickoff request is changed: a short-lived token for the signed-in user, issued by the
login gateway, is added to the conversation context. Everything else is passed through untouched.

Env: GATEWAY_URL, SSO_ISSUER_SECRET, CAI_API_KEY (default CDSW_APIV2_KEY), GATEWAY_CA_BUNDLE (optional).
Keep "Allow Unauthenticated Access" OFF, or Remote-User cannot be trusted.
Only the standard library is used, so it runs in the Agent Studio runtime as is.
"""

import http.client
import json
import os
import re
import select
import signal
import socket
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KICKOFF = "/api/workflow/kickoff"
APP_PORT = int(os.getenv("SSO_INNER_PORT", "18100"))
HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "proxy-connection"}
TOKEN = re.compile(r"ius_[A-Za-z0-9_\-]+")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None  # a redirect means the CAI proxy wants a login: report it, never follow with the key


def issue_token(user):
    url = os.environ["GATEWAY_URL"].rstrip("/") + "/api/issue"
    headers = {"Content-Type": "application/json", "X-Issuer-Key": os.environ["SSO_ISSUER_SECRET"]}
    key = os.getenv("CAI_API_KEY") or os.getenv("CDSW_APIV2_KEY")
    if key:
        headers["Authorization"] = "Bearer " + key
    ctx = ssl.create_default_context(cafile=os.getenv("GATEWAY_CA_BUNDLE") or None)
    opener = urllib.request.build_opener(NoRedirect, urllib.request.HTTPSHandler(context=ctx))
    req = urllib.request.Request(url, json.dumps({"username": user}).encode(), headers)
    with opener.open(req, timeout=20) as r:
        return json.loads(r.read())["token"]


def add_token(body, token):
    """Put the token in inputs.context; strip any token the browser sent."""
    data = json.loads(body)
    inputs = data.get("inputs") if isinstance(data, dict) else None
    if not isinstance(inputs, dict):
        raise ValueError("unexpected kickoff format: no 'inputs' object")
    for k, v in inputs.items():
        if isinstance(v, str):
            inputs[k] = TOKEN.sub("[removed]", v)
    context = inputs.get("context") or ""
    if not isinstance(context, str):
        context = json.dumps(context, ensure_ascii=False)
    inputs["context"] = f"Impala session_token for this request: {token}\n{context}"
    return json.dumps(data, ensure_ascii=False).encode()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _fail(self, status, msg):
        print(f"[sso-proxy] {msg}", flush=True)
        out = json.dumps({"error": msg}, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def _handle(self):
        if self.headers.get("Upgrade", "").lower() == "websocket":
            return self._tunnel()
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            return self._fail(411, "Content-Length required")
        try:
            content_length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.close_connection = True
            return self._fail(400, "Invalid Content-Length")
        max_body = int(os.getenv("SSO_MAX_BODY_BYTES", str(10 * 1024 * 1024)))
        if content_length < 0 or content_length > max_body:
            self.close_connection = True
            return self._fail(413, "Request body too large")
        body = self.rfile.read(content_length)
        path = self.path.split("?")[0].rstrip("/")
        if self.command == "POST" and path == KICKOFF:
            user = (self.headers.get("Remote-User") or "").strip()
            if not user:
                return self._fail(401, "CAI 로그인 사용자를 확인할 수 없습니다.")
            try:
                body = add_token(body, issue_token(user))
            except urllib.error.HTTPError as e:
                return self._fail(502, f"사용자 토큰 발급 실패: gateway HTTP {e.code}")
            except Exception as e:
                return self._fail(502, f"사용자 토큰 발급 실패: {type(e).__name__}: {e}")
            print(f"[sso-proxy] kickoff user={user}", flush=True)
        conn = http.client.HTTPConnection("127.0.0.1", APP_PORT, timeout=600)
        try:
            conn.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
            for k, v in self.headers.items():
                if k.lower() not in HOP and k.lower() != "content-length":
                    conn.putheader(k, v)
            if body or self.command in ("POST", "PUT", "PATCH"):
                conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body or None)
            r = conn.getresponse()
        except OSError:
            conn.close()
            return self._fail(503, "워크플로 앱이 시작되는 중입니다. 잠시 후 다시 시도하세요.")
        try:
            self.send_response_only(r.status, r.reason)
            for k, v in r.getheaders():
                if k.lower() not in HOP:
                    self.send_header(k, v)
            bodyless = self.command == "HEAD" or r.status in (204, 304)
            chunked = not bodyless and r.getheader("Content-Length") is None
            if chunked:
                self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            while not bodyless:
                data = r.read1(65536)
                if not data:
                    break
                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data) if chunked else data)
                self.wfile.flush()
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
        except OSError:
            self.close_connection = True
        finally:
            conn.close()

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _handle

    def _tunnel(self):
        self.close_connection = True
        try:
            up = socket.create_connection(("127.0.0.1", APP_PORT), timeout=20)
        except OSError:
            return self._fail(503, "워크플로 앱이 시작되는 중입니다.")
        safe_headers = []
        for k, v in self.headers.items():
            if k.lower() in HOP:
                continue
            if "\r" in k or "\n" in k or "\r" in v or "\n" in v:
                up.close()
                return self._fail(400, "Invalid header")
            safe_headers.append(f"{k}: {v}")
        head = [self.requestline.strip()] + safe_headers
        up.sendall(("\r\n".join(head) + "\r\n\r\n").encode("latin-1"))
        pair = {up: self.connection, self.connection: up}
        try:
            while True:
                ready, _, _ = select.select(list(pair), [], [], 600)
                if not ready:
                    return
                for s in ready:
                    data = s.recv(65536)
                    if not data:
                        return
                    pair[s].sendall(data)
        except OSError:
            pass
        finally:
            up.close()


def main(original):
    env = dict(os.environ, CDSW_APP_PORT=str(APP_PORT))
    env.pop("SSO_ISSUER_SECRET", None)  # the workflow app itself never needs it
    child = subprocess.Popen([sys.executable, original], env=env)
    server = ThreadingHTTPServer(("127.0.0.1", int(os.environ["CDSW_APP_PORT"])), Handler)
    server.daemon_threads = True
    signal.signal(signal.SIGTERM, lambda *_: (child.terminate(), sys.exit(0)))
    import threading
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print("[sso-proxy] ready", flush=True)
    sys.exit(child.wait())


if __name__ == "__main__":
    main(sys.argv[1])
