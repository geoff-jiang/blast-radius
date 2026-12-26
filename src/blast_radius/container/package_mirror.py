"""The build sandbox's only way out: a read-only window onto PyPI.

It is a mirror and not a tunnel. The sandbox never holds a connection to
anything outside, so it cannot use an allowed host to reach another one, and
nothing it sends is forwarded except a checked path and a few safe headers.
"""
import http.client
import http.server
import re
import shutil
import ssl
import sys
import time

ROUTES = [
    (re.compile(r"/simple/[A-Za-z0-9._-]+/"), "pypi.org"),
    (re.compile(r"/packages/[A-Za-z0-9._+!%/-]+"), "files.pythonhosted.org"),
]
REQUEST_HEADERS = ["Accept", "Range", "If-None-Match"]
RESPONSE_HEADERS = ["Content-Type", "Content-Range", "Accept-Ranges", "ETag",
                    "Cache-Control", "Last-Modified"]
TLS = ssl.create_default_context(cafile=sys.argv[1] if len(sys.argv) > 1 else None)


def upstream_for(path):
    if ".." in path or "%2e" in path.lower():
        return None
    for pattern, host in ROUTES:
        if pattern.fullmatch(path):
            return host
    return None


class Mirror(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 120

    def do_GET(self):
        host = upstream_for(self.path)
        if host is None:
            self.send_error(403)
            return
        headers = {h: self.headers[h] for h in REQUEST_HEADERS if self.headers[h]}
        headers.update({"Accept-Encoding": "identity", "User-Agent": "package-mirror"})
        conn = http.client.HTTPSConnection(host, timeout=60, context=TLS)
        try:
            conn.request(self.command, self.path, headers=headers)
            reply = conn.getresponse()
        except (OSError, http.client.HTTPException) as exc:
            conn.close()
            print("upstream error: %r" % exc, flush=True)
            self.send_error(502)
            return
        try:
            self.relay(reply)
        finally:
            conn.close()

    do_HEAD = do_GET

    def relay(self, reply):
        body = None
        length = reply.getheader("Content-Length")
        if self.path.startswith("/simple/") and self.command == "GET":
            body = reply.read().replace(b"https://files.pythonhosted.org/", b"/")
            length = str(len(body))
        self.send_response(reply.status)
        for name in RESPONSE_HEADERS:
            if reply.getheader(name):
                self.send_header(name, reply.getheader(name))
        location = reply.getheader("Location")
        if location and upstream_for(location):
            self.send_header("Location", location)
        if length is not None:
            self.send_header("Content-Length", length)
        else:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        if body is not None:
            self.wfile.write(body)
        elif self.command == "GET":
            shutil.copyfileobj(reply, self.wfile, 1 << 16)


def check():
    """Return what is wrong with the way to PyPI, or None."""
    for attempt in range(3):
        time.sleep(attempt)
        conn = http.client.HTTPSConnection("pypi.org", timeout=20, context=TLS)
        try:
            conn.request("HEAD", "/simple/pip/", headers={"User-Agent": "package-mirror"})
            conn.getresponse().read()
            return None
        except ssl.SSLCertVerificationError as exc:
            return "certificate not trusted: %s" % exc
        except (OSError, http.client.HTTPException) as exc:
            problem = "unreachable: %r" % exc
        finally:
            conn.close()
    return problem


if __name__ == "__main__":
    wrong = check()
    if wrong:
        print(wrong, flush=True)
        sys.exit(1)
    server = http.server.ThreadingHTTPServer(("0.0.0.0", 8080), Mirror)
    print("ready", flush=True)
    server.serve_forever()
