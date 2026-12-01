#!/usr/bin/env python3
"""HTTP API & LAN Web UI server for NodeSeek DM Archive (Python stdlib only)."""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import signal
import sys
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from db import ArchiveDB, normalize_site

APP_DIR = Path(__file__).resolve().parent
INDEX_HTML_PATH = APP_DIR / "index.html"
USERSCRIPT_TEMPLATE_PATH = APP_DIR / "userscript" / "nodeseek-dm-archive.user.js"

MAX_BODY_BYTES = 5 * 1024 * 1024
SESSION_TTL_SECONDS = 7 * 24 * 3600
TICKET_TTL_SECONDS = 60
TICKET_MAX_USES = 3
LOGIN_WINDOW_SECONDS = 300
LOGIN_MAX_FAILURES = 10

RE_CONV_MESSAGES = re.compile(r"^/api/conversations/(\d+)/messages$")
RE_CONV_REMARK = re.compile(r"^/api/conversations/(\d+)/remark$")


class LoginRateLimiter:
    def __init__(self, max_failures: int = LOGIN_MAX_FAILURES, window_sec: int = LOGIN_WINDOW_SECONDS) -> None:
        self.max_failures = max_failures
        self.window_sec = window_sec
        self._lock = threading.Lock()
        self._failures: Dict[str, List[float]] = {}

    def _prune(self, ip: str, now: float) -> List[float]:
        cutoff = now - self.window_sec
        entries = [t for t in self._failures.get(ip, []) if t > cutoff]
        if entries:
            self._failures[ip] = entries
        else:
            self._failures.pop(ip, None)
        return entries

    def is_blocked(self, ip: str) -> bool:
        with self._lock:
            return len(self._prune(ip, time.monotonic())) >= self.max_failures

    def record_failure(self, ip: str) -> None:
        with self._lock:
            now = time.monotonic()
            entries = self._prune(ip, now)
            entries.append(now)
            self._failures[ip] = entries

    def clear(self, ip: str) -> None:
        with self._lock:
            self._failures.pop(ip, None)


class ShortLivedTickets:
    """Short-lived download tickets for Tampermonkey .user.js one-click install.

    Allows up to `max_uses` fetches within `ttl_sec` so browser navigation and
    Tampermonkey's extension-side fetch do not race each other on public/CDN links.
    """

    def __init__(self, ttl_sec: int = TICKET_TTL_SECONDS, max_uses: int = TICKET_MAX_USES) -> None:
        self.ttl_sec = ttl_sec
        self.max_uses = max_uses
        self._lock = threading.Lock()
        self._tickets: Dict[str, Tuple[float, int]] = {}

    def issue(self) -> str:
        now = time.monotonic()
        ticket = secrets.token_urlsafe(24)
        with self._lock:
            self._tickets = {k: v for k, v in self._tickets.items() if v[0] > now and v[1] > 0}
            self._tickets[ticket] = (now + self.ttl_sec, self.max_uses)
        return ticket

    def consume(self, ticket: str) -> bool:
        if not ticket:
            return False
        now = time.monotonic()
        with self._lock:
            self._tickets = {k: v for k, v in self._tickets.items() if v[0] > now and v[1] > 0}
            entry = self._tickets.get(ticket)
            if entry is None:
                return False
            exp, remaining = entry
            if remaining <= 1:
                self._tickets.pop(ticket, None)
            else:
                self._tickets[ticket] = (exp, remaining - 1)
            return True


class ArchiveApp:
    def __init__(
        self,
        db: ArchiveDB,
        archive_token: str,
        session_secret: str,
        public_url: str,
        index_html_path: Path = INDEX_HTML_PATH,
        userscript_template_path: Path = USERSCRIPT_TEMPLATE_PATH,
    ) -> None:
        if not archive_token:
            raise ValueError("ARCHIVE_TOKEN must not be empty")
        self.db = db
        self.archive_token = archive_token
        self.session_secret = (session_secret or archive_token).encode("utf-8")
        self.public_url = public_url.rstrip("/")
        self.index_html_path = index_html_path
        self.userscript_template_path = userscript_template_path
        self.rate_limiter = LoginRateLimiter()
        self.tickets = ShortLivedTickets()

    def verify_master_token(self, candidate: str) -> bool:
        if not candidate:
            return False
        return hmac.compare_digest(candidate.encode("utf-8"), self.archive_token.encode("utf-8"))

    def make_session_token(self) -> str:
        exp = int(time.time()) + SESSION_TTL_SECONDS
        nonce = secrets.token_hex(12)
        payload = f"sess.{exp}.{nonce}"
        sig = hmac.new(self.session_secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{payload}.{sig}"

    def verify_session_token(self, candidate: str) -> bool:
        if not candidate or not candidate.startswith("sess."):
            return False
        parts = candidate.split(".")
        if len(parts) != 4:
            return False
        prefix, exp_str, nonce, sig = parts
        try:
            exp = int(exp_str)
        except ValueError:
            return False
        if exp < int(time.time()):
            return False
        payload = f"{prefix}.{exp_str}.{nonce}"
        expected = hmac.new(self.session_secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)

    def render_userscript(self) -> str:
        tpl = self.userscript_template_path.read_text(encoding="utf-8")
        rendered = tpl.replace('"__ARCHIVE_API_BASE__"', json.dumps(self.public_url))
        rendered = rendered.replace('"__ARCHIVE_TOKEN__"', json.dumps(self.archive_token))
        host = (urllib.parse.urlsplit(self.public_url).hostname or "").strip()
        placeholder_line = "// @connect      __ARCHIVE_CONNECT_HOST__"
        if host and host not in ("127.0.0.1", "localhost") and re.fullmatch(r"[A-Za-z0-9._:-]+", host):
            rendered = rendered.replace(placeholder_line, f"// @connect      {host}")
        else:
            rendered = rendered.replace(placeholder_line + "\n", "")
        return rendered


def make_handler(app: ArchiveApp):
    class ArchiveRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
            # Redact query strings (e.g., private DM search terms ?q= or ?ticket=) from logs
            safe_path = urllib.parse.urlsplit(getattr(self, "path", "") or "").path or "/"
            method = getattr(self, "command", "-") or "-"
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            sys.stderr.write(f"[{ts}] {self.client_ip()} \"{method} {safe_path}\" {code} {size}\n")

        def log_message(self, fmt: str, *args: Any) -> None:
            ts = time.strftime("%Y-%m-%d %H:%M:%S")
            sys.stderr.write(f"[{ts}] {self.client_ip()} {fmt % args}\n")

        def client_ip(self) -> str:
            peer = self.client_address[0] if self.client_address else ""
            is_trusted_proxy = False
            try:
                addr = ipaddress.ip_address(peer)
                is_trusted_proxy = addr.is_loopback or addr.is_private
            except ValueError:
                pass
            if is_trusted_proxy:
                xff = self.headers.get("X-Forwarded-For", "").strip()
                if xff:
                    return xff.split(",")[0].strip()
            return peer

        def _security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")

        def send_bytes(
            self,
            status: int,
            body: bytes,
            content_type: str,
            extra_headers: Optional[Dict[str, str]] = None,
        ) -> None:
            self.send_response(status)
            self._security_headers()
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def send_json(
            self,
            status: int,
            payload: Dict[str, Any],
            extra_headers: Optional[Dict[str, str]] = None,
        ) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers = {"Cache-Control": "no-store"}
            if extra_headers:
                headers.update(extra_headers)
            self.send_bytes(status, raw, "application/json; charset=utf-8", headers)

        def _is_authenticated(self) -> bool:
            # Origin-isolated header auth only (no cross-port cookies!)
            token = self.headers.get("X-Archive-Token", "").strip()
            if not token:
                auth_hdr = self.headers.get("Authorization", "").strip()
                if auth_hdr.lower().startswith("bearer "):
                    token = auth_hdr[7:].strip()
            if not token:
                return False
            return app.verify_master_token(token) or app.verify_session_token(token)

        def _require_auth(self) -> bool:
            if not self._is_authenticated():
                self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Unauthorized"})
                return False
            return True

        def _read_json_body(self) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return None, "Invalid Content-Length"
            if length < 0 or length > MAX_BODY_BYTES:
                return None, "Payload too large"
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                return None, f"Invalid JSON: {exc}"
            if not isinstance(data, dict):
                return None, "JSON body must be an object"
            return data, None

        def _parse_qs(self, parsed: urllib.parse.ParseResult) -> Dict[str, str]:
            qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
            return {k: v[0] for k, v in qs.items() if v}

        def _opt_int(self, val: Optional[str]) -> Optional[int]:
            if val is None or val == "":
                return None
            try:
                return int(val)
            except ValueError:
                return None

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            qs = self._parse_qs(parsed)

            if path == "/api/health":
                self.send_json(HTTPStatus.OK, {"ok": True, "service": "nodeseek-dm-archive"})
                return

            if path == "/api/auth/me":
                self.send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "authenticated": self._is_authenticated(),
                        "public_url": app.public_url,
                    },
                )
                return

            if path == "/" or path == "/index.html":
                if not app.index_html_path.exists():
                    self.send_bytes(HTTPStatus.NOT_FOUND, b"index.html missing", "text/plain; charset=utf-8")
                    return
                html_bytes = app.index_html_path.read_bytes()
                self.send_bytes(
                    HTTPStatus.OK,
                    html_bytes,
                    "text/html; charset=utf-8",
                    {"Cache-Control": "no-store"},
                )
                return

            if path == "/userscript/nodeseek-dm-archive.user.js":
                ticket = qs.get("ticket", "").strip()
                authorized = self._is_authenticated() or app.tickets.consume(ticket)
                if not authorized:
                    self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Unauthorized"})
                    return
                if not app.userscript_template_path.exists():
                    self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Userscript template missing"})
                    return
                script_bytes = app.render_userscript().encode("utf-8")
                self.send_bytes(
                    HTTPStatus.OK,
                    script_bytes,
                    "application/javascript; charset=utf-8",
                    {
                        "Cache-Control": "no-store",
                        "Content-Disposition": 'inline; filename="nodeseek-dm-archive.user.js"',
                    },
                )
                return

            if path == "/api/stats":
                if not self._require_auth():
                    return
                data = app.db.get_stats(
                    site=normalize_site(qs.get("site", "ns")),
                    owner_uid=self._opt_int(qs.get("owner_uid")),
                )
                self.send_json(HTTPStatus.OK, data)
                return

            if path == "/api/conversations":
                if not self._require_auth():
                    return
                limit = self._opt_int(qs.get("limit")) or 200
                offset = self._opt_int(qs.get("offset")) or 0
                data = app.db.list_conversations(
                    site=normalize_site(qs.get("site", "ns")),
                    owner_uid=self._opt_int(qs.get("owner_uid")),
                    query=qs.get("q", ""),
                    filter_mode=qs.get("filter", "all"),
                    limit=limit,
                    offset=offset,
                )
                self.send_json(HTTPStatus.OK, data)
                return

            m_msg = RE_CONV_MESSAGES.match(path)
            if m_msg:
                if not self._require_auth():
                    return
                peer_uid = int(m_msg.group(1))
                try:
                    data = app.db.get_thread(
                        peer_uid=peer_uid,
                        site=normalize_site(qs.get("site", "ns")),
                        owner_uid=self._opt_int(qs.get("owner_uid")),
                        query=qs.get("q", ""),
                    )
                except LookupError:
                    self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Conversation not found"})
                    return
                self.send_json(HTTPStatus.OK, data)
                return

            if path == "/api/search":
                if not self._require_auth():
                    return
                limit = self._opt_int(qs.get("limit")) or 100
                data = app.db.search_messages(
                    query=qs.get("q", ""),
                    site=normalize_site(qs.get("site", "ns")),
                    owner_uid=self._opt_int(qs.get("owner_uid")),
                    limit=limit,
                )
                self.send_json(HTTPStatus.OK, data)
                return

            if path == "/api/export":
                if not self._require_auth():
                    return
                fmt = qs.get("format", "json").lower()
                # Strictly validated site enum before building Content-Disposition filename
                safe_site = normalize_site(qs.get("site", "ns"))
                owner_uid = self._opt_int(qs.get("owner_uid"))
                peer_uid = self._opt_int(qs.get("peer_uid"))
                suffix = f"-uid{peer_uid}" if (peer_uid and peer_uid > 0) else "-all"
                date_tag = time.strftime("%Y%m%d")
                if fmt in ("md", "markdown"):
                    md = app.db.export_markdown(site=safe_site, owner_uid=owner_uid, peer_uid=peer_uid)
                    self.send_bytes(
                        HTTPStatus.OK,
                        md.encode("utf-8"),
                        "text/markdown; charset=utf-8",
                        {
                            "Cache-Control": "no-store",
                            "Content-Disposition": f'attachment; filename="nodeseek-dm-{safe_site}{suffix}-{date_tag}.md"',
                        },
                    )
                    return
                exported = app.db.export_data(site=safe_site, owner_uid=owner_uid, peer_uid=peer_uid)
                raw = json.dumps(exported, ensure_ascii=False, indent=2).encode("utf-8")
                self.send_bytes(
                    HTTPStatus.OK,
                    raw,
                    "application/json; charset=utf-8",
                    {
                        "Cache-Control": "no-store",
                        "Content-Disposition": f'attachment; filename="nodeseek-dm-{safe_site}{suffix}-{date_tag}.json"',
                    },
                )
                return

            self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            if path == "/api/auth/login":
                ip = self.client_ip()
                if app.rate_limiter.is_blocked(ip):
                    self.send_json(HTTPStatus.TOO_MANY_REQUESTS, {"ok": False, "error": "Too many failed attempts"})
                    return
                body, err = self._read_json_body()
                if err or body is None:
                    self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": err or "Bad request"})
                    return
                token = str(body.get("token", "")).strip()
                if not app.verify_master_token(token):
                    app.rate_limiter.record_failure(ip)
                    self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Invalid token"})
                    return
                app.rate_limiter.clear(ip)
                session_token = app.make_session_token()
                self.send_json(
                    HTTPStatus.OK,
                    {"ok": True, "session_token": session_token, "expires_in": SESSION_TTL_SECONDS},
                )
                return

            if path == "/api/auth/download-ticket":
                if not self._require_auth():
                    return
                ticket = app.tickets.issue()
                self.send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "ticket": ticket,
                        "url": f"/userscript/nodeseek-dm-archive.user.js?ticket={ticket}",
                        "expires_in": TICKET_TTL_SECONDS,
                    },
                )
                return

            if path == "/api/sync/list":
                if not self._require_auth():
                    return
                body, err = self._read_json_body()
                if err or body is None:
                    status = HTTPStatus.REQUEST_ENTITY_TOO_LARGE if err == "Payload too large" else HTTPStatus.BAD_REQUEST
                    self.send_json(status, {"ok": False, "error": err or "Bad request"})
                    return
                try:
                    result = app.db.sync_list(
                        owner_uid=body.get("owner_uid"),
                        items=body.get("items", []),
                        site=normalize_site(body.get("site", "ns")),
                        owner_name=body.get("owner_name", ""),
                        live_complete=bool(body.get("live_complete", True)),
                    )
                except ValueError as exc:
                    self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return
                self.send_json(HTTPStatus.OK, result)
                return

            if path == "/api/sync/thread":
                if not self._require_auth():
                    return
                body, err = self._read_json_body()
                if err or body is None:
                    status = HTTPStatus.REQUEST_ENTITY_TOO_LARGE if err == "Payload too large" else HTTPStatus.BAD_REQUEST
                    self.send_json(status, {"ok": False, "error": err or "Bad request"})
                    return
                try:
                    result = app.db.sync_thread(
                        owner_uid=body.get("owner_uid"),
                        peer_uid=body.get("peer_uid"),
                        messages=body.get("messages", []),
                        site=normalize_site(body.get("site", "ns")),
                        peer_name=body.get("peer_name", ""),
                        owner_name=body.get("owner_name", ""),
                    )
                except ValueError as exc:
                    self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return
                self.send_json(HTTPStatus.OK, result)
                return

            self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

        def do_PATCH(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path

            m_rem = RE_CONV_REMARK.match(path)
            if m_rem:
                if not self._require_auth():
                    return
                peer_uid = int(m_rem.group(1))
                body, err = self._read_json_body()
                if err or body is None:
                    self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": err or "Bad request"})
                    return
                try:
                    result = app.db.update_remark(
                        peer_uid=peer_uid,
                        remark=body.get("remark", ""),
                        site=normalize_site(body.get("site", "ns")),
                        owner_uid=body.get("owner_uid"),
                    )
                except LookupError:
                    self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Conversation not found"})
                    return
                except ValueError as exc:
                    self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return
                self.send_json(HTTPStatus.OK, result)
                return

            self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

    return ArchiveRequestHandler


def create_server(app: ArchiveApp, host: str, port: int) -> ThreadingHTTPServer:
    class ReusableThreadingHTTPServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    return ReusableThreadingHTTPServer((host, port), make_handler(app))


def main() -> None:
    token = os.environ.get("ARCHIVE_TOKEN", "").strip()
    if not token:
        sys.stderr.write("ERROR: ARCHIVE_TOKEN environment variable is required\n")
        sys.exit(2)
    session_secret = os.environ.get("SESSION_SECRET", "").strip() or token
    host = os.environ.get("ARCHIVE_BIND_HOST", "127.0.0.1").strip()
    port = int(os.environ.get("ARCHIVE_BIND_PORT", "18790"))
    public_url = os.environ.get("ARCHIVE_PUBLIC_URL", "http://127.0.0.1:8790").strip()
    db_path = os.environ.get("ARCHIVE_DB_PATH", str(APP_DIR / "data" / "nodeseek_dm.sqlite3")).strip()

    db = ArchiveDB(db_path)
    app = ArchiveApp(db=db, archive_token=token, session_secret=session_secret, public_url=public_url)
    httpd = create_server(app, host, port)

    def _shutdown(signum: int, _frame: Any) -> None:
        sys.stderr.write(f"Received signal {signum}, shutting down...\n")
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    sys.stderr.write(f"NodeSeek DM Archive listening on http://{host}:{port} (public: {public_url}, db: {db_path})\n")
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
