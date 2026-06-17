#!/usr/bin/env python3
"""Minimal archive + review server for ArduPilot DataFlash (.bin) logs.

PX4 Flight Review (the server the C++ uploader's `px4_flight_review` flavor targets,
including the ARK-OS local instance) only accepts ULog files: it validates the ULog
magic header and rejects anything else with HTTP 400. ArduPilot .bin logs are a
different binary format, so they can never be uploaded there. This server is the
.bin-native target for logloader's `bin_sink` flavor.

It is deliberately tiny and dependency-free (Python stdlib only, like the rest of the
project's "cooperate through the filesystem" design):

  GET  /                      -> 200 health check (used by ServerInterface::server_reachable)
  POST /upload?name=<file>    -> stores the raw request body as <store>/<file>, returns
                                 201 + Location: <review link for the stored log>
  GET  /logs/<file>           -> downloads a stored .bin, with permissive CORS so a
                                 browser-side viewer (plot.ardupilot.org / UAVLogViewer)
                                 can fetch it via XHR
  GET  /browse                -> HTML index of stored logs: each with a Download link and
                                 a "Review" link that opens it in the configured viewer

Review links use the viewer's remote-load mechanism: UAVLogViewer reads the log URL from
its own query string (`?file=<url>`), so a link is `<review_base_url>/?file=<.bin url>`.
The viewer fetches that URL cross-origin, which is why /logs responses set
Access-Control-Allow-Origin: *.
"""

import argparse
import html
import os
import signal
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import tomli

_should_exit = threading.Event()


def log(msg):
    print(msg, flush=True)


def resolve_config_path(cli_path):
    """Mirror the C++ config lookup: --config wins, else user override, else deb default."""
    if cli_path:
        return cli_path
    home = os.environ.get("HOME", "/tmp")
    user = os.path.join(home, ".config/ark/logloader/config.toml")
    default = "/opt/ark/share/logloader/config.toml"
    return user if os.path.exists(user) else default


def application_directory(config):
    """Mirror main.cpp / LogLoader: the writable data dir, trailing slash included."""
    home = os.environ.get("HOME", "/tmp")
    default_app_dir = os.path.join(home, ".local/share/ark/logloader") + "/"
    app_dir = config.get("application_directory", default_app_dir)
    if not app_dir.endswith("/"):
        app_dir += "/"
    return app_dir


def split_host_port(url, default_host="127.0.0.1", default_port=8000):
    """Parse the bind host/port out of the configured bin_server URL.

    The same `bin_server` key is the uploader's POST target and this server's bind
    address (one URL, no duplicate config). e.g. 'http://0.0.0.0:8000' -> ('0.0.0.0', 8000).
    """
    parts = urllib.parse.urlsplit(url if "://" in url else "http://" + url)
    return parts.hostname or default_host, parts.port or default_port


def safe_log_name(name):
    """Reduce an arbitrary name to a bare filename and require the .bin contract.

    Prevents path traversal (strips any directory components) and rejects anything that
    is not a single .bin file, so a stray request can't write outside the store.
    """
    base = os.path.basename(name or "")
    if not base or base != name or not base.endswith(".bin") or base.startswith("."):
        return None
    return base


class BinStore:
    """Owns the on-disk archive directory and the public/review URLs advertised for it."""

    def __init__(self, store_dir, public_url, review_base_url):
        self.store_dir = store_dir
        self.public_url = public_url.rstrip("/")
        self.review_base_url = review_base_url.rstrip("/")
        os.makedirs(self.store_dir, exist_ok=True)

    def file_url(self, name):
        return f"{self.public_url}/logs/{urllib.parse.quote(name)}"

    def review_url(self, name):
        # UAVLogViewer / plot.ardupilot.org read the log URL from their own query string.
        return f"{self.review_base_url}/?file={urllib.parse.quote(self.file_url(name), safe='')}"

    def list_logs(self):
        try:
            names = [n for n in os.listdir(self.store_dir) if n.endswith(".bin")]
        except OSError:
            return []
        return sorted(names, reverse=True)


class Handler(BaseHTTPRequestHandler):
    server_version = "logloader_binserver/1.0"

    @property
    def store(self):
        return self.server.bin_store

    def log_message(self, fmt, *args):
        log("%s - %s" % (self.address_string(), fmt % args))

    def _send(self, status, body=b"", content_type="text/plain", extra_headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if path == "/":
            self._send(200, "logloader_binserver OK\n")
        elif path == "/browse":
            self._send(200, self._browse_html(), content_type="text/html; charset=utf-8")
        elif path.startswith("/logs/"):
            self._serve_log(urllib.parse.unquote(path[len("/logs/"):]))
        else:
            self._send(404, "Not found\n")

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path != "/upload":
            self._send(404, "Not found\n")
            return

        query = urllib.parse.parse_qs(parsed.query)
        name = safe_log_name(query.get("name", [""])[0])
        if name is None:
            # 400 is treated as permanent by the uploader, which is correct here: a
            # malformed/missing filename will never succeed on retry.
            self._send(400, "Missing or invalid ?name=<LOG....bin>\n")
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0:
            self._send(400, "Empty body\n")
            return

        dest = os.path.join(self.store.store_dir, name)
        tmp = dest + ".part"
        try:
            remaining = length
            with open(tmp, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, 1 << 20))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
            if remaining != 0:
                os.remove(tmp)
                self._send(400, "Truncated upload\n")
                return
            os.replace(tmp, dest)  # atomic: a reader never sees a partial .bin
        except OSError as exc:
            self._send(500, f"Failed to store log: {exc}\n")
            return

        review = self.store.review_url(name)
        log(f"Stored {name} ({length} bytes) -> review: {review}")
        # Location carries the review link so the uploader logs a clickable URL on success.
        self._send(201, f"Stored {name}\n", extra_headers={"Location": review})

    def _serve_log(self, name):
        name = safe_log_name(name)
        if name is None:
            self._send(404, "Not found\n")
            return
        path = os.path.join(self.store.store_dir, name)
        if not os.path.isfile(path):
            self._send(404, "Not found\n")
            return
        try:
            size = os.path.getsize(path)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            # Permissive CORS so a browser-side viewer on another origin can fetch the log.
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.end_headers()
            if self.command == "HEAD":
                return
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(1 << 20)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except OSError:
            pass

    def _browse_html(self):
        rows = []
        for name in self.store.list_logs():
            safe = html.escape(name)
            rows.append(
                f'<tr><td>{safe}</td>'
                f'<td><a href="/logs/{urllib.parse.quote(name)}">Download</a></td>'
                f'<td><a href="{html.escape(self.store.review_url(name))}" '
                f'target="_blank" rel="noopener">Review</a></td></tr>'
            )
        body = "\n".join(rows) or '<tr><td colspan="3"><em>No logs yet</em></td></tr>'
        return (
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<title>logloader bin archive</title></head><body>"
            "<h1>ArduPilot log archive</h1>"
            "<table cellpadding='6'><tr><th>Log</th><th></th><th></th></tr>"
            f"{body}</table></body></html>"
        )


def _handle_signal(signum, frame):
    _should_exit.set()
    log("\nReceived signal, shutting down...")


def main():
    parser = argparse.ArgumentParser(
        description="Archive + review server for ArduPilot DataFlash (.bin) logs.")
    parser.add_argument("--config", help="Path to config.toml (overrides default lookup)")
    parser.add_argument("--host", help="Override bind host (default from bin_server URL)")
    parser.add_argument("--port", type=int, help="Override bind port (default from bin_server URL)")
    args = parser.parse_args()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    config_path = resolve_config_path(args.config)
    try:
        with open(config_path, "rb") as f:
            config = tomli.load(f)
    except (OSError, tomli.TOMLDecodeError) as exc:
        log(f"Failed to read config {config_path}: {exc}")
        return 1

    bin_server = config.get("bin_server", "http://127.0.0.1:8000")
    host, port = split_host_port(bin_server)
    host = args.host or host
    port = args.port or port

    # The URL embedded in review links. Defaults to bin_server, but override with
    # bin_server_public_url when the reviewing browser reaches this host by a different
    # address than the uploader does (e.g. logloader runs on a companion computer).
    public_url = config.get("bin_server_public_url", bin_server)
    review_base_url = config.get("review_base_url", "https://plot.ardupilot.org")

    store_dir = os.path.join(application_directory(config), "bin_store/logs")
    store = BinStore(store_dir, public_url, review_base_url)

    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.bin_store = store

    log(f"Serving .bin archive from {store_dir}")
    log(f"Listening on http://{host}:{port}  (browse: http://{host}:{port}/browse)")
    log(f"Review links via {store.review_base_url}")

    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()
    _should_exit.wait()
    httpd.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
