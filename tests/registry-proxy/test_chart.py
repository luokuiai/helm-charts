"""Run with CADDY_BIN=/path/to/caddy uv run --with pyyaml python tests/registry-proxy/test_chart.py"""

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit

import yaml


CHART = Path(__file__).resolve().parents[2] / "charts/registry-proxy/1.0.4"
CADDY = os.getenv("CADDY_BIN") or shutil.which("caddy")
REALM = "https://auth.example.com/token"
VALUES = {"upstreamNamespace": "test.team", "auth": {"realmURL": REALM}}


def render(values, chart=CHART):
    output = subprocess.check_output(
        ["helm", "template", "proxy", chart, "-s", "templates/configmap.yaml", "-f", "-"],
        input=yaml.safe_dump(values), text=True)
    return yaml.safe_load(output)["data"]["Caddyfile"]


def local_address():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return f"127.0.0.1:{listener.getsockname()[1]}"


class ChartTests(unittest.TestCase):
    def test_unchanged_default_and_public_proxy(self):
        old = CHART.with_name("1.0.3")
        self.assertEqual(render({}), render({}, old))
        self.assertEqual(render(VALUES).split(":8081 {")[1], render({}).split(":8081 {")[1])

    @unittest.skipUnless(CADDY, "Set CADDY_BIN to validate the rendered configuration")
    def test_validate(self):
        for values in ({}, VALUES, {**VALUES, "publicProxy": {"enabled": False}}):
            with self.subTest(values=values):
                result = subprocess.run([CADDY, "validate", "--config", "-", "--adapter", "caddyfile"],
                                        input=render(values), text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)


class LocalProxy(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.proxy = local_address()

    def serve(self, handler):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def start(self, address, *args):
        process = subprocess.Popen(args, cwd=self.root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   env={"PATH": os.environ["PATH"], "HOME": str(self.root)})
        self.addCleanup(process.wait, timeout=5)
        self.addCleanup(process.kill)
        for _ in range(100):
            if process.poll() is not None:
                self.fail(f"{args[0]} exited with {process.returncode}")
            try:
                with socket.create_connection(("127.0.0.1", int(address.split(":")[1])), timeout=1):
                    return
            except OSError:
                time.sleep(0.05)
        self.fail(f"{args[0]} did not start")

    def start_proxy(self, registry, auth):
        config = render({**VALUES, "publicProxy": {"enabled": False}})
        config = config.replace(":8080 {", f"http://{self.proxy} {{")
        config = config.replace("https://registry-upstream.example.com", "http://" + registry)
        config = config.replace("https://auth.example.com", f"http://127.0.0.1:{auth.server_port}")
        config = config.replace("https://registry.example.com", "http://" + self.proxy)
        (self.root / "Caddyfile").write_text("{\n admin off\n}\n" + config)
        self.start(self.proxy, CADDY, "run", "--config", "Caddyfile")


class Upstream(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.server.paths.append(self.path)
        if self.path.startswith("/token"):
            self.send_response(200)
        else:
            self.send_response(401)
            self.send_header("WWW-Authenticate", f'Bearer realm="{REALM}",service="test",scope="{self.server.scope}"')
        self.end_headers()

    do_POST = do_GET


@unittest.skipUnless(CADDY, "Set CADDY_BIN for loopback tests")
class ChallengeTests(LocalProxy):
    def setUp(self):
        super().setUp()
        self.upstream = self.serve(Upstream)
        self.upstream.paths = []
        self.upstream.scope = "repository:test.team/sample:pull"
        self.start_proxy(f"127.0.0.1:{self.upstream.server_port}", self.upstream)

    def request(self, path, status, method="GET", body=None):
        connection = http.client.HTTPConnection(self.proxy, timeout=3)
        try:
            connection.request(method, path, body=body)
            response = connection.getresponse()
            self.assertEqual(response.status, status)
            return response.headers
        finally:
            connection.close()

    def test_short_challenge_and_token_retry(self):
        token = "/_registry_auth/short-token"
        for suffix in ("manifests/test", "blobs/sha256:123", "blobs/uploads/", "blobs/uploads/id",
                       "tags/list", "referrers/sha256:123"):
            challenge = self.request("/v2/sample/" + suffix, 401)["WWW-Authenticate"]
            self.assertEqual(self.upstream.paths[-1], "/v2/test.team/sample/" + suffix)
            self.assertEqual(challenge, f'Bearer realm="http://{self.proxy}{token}",service="test",scope="repository:sample:pull"')
        count = len(self.upstream.paths)
        self.assertEqual(self.request(token, 405, "POST", "scope=repository:sample:pull")["Allow"], "GET")
        self.assertEqual(len(self.upstream.paths), count)
        scopes = ["repository:sample:pull,push", "repository:other/repo:pull",
                  "repository:test.team/base:pull repository:second:pull registry:catalog:*"]
        self.request(token + "?" + urlencode({"scope": scopes, "service": "test"}, doseq=True), 200)
        request = urlsplit(self.upstream.paths[-1])
        self.assertEqual(request.path, "/token")
        self.assertEqual(parse_qs(request.query), {"service": ["test"], "scope": [
            "repository:test.team/sample:pull,push", "repository:other/repo:pull",
            "repository:test.team/base:pull repository:test.team/second:pull registry:catalog:*"]})

    def test_full_paths_and_login_keep_post(self):
        token = "/_registry_auth/token"
        for path in ("/v2/", "/v2/_catalog", "/v2/test.team/sample/blobs/uploads/", "/v2/other/repo/manifests/latest"):
            challenge = self.request(path, 401)["WWW-Authenticate"]
            self.assertEqual(self.upstream.paths[-1], path)
            self.assertEqual(challenge, f'Bearer realm="http://{self.proxy}{token}",service="test",scope="{self.upstream.scope}"')
        self.request(token, 200, "POST", "scope=repository:test.team/sample:pull")
        self.assertEqual(self.upstream.paths[-1], "/token")

    def test_unrelated_scope_does_not_change(self):
        self.upstream.scope = "repository:testXteam/sample:pull repository:test.team/sample:pull,push"
        challenge = self.request("/v2/sample/manifests/latest", 401)["WWW-Authenticate"]
        self.assertIn('scope="repository:testXteam/sample:pull repository:sample:pull,push"', challenge)


if __name__ == "__main__":
    unittest.main(verbosity=2)
