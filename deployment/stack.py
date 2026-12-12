"""Shared paths, Compose commands and readiness checks for release tooling."""

import re
import subprocess
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

RELEASE_ENV = Path(".local/release.env")
RELEASE_COMPOSE = [
    "docker",
    "compose",
    "--env-file",
    str(RELEASE_ENV),
    "-p",
    "finlytics-release",
    "-f",
    "compose.release.yaml",
]
COMPOSE = RELEASE_COMPOSE + ["-f", "compose.load.yaml"]
BASE_URL = "http://127.0.0.1:18000"
DB_COMMAND = COMPOSE + [
    "exec",
    "-T",
    "db",
    "psql",
    "-X",
    "-v",
    "ON_ERROR_STOP=1",
    "-U",
    "finlytics",
    "-d",
    "finlytics",
]


def check_frontend_bundle(http, origin, html):
    # Vite includes a content hash in each production bundle filename.
    scripts = re.findall(r'<script\b[^>]*\bsrc="(/assets/[^"]+\.js)"', html)
    if not scripts:
        raise ValueError("Missing frontend bundle in index.html")
    for script in scripts:
        with http.open(origin + script, timeout=3) as response:
            if response.status != 200 or "javascript" not in response.headers.get("Content-Type", ""):
                raise ValueError(f"Invalid JavaScript bundle {script}")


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
                with http.open(origin + path, timeout=3) as response:
                    if response.status != 200 or expected not in response.headers.get(
                        "Content-Type", ""
                    ):
                        raise ValueError(
                            f"HTTP {response.status} with an unexpected content type"
                        )
                    if path == "/":
                        check_frontend_bundle(http, origin, response.read().decode("utf-8"))
            except (URLError, TimeoutError, ValueError) as error:
                failure = f"{path}: {error}"
                break
        else:
            return
        time.sleep(1)
    raise RuntimeError(
        f"Release gateway did not become ready within {timeout}s ({failure})"
    )


def database(statement):
    return subprocess.check_output(
        DB_COMMAND + ["-At", "-c", statement], text=True
    ).strip()
