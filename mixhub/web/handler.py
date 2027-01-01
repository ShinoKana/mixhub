"""Loopback HTTP API over `Hub`: static files, reads, pin and rename; with `web_control` also messages and keys (`control.py`)."""
from __future__ import annotations

import hashlib
import http.server
import json
import os
import re
import subprocess
import urllib.parse
import zlib

from mixhub.core import paths
from mixhub.hub.constants import TOOLS
from mixhub.hub.shell import run
from mixhub.hub.util import clean_hostname
from mixhub.web.control import Refused
from mixhub.web.delta import Deltas
from mixhub.web.rows import web_conversation, web_rows


STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/style.css": ("style.css", "text/css; charset=utf-8"),
          **{f"/{name}": (name, "text/javascript; charset=utf-8") for name in ("settings.js", "markdown.js", "control.js", "sw.js", "app.js")},
          "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"), "/icon.png": ("icon.png", "image/png")}


def machines_summary(hub) -> list:
    """CPU / memory of each machine for the sidebar's two text lines: configured peers first (from the poll cache the
    sidebar process keeps filling; this server never polls, so a peer shows `stale` when no sidebar is running), then this
    one. Display fields only: no ssh alias, ticks or sessions."""
    from mixhub.move import peers
    out = []
    try:
        for p in peers.load_peers():
            st = peers.machine_status(peers.read_cached(p["name"]))
            out.append({"name": p["name"], "local": False, "status": st["state"],
                        "ageSec": None if st.get("age") is None else int(st["age"]), "cpuPercent": st.get("cpu"),
                        "memoryUsedMiB": st.get("used"), "memoryTotalMiB": st.get("total"), "pressure": st.get("pressure")})
    except Exception:  # noqa: BLE001  (a broken peer cache never takes the session list down)
        out = []
    try:
        m = hub.get_system_resource_metrics()
        out.append({"name": "Local", "local": True, "status": "ok", "ageSec": 0, "cpuPercent": m.get("sysCpuPercent"),
                    "memoryUsedMiB": m.get("sysMemoryUsedMB"), "memoryTotalMiB": m.get("sysMemoryTotalMB"),
                    "pressure": m.get("sysMemoryPressureLevel")})
    except Exception:  # noqa: BLE001
        pass
    return out


DELTAS = Deltas()


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "AgentSessionHub/1"

    def log_message(self, fmt, *args):
        pass  # URLs and session names stay out of logs.

    def from_remote_user(self, host):
        """`web_remote` in Preferences: one address `tailscale serve` publishes, for one Tailscale account. Serve sets the
        login header itself and drops one sent by the client; the server only listens on loopback."""
        remote = getattr(self.server, "remote", None)
        if not isinstance(remote, dict) or not (remote.get("host") and remote.get("user")):
            return False
        return host == remote["host"] and self.headers.get("Tailscale-User-Login") == remote["user"]

    def control(self):
        return getattr(self.server, "control", None)

    def allowed(self, write=False):
        host = self.headers.get("Host", "")
        local = {"127.0.0.1:" + str(self.server.server_port), "localhost:" + str(self.server.server_port)}
        if host in local:
            origins = {"http://" + h for h in local}
        elif self.from_remote_user(host):
            origins = {"https://" + host}
        else:
            return False
        origin = self.headers.get("Origin")
        if origin and origin not in origins:
            return False
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            # A link from another site (chat, notification) may open the page itself; it can't read the response,
            # and everything the page then loads is same-origin.
            page = urllib.parse.urlsplit(getattr(self, "path", "")).path in ("/", "/index.html")
            return page and not write and self.headers.get("Sec-Fetch-Mode") == "navigate"
        return not write or self.headers.get("Content-Type", "").split(";")[0] == "application/json"

    def response_headers(self, status=200, content_type="application/json; charset=utf-8", length=None, gzip=False, etag=""):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        # The page's own files may be kept a minute, then are asked for by their tag; session data is never kept
        self.send_header("Cache-Control", "private, max-age=60" if etag else "no-store")
        if etag:
            self.send_header("ETag", etag)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        if gzip:
            self.send_header("Content-Encoding", "gzip")
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.end_headers()

    def packer(self):
        """A gzip compressor when the browser takes one: most of the wait on a phone is the line."""
        return zlib.compressobj(6, wbits=31) if "gzip" in self.headers.get("Accept-Encoding", "") else None

    def send_file(self, data, content_type):
        etag = '"%s"' % hashlib.blake2b(data, digest_size=9).hexdigest()
        if etag in self.headers.get("If-None-Match", ""):  # a proxy may have made it weak: W/"…"
            return self.response_headers(304, content_type, etag=etag)
        packer = None if content_type.startswith("image/") else self.packer()
        if packer:
            data = packer.compress(data) + packer.flush()
        self.response_headers(content_type=content_type, length=len(data), gzip=packer is not None, etag=etag)
        self.wfile.write(data)

    def send_json(self, value, status=200):
        packer = self.packer()
        self.response_headers(status, gzip=packer is not None)
        write = (lambda data: self.wfile.write(packer.compress(data))) if packer else self.wfile.write
        # Avoid a second multi-megabyte string/bytes copy for the session index.
        parts, size = [], 0
        for part in json.JSONEncoder(ensure_ascii=False).iterencode(value):
            parts.append(part)
            size += len(part)
            if size > 16384:
                write("".join(parts).encode())
                parts, size = [], 0
        if parts:
            write("".join(parts).encode())
        if packer:
            self.wfile.write(packer.flush())

    def do_GET(self):
        try:
            if not self.allowed():
                return self.send_json({"error": "Local same-origin access required"}, 403)
            url = urllib.parse.urlsplit(self.path)
            if url.path == "/api/health":
                try:
                    rss_kb = int(run(["ps", "-o", "rss=", "-p", str(os.getpid())], timeout=1).strip() or 0)
                    rss_mb = round(rss_kb / 1024, 1)
                except Exception:
                    rss_mb = 0.0
                return self.send_json({"ok": True, "service": "agent-session-hub", "brand": "MixHub", "hostname": clean_hostname(), "pid": os.getpid(), "rss_mb": rss_mb})
            if url.path == "/api/quota":
                from mixhub.tui.quota import get_cli_quota_metrics
                return self.send_json({"items": get_cli_quota_metrics()})
            if url.path == "/api/sessions":
                query = urllib.parse.parse_qs(url.query)
                data = self.server.hub.listing(query)
                data["version"], data["sessions"] = DELTAS.pack(web_rows(self.server.hub, data["sessions"]), query.get("have", [""])[0])
                data["canWrite"] = self.control() is not None
                data["machines"] = machines_summary(self.server.hub)
                return self.send_json(data)
            match = re.fullmatch(r"/api/sessions/(" + "|".join(TOOLS) + r")/([^/]+)", url.path)
            if match:
                session = self.server.hub.get(match[1], urllib.parse.unquote(match[2]))
                query = urllib.parse.parse_qs(url.query)
                data = web_conversation(self.server.hub, session, query.get("tail", [""])[0], "brief" in query)
                data["version"], data["messages"] = DELTAS.pack(data["messages"], query.get("have", [""])[0])
                return self.send_json(data)
            match = re.fullmatch(r"/api/sessions/(" + "|".join(TOOLS) + r")/([^/]+)/screen", url.path)
            if match and self.control():
                return self.send_json(self.control().screen(self.server.hub.get(match[1], urllib.parse.unquote(match[2]))))
            if url.path == "/i18n.js":
                from mixhub.i18n import web_script

                return self.send_file(web_script().encode(), "text/javascript; charset=utf-8")
            if url.path == "/favicon.ico":
                self.response_headers(204, length=0)
                return
            if url.path in STATIC:
                name, mime = STATIC[url.path]
                with open(os.path.join(paths.WEB_STATIC_DIR, name), "rb") as f:
                    return self.send_file(f.read(), mime)
            self.send_json({"error": "Not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Refused as exc:
            self.send_json({"ok": False, "code": exc.code, "error": str(exc)}, 409)
        except KeyError as exc:
            self.send_json({"error": str(exc)}, 404)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            self.send_json({"error": str(exc)}, 500)

    def do_POST(self):
        try:
            if not self.allowed(write=True):
                return self.send_json({"error": "Local JSON requests only"}, 403)
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0 or length > 16384:
                return self.send_json({"error": "Request too large"}, 413)
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("Expected JSON object")
            path = urllib.parse.urlsplit(self.path).path
            match = re.fullmatch(r"/api/sessions/(" + "|".join(TOOLS) + r")/([^/]+)/(rename|pin|send|key)", path)
            if not match or (match[3] in ("send", "key") and not self.control()):
                raise KeyError("Not found")
            if match[3] in ("send", "key"):
                extra = set(body) - ({"text", "id"} if match[3] == "send" else {"key", "menu"})
                if extra:  # an option taken for granted but ignored (an old client's `dry_run`) would type for real
                    raise ValueError("Unknown field: " + ", ".join(sorted(extra)))
                session = self.server.hub.get(match[1], urllib.parse.unquote(match[2]), force=True)
                if match[3] == "send":
                    return self.send_json(self.control().send(session, body.get("text"), body.get("id", "")))
                return self.send_json(self.control().press(session, body.get("key"), body.get("menu", "")))
            self.send_json(self.server.hub.action(match[1], urllib.parse.unquote(match[2]), match[3], body))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Refused as exc:
            self.send_json({"ok": False, "code": exc.code, "error": str(exc)}, 409)
        except KeyError as exc:
            self.send_json({"error": str(exc)}, 404)
        except (ValueError, TypeError) as exc:
            self.send_json({"error": str(exc)}, 400)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            self.send_json({"error": str(exc)}, 500)
