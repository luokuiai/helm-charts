"""Opt-in Docker/Buildx integration tests against a disposable Registry 2 on loopback."""

import base64
import hashlib
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import secrets
import subprocess
import tarfile
import time
import unittest
from urllib.parse import parse_qs, urlsplit

import yaml

from test_chart import CADDY, REALM, VALUES, LocalProxy, local_address


REPO = VALUES["upstreamNamespace"] + "/sample"


def encode(payload):
    return base64.urlsafe_b64encode(payload).rstrip(b"=")


class TokenService(BaseHTTPRequestHandler):
    """Emulate a provider retaining only the last grant for a repeated repository."""

    def log_message(self, *_):
        pass

    def do_POST(self):
        fields = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        if not self.server.accept_post:
            self.send_response(405)
            self.end_headers()
            return
        self.issue(fields, fields.get("password") == [self.server.password])

    def do_GET(self):
        fields = parse_qs(urlsplit(self.path).query)
        expected = base64.b64encode(f"user:{self.server.password}".encode()).decode()
        self.issue(fields, self.headers.get("Authorization") == "Basic " + expected)

    def issue(self, fields, authenticated):
        if not authenticated or fields.get("service") != ["local"]:
            self.send_error(401)
            return
        scopes = [scope for value in fields.get("scope", []) for scope in value.split()]
        self.server.requests.append((self.command, scopes))
        actions = []
        for scope in scopes:
            kind, name, requested = scope.split(":")
            if kind == "repository" and name == REPO:
                actions = [action for action in requested.split(",") if action in self.server.allowed]
        access = [{"type": "repository", "name": REPO, "actions": actions}]
        now = int(time.time())
        claims = dict(iss="local", sub="user", aud="local", iat=now, nbf=now-5, exp=now+300, access=access)
        header = dict(alg="RS256", typ="JWT", kid=self.server.kid)
        payload = encode(json.dumps(header).encode()) + b"." + encode(json.dumps(claims).encode())
        signature = subprocess.check_output(["openssl", "dgst", "-sha256", "-sign", self.server.key], input=payload)
        token = (payload + b"." + encode(signature)).decode()
        body = json.dumps(dict(token=token, access_token=token, expires_in=300)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@unittest.skipUnless(CADDY and os.getenv("REGISTRY_BIN"), "Set CADDY_BIN and REGISTRY_BIN to run Docker tests")
class PushTests(LocalProxy):
    def setUp(self):
        super().setUp()
        auth = self.auth = self.serve(TokenService)
        auth.password = secrets.token_hex(16)
        auth.allowed = {"pull", "push"}
        auth.requests = []
        auth.accept_post = True
        auth.key = self.root / "key"
        cert = self.root / "cert"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=local",
                        "-keyout", auth.key, "-out", cert], stderr=subprocess.DEVNULL, check=True)
        public = subprocess.check_output(["openssl", "pkey", "-in", auth.key, "-pubout", "-outform", "DER"])
        digest = base64.b32encode(hashlib.sha256(public).digest()[:30]).decode()
        auth.kid = ":".join(digest[index:index+4] for index in range(0, len(digest), 4))
        registry = local_address()
        config = {
            "version": 0.1,
            "storage": {"filesystem": {"rootdirectory": str(self.root / "data")}},
            "http": {"addr": registry, "relativeurls": True},
            "auth": {"token": {"realm": REALM, "service": "local", "issuer": "local", "rootcertbundle": str(cert)}},
        }
        (self.root / "registry.yml").write_text(yaml.safe_dump(config))
        self.start(registry, os.environ["REGISTRY_BIN"], "serve", "registry.yml")
        self.start_proxy(registry, auth)
        if os.getenv("BUILDX_BIN"):
            (self.root / "cli-plugins").mkdir()
            (self.root / "cli-plugins/docker-buildx").symlink_to(Path(os.environ["BUILDX_BIN"]).resolve())
        credential = base64.b64encode(f"user:{auth.password}".encode()).decode()
        (self.root / "config.json").write_text(json.dumps({"auths": {self.proxy: {"auth": credential}}}))
        self.tag = self.proxy + "/sample:local"

    def docker(self, *args, recipe=None, denied=False):
        env = {"PATH": os.environ["PATH"], "HOME": str(self.root), "DOCKER_CONFIG": str(self.root),
               "DOCKER_HOST": "unix:///var/run/docker.sock"}
        result = subprocess.run(["docker", *args], env=env, input=recipe, text=True, capture_output=True, timeout=60)
        if denied:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("insufficient_scope", result.stderr)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)

    def push_new_layer(self, tag, buildx=True, denied=False):
        marker = secrets.token_hex(24)
        recipe = f"FROM scratch\nCOPY <<EOF /sample\n{marker}\nEOF\n"
        if buildx:
            self.docker("buildx", "build", "--push", "--platform=linux/amd64,linux/arm64", "--provenance=false",
                        "-t", tag, "-", recipe=recipe, denied=denied)
        else:
            self.docker("buildx", "build", "--load", "-t", tag, "-", recipe=recipe)
            self.addCleanup(self.docker, "image", "rm", tag)
            self.docker("push", tag)
        storage = self.root / "data/docker/registry/v2"
        for link in (storage / "repositories" / REPO / "_layers/sha256").glob("*/link"):
            digest = link.parent.name
            blob = storage / "blobs/sha256" / digest[:2] / digest / "data"
            if tarfile.is_tarfile(blob):
                with tarfile.open(blob) as layer:
                    if layer.extractfile("sample").read().strip() == marker.encode():
                        self.assertFalse(denied)
                        return
        self.assertTrue(denied, "The new layer was not stored in the namespaced repository")

    def test_short_buildx_push_and_read_only_pull(self):
        for accept_post in (False, True):
            self.auth.accept_post = accept_post
            self.auth.requests.clear()
            self.push_new_layer(self.tag)
            self.assertIn(("GET", [f"repository:{REPO}:pull,push"]), self.auth.requests)
        self.auth.allowed = {"pull"}
        self.auth.requests.clear()
        self.docker("pull", self.tag)
        self.addCleanup(self.docker, "image", "rm", self.tag)
        self.assertTrue(self.auth.requests)
        self.assertTrue(all("push" not in scope for _, scopes in self.auth.requests for scope in scopes))
        self.push_new_layer(self.tag, denied=True)

    def test_docker_and_full_buildx_with_both_token_flows(self):
        self.push_new_layer(self.tag, buildx=False)
        for accept_post in (True, False):
            self.auth.accept_post = accept_post
            self.auth.requests.clear()
            self.push_new_layer(f"{self.proxy}/{REPO}:local")
            method = "POST" if accept_post else "GET"
            self.assertIn((method, [f"repository:{REPO}:pull,push"]), self.auth.requests)


if __name__ == "__main__":
    unittest.main(verbosity=2)
