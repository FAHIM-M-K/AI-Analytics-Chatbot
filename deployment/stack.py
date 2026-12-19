"""Shared paths, Compose commands and readiness checks for release tooling."""

import re
import subprocess
import time
from secrets import token_hex
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

from dotenv import dotenv_values

RELEASE_ENV = Path(".local/release.env")
BASE_URL = "http://127.0.0.1:18000"


def run_compose(project, *args, **kwargs):
    return subprocess.run(
        ["docker", "compose", "--env-file", str(RELEASE_ENV), "-p", project, "-f", "compose.yaml", *args],
        check=True,
        **kwargs,
    )


def fetch_checked(http, origin, path, content_type):
    with http.open(origin + path, timeout=3) as response:
        if response.status != 200 or content_type not in response.headers.get("Content-Type", ""):
            raise ValueError(f"{path}: HTTP {response.status} with an unexpected content type")
        return response.read()


def check_frontend_bundle(http, origin, html):
    scripts = re.findall(r'<script\b[^>]*\bsrc="(/assets/[^"]+\.js)"', html)
    if not scripts:
        raise ValueError("Missing frontend bundle in index.html")
    for script in scripts:
        fetch_checked(http, origin, script, "javascript")


def wait_for_gateway(origin=BASE_URL, timeout=40):
    http = build_opener(ProxyHandler({}))
    deadline = time.monotonic() + timeout
    failure = None
    checks = (
        ("/ready", "application/json"),
        ("/", "text/html"),
        ("/v1/auth/config", "application/json"),
    )
    while time.monotonic() < deadline:
        for path, expected in checks:
            try:
                body = fetch_checked(http, origin, path, expected)
                if path == "/":
                    check_frontend_bundle(http, origin, body.decode("utf-8"))
            except (URLError, TimeoutError, ValueError) as error:
                failure = f"{path}: {error}"
                break
        else:
            return
        time.sleep(1)
    raise RuntimeError(f"Release gateway did not become ready within {timeout}s ({failure})")


def initialize_local_env():
    path = RELEASE_ENV
    path.parent.mkdir(exist_ok=True)
    if path.exists():
        print("Using existing local release configuration")
        return
    secrets = {
        name: token_hex(24)
        for name in ("RELEASE_DB_PASSWORD", "RELEASE_SERVICE_PASSWORD", "RELEASE_DEMO_PASSWORD")
    }
    key = dotenv_values(".env").get("GROQ_API_KEY")
    if key:
        secrets["GROQ_API_KEY"] = key
    with path.open("x", encoding="utf-8") as file:
        for name, value in secrets.items():
            file.write(f"{name}={value}\n")
    print("Created local release configuration")


if __name__ == "__main__":
    initialize_local_env()
