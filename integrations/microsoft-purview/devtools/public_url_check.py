"""Security and load checks against a running wrapper, usually through its public URL.

    # Wrapper backed by devtools/fake_graph.py (fake credentials are known, so verdicts are checked):
    .venv/bin/python devtools/public_url_check.py --wrapper-url https://<tunnel>.trycloudflare.com --backend fake

    # Wrapper pointed at real Microsoft endpoints, no credentials needed: proves egress to Entra and
    # that Entra parses the token request (expects AADSTS90002 for a tenant that does not exist):
    .venv/bin/python devtools/public_url_check.py --wrapper-url https://<host> --backend real

Security: auth, no echo of payloads or secrets in errors, endpoint redirection through the
dashboard config, path and OData injection through ids, route and method exposure, a 5 MB body.
Load (fake backend): concurrent gateway-shaped requests with verdicts checked, latency percentiles.
Exits non-zero on any failed check. Lines marked INFO are observations, not failures.
"""

from __future__ import annotations

import argparse
import asyncio
import statistics
import sys
import time
import uuid
from pathlib import Path
from typing import Optional

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from devtools.fake_graph import FAKE_CLIENT_ID, FAKE_CLIENT_SECRET, FAKE_TENANT_ID  # noqa: E402

CARD = "4111 1111 1111 1111"
BENIGN = "Draft a polite reminder about tomorrow's standup."
SECRET_CANARY = "secret-canary-" + uuid.uuid4().hex
ECHO_CANARY = "echo-canary-" + uuid.uuid4().hex
ATTACKER_URL = "https://attacker.invalid"
LARGE_BODY_CHARS = 5 * 1024 * 1024
LARGE_BODY_MAX_S = 20


class Checker:
    def __init__(self, wrapper_url: str, backend: str) -> None:
        self.url = wrapper_url.rstrip("/")
        self.backend = backend
        self.client = httpx.Client(timeout=30)
        self.failures = 0

    def result(self, name: str, problem: Optional[str]) -> None:
        print(f"{'PASS' if problem is None else 'FAIL'}  {name}" + (f"\n      {problem}" if problem else ""))
        self.failures += problem is not None

    def info(self, text: str) -> None:
        print(f"INFO  {text}")

    def tenant(self) -> str:
        return FAKE_TENANT_ID if self.backend == "fake" else str(uuid.uuid4())

    def body(self, text: str = BENIGN, *, user: Optional[dict] = None, **options: object) -> dict:
        config = {"tenant_id": self.tenant(), "client_id": FAKE_CLIENT_ID, **options}
        return {
            "requestBody": {"model": "openai-main/gpt-4o", "messages": [{"role": "user", "content": text}]},
            "config": {"url": f"{self.url}/dlp-input", "headers": {}, "config": config},
            "context": {
                "user": user or {"subjectId": "u1", "subjectSlug": "alice@contoso.example", "subjectType": "user"},
                "metadata": {},
            },
        }

    def post(self, body: object, secret: Optional[str] = FAKE_CLIENT_SECRET, **kwargs: object) -> httpx.Response:
        headers = {"Authorization": f"Bearer {secret}"} if secret else {}
        headers.update(kwargs.pop("headers", {}))
        if isinstance(body, (bytes, str)):
            return self.client.post(f"{self.url}/dlp-input", content=body, headers=headers, **kwargs)
        return self.client.post(f"{self.url}/dlp-input", json=body, headers=headers, **kwargs)


_notes: set = set()


def _rewritten_by_cloudflare(response: httpx.Response) -> bool:
    """Cloudflare tunnels replace an origin's 502/504 body with an HTML error page; the status survives."""
    return "text/html" in response.headers.get("content-type", "") and "cloudflare" in response.text.lower()


def expect_status(response: httpx.Response, status: int, code: Optional[str] = None) -> Optional[str]:
    if response.status_code != status:
        return f"HTTP {response.status_code} (wanted {status}): {response.text[:200]}"
    if code and _rewritten_by_cloudflare(response):
        if "cloudflare" not in _notes:
            _notes.add("cloudflare")
            print(f"INFO  Cloudflare replaced the {status} body with its HTML page; status checked, code not visible")
        return None
    if code and response.json().get("code") != code:
        return f"code={response.json().get('code')!r} (wanted {code!r}): {response.text[:200]}"
    return None


def check_transport(c: Checker) -> None:
    if not c.url.startswith("https://"):
        c.info("wrapper URL is not https; TLS checks skipped")
        return
    response = c.client.get(f"{c.url}/health")
    c.result("TLS: certificate verifies and /health answers over https", expect_status(response, 200))
    plain = httpx.get(c.url.replace("https://", "http://", 1) + "/health", follow_redirects=False, timeout=15)
    if plain.status_code in (301, 302, 307, 308) and plain.headers.get("location", "").startswith("https://"):
        c.result("plain http redirects to https", None)
    else:
        c.info(f"plain http answered {plain.status_code} without redirecting to https (set at the ingress)")
    server = response.headers.get("server")
    if server:
        c.info(f"Server header: {server}")


def check_auth(c: Checker) -> None:
    c.result("no Authorization header -> 401", expect_status(c.post(c.body(), secret=None), 401))
    basic = c.post(c.body(), secret=None, headers={"Authorization": "Basic dXNlcjpwYXNz"})
    c.result("Basic auth -> 401", expect_status(basic, 401))
    empty = c.post(c.body(), secret=None, headers={"Authorization": "Bearer"})
    c.result("empty Bearer -> 401", expect_status(empty, 401))
    wrong = c.post(c.body(), secret=SECRET_CANARY)
    problem = expect_status(wrong, 502, "token_rejected")
    if problem is None and SECRET_CANARY in wrong.text:
        problem = "error response echoes the Bearer token"
    c.result("wrong secret -> 502 token_rejected, secret not echoed", problem)


def check_no_echo(c: Checker) -> None:
    malformed = c.post(b'{"requestBody": ' + ECHO_CANARY.encode(), headers={"Content-Type": "application/json"})
    problem = expect_status(malformed, 422) or (
        "422 echoes the raw body" if ECHO_CANARY in malformed.text else None
    )
    c.result("malformed JSON -> 422 without echo", problem)
    wrong_type = c.post({"requestBody": ECHO_CANARY, "context": {"user": {}}})
    problem = expect_status(wrong_type, 422) or ("422 echoes field values" if ECHO_CANARY in wrong_type.text else None)
    c.result("wrong field types -> 422 without echo", problem)


def check_injection(c: Checker) -> None:
    redirect = c.body(
        login_url=ATTACKER_URL, graph_url=ATTACKER_URL, PURVIEW_LOGIN_URL=ATTACKER_URL, PURVIEW_GRAPH_URL=ATTACKER_URL
    )
    redirect["config"]["login_url"] = ATTACKER_URL
    response = c.post(redirect)
    if c.backend == "fake":
        problem = expect_status(response, 200)
    else:
        problem = expect_status(response, 502, "token_rejected")
    if problem is None and "attacker.invalid" in response.text:
        problem = "response mentions the injected host"
    c.result("endpoint URLs in the dashboard config are ignored (secret cannot be redirected)", problem)

    traversal = c.body()
    traversal["config"]["config"]["tenant_id"] = "../../attacker.invalid/x"
    c.result("path traversal in tenant_id -> 500 before any outbound call", expect_status(c.post(traversal), 500))

    for label, slug in (
        ("URL injection in the user id", "a?$select=id&x=1@contoso.example"),
        ("OData injection in the user id", "x'or'1'eq'1@contoso.example"),
        ("path traversal in the user id", "../users/alice@contoso.example"),
    ):
        body = c.body(user={"subjectId": "u1", "subjectSlug": slug, "subjectType": "user"})
        response = c.post(body)
        if c.backend == "fake":
            problem = expect_status(response, 500, "unresolved_user")
        else:
            problem = None if response.status_code in (500, 502) else f"HTTP {response.status_code}: {response.text[:200]}"
        c.result(f"{label} resolves to nobody, not another user", problem)


def check_surface(c: Checker) -> None:
    c.result("unknown route -> 404", expect_status(c.client.get(f"{c.url}/admin"), 404))
    c.result("GET on a rail -> 405", expect_status(c.client.get(f"{c.url}/dlp-input"), 405))
    debug = c.client.get(f"{c.url}/debug/loaded-config")
    problem = expect_status(debug, 200) or (
        "debug output contains a secret" if FAKE_CLIENT_SECRET in debug.text or SECRET_CANARY in debug.text else None
    )
    c.result("/debug/loaded-config is open and holds no secret", problem)
    docs = c.client.get(f"{c.url}/docs").status_code
    openapi = c.client.get(f"{c.url}/openapi.json").status_code
    if docs == 200 or openapi == 200:
        c.info(f"/docs ({docs}) and /openapi.json ({openapi}) are public (FastAPI default, same as other integrations)")


def check_large_body(c: Checker) -> None:
    started = time.monotonic()
    response = c.post(c.body("z" * LARGE_BODY_CHARS))
    elapsed = time.monotonic() - started
    if c.backend == "fake":
        problem = expect_status(response, 200)
        if problem is None and response.json().get("purview", {}).get("reason") != "oversize":
            problem = f"reason={response.json().get('purview', {}).get('reason')!r} (wanted 'oversize')"
    else:
        problem = None if response.status_code in (200, 502) else f"HTTP {response.status_code}"
    if problem is None and elapsed > LARGE_BODY_MAX_S:
        problem = f"took {elapsed:.1f}s"
    c.result(f"5 MB prompt is blocked as oversize without calling Purview ({elapsed:.1f}s)", problem)
    c.result("still healthy after the large body", expect_status(c.client.get(f"{c.url}/health"), 200))


def check_real_entra(c: Checker) -> None:
    response = c.post(c.body())
    problem = expect_status(response, 502, "token_rejected")
    if problem is None and _rewritten_by_cloudflare(response):
        c.info("real Entra probe: run against the wrapper directly to see the AADSTS code")
        return
    if problem is None and "AADSTS90002" not in response.text:
        problem = f"expected Entra's AADSTS90002 (tenant not found): {response.text[:200]}"
    c.result("real Entra reached from the container and parsed the token request (AADSTS90002)", problem)


async def load_test(c: Checker, total: int, concurrency: int) -> None:
    semaphore = asyncio.Semaphore(concurrency)
    latencies: list[float] = []
    wrong: list[str] = []

    async with httpx.AsyncClient(timeout=30) as client:
        async def one(index: int) -> None:
            sensitive = index % 4 == 0
            body = c.body(f"card {CARD}" if sensitive else BENIGN)
            async with semaphore:
                started = time.monotonic()
                try:
                    response = await client.post(
                        f"{c.url}/dlp-input", json=body, headers={"Authorization": f"Bearer {FAKE_CLIENT_SECRET}"}
                    )
                except httpx.HTTPError as exc:
                    wrong.append(f"#{index}: {type(exc).__name__}")
                    return
                latencies.append((time.monotonic() - started) * 1000)
            if response.status_code != 200:
                wrong.append(f"#{index}: HTTP {response.status_code}")
            elif response.json().get("verdict") is sensitive:
                wrong.append(f"#{index}: wrong verdict")

        started = time.monotonic()
        await asyncio.gather(*(one(i) for i in range(total)))
        elapsed = time.monotonic() - started

    if latencies:
        ordered = sorted(latencies)
        p95 = ordered[int(len(ordered) * 0.95) - 1]
        p99 = ordered[int(len(ordered) * 0.99) - 1]
        c.info(
            f"load: {total} requests, concurrency {concurrency}, {total / elapsed:.0f} req/s, "
            f"p50 {statistics.median(ordered):.0f} ms, p95 {p95:.0f} ms, p99 {p99:.0f} ms, max {ordered[-1]:.0f} ms"
        )
    problem = f"{len(wrong)} bad: {', '.join(wrong[:5])}" if wrong else None
    c.result(f"load: every response 200 with the right verdict ({total} requests)", problem)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--wrapper-url", required=True)
    parser.add_argument("--backend", choices=("fake", "real"), required=True)
    parser.add_argument("--requests", type=int, default=300)
    parser.add_argument("--concurrency", type=int, default=25)
    args = parser.parse_args()

    c = Checker(args.wrapper_url, args.backend)
    print(f"wrapper {c.url}  backend {args.backend}\n")
    check_transport(c)
    check_auth(c)
    check_no_echo(c)
    check_injection(c)
    check_surface(c)
    check_large_body(c)
    if args.backend == "real":
        check_real_entra(c)
    else:
        asyncio.run(load_test(c, args.requests, args.concurrency))
    print(f"\n{c.failures} failed")
    return 1 if c.failures else 0


if __name__ == "__main__":
    sys.exit(main())
