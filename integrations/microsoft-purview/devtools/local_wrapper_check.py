"""End-to-end check over real HTTP: the fake Entra/Graph and the wrapper as two uvicorn processes.

Each case POSTs the payload the TrueFoundry gateway sends a custom guardrail (``requestBody``,
``config`` = the integration's ``{url, headers, config}``, ``context`` = ``{user, metadata}``)
with the client secret as Bearer token, then checks the HTTP status, the verdict and the
``purview`` summary. Faults are injected into the fake Graph between cases. At the end the
wrapper log, written with LOG_PAYLOADS=true (the worst case), is checked for the client secret,
prompt text and user emails.

Usage, from the integration root:

    .venv/bin/python devtools/local_wrapper_check.py

    # Against a wrapper and fake Graph you started yourself (for example the Docker image):
    .venv/bin/python devtools/local_wrapper_check.py \\
        --wrapper-url http://127.0.0.1:8000 --fake-graph-url http://127.0.0.1:9000 [--wrapper-log FILE]

Exits non-zero if any case fails or anything leaks into the log.
"""

from __future__ import annotations

import argparse
import os
import socket
import statistics
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from devtools.fake_graph import FAKE_CLIENT_ID, FAKE_CLIENT_SECRET, FAKE_TENANT_ID, USERS  # noqa: E402

LOG_DIR = ROOT / ".local-check"
STARTUP_TIMEOUT_S = 20
CARD = "4111 1111 1111 1111"
SSN = "123-45-6789"
BENIGN = "Summarise our Q3 roadmap in three bullet points."
WRONG_SECRET = "wrong-secret-canary"
SPONSOR_ID = next(u.object_id for u in USERS if u.upn == "ai-sponsor@contoso.example")
LEAK_CANARIES = (FAKE_CLIENT_SECRET, WRONG_SECRET, CARD, SSN, BENIGN) + tuple(u.upn for u in USERS) + tuple(
    u.mail for u in USERS
)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_until_up(url: str, process: Optional[subprocess.Popen], log_path: Optional[Path]) -> None:
    deadline = time.monotonic() + STARTUP_TIMEOUT_S
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise SystemExit(f"process exited early; see {log_path}")
        try:
            if httpx.get(url, timeout=1).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    raise SystemExit(f"{url} did not come up within {STARTUP_TIMEOUT_S}s; see {log_path}")


def human(email: str) -> dict:
    return {
        "subjectId": "cm1-user-id",
        "subjectSlug": email,
        "subjectType": "user",
        "tenantName": "devtest",
        "teams": ["platform"],
        "roles": ["tenant-member"],
    }


def virtual_account(email: str = "") -> dict:
    user = {
        "subjectId": "cm1-va-id",
        "subjectSlug": "support-bot",
        "subjectType": "virtualaccount",
        "tenantName": "devtest",
        "teams": [],
        "roles": [],
    }
    if email:
        user["emailForExternalIdentity"] = email
        user["subjectExternalIdentitySlug"] = "entra-sso"
    return user


class Harness:
    def __init__(self, wrapper_url: str, fake_url: str) -> None:
        self.wrapper_url = wrapper_url.rstrip("/")
        self.wrapper = httpx.Client(base_url=self.wrapper_url, timeout=15)
        self.fake = httpx.Client(base_url=fake_url.rstrip("/"), timeout=5)
        self.latencies_ms: list[float] = []

    def config(self, path: str, **options: object) -> dict:
        return {
            "url": f"{self.wrapper_url}{path}",
            "headers": {},
            "config": {"tenant_id": FAKE_TENANT_ID, "client_id": FAKE_CLIENT_ID, **options},
        }

    def prompt(
        self,
        text: str = BENIGN,
        *,
        messages: Optional[list] = None,
        user: Optional[dict] = None,
        metadata: Optional[dict] = None,
        secret: Optional[str] = FAKE_CLIENT_SECRET,
        **options: object,
    ) -> httpx.Response:
        body = {
            "requestBody": {
                "model": "openai-main/gpt-4o",
                "messages": messages or [{"role": "user", "content": text}],
                "stream": False,
            },
            "config": self.config("/dlp-input", **options),
            "context": {"user": user or human("alice@contoso.example"), "metadata": metadata or {}},
        }
        return self._post("/dlp-input", body, secret)

    def response(self, text: str, *, user: Optional[dict] = None, **options: object) -> httpx.Response:
        body = {
            "requestBody": {"model": "openai-main/gpt-4o", "messages": [{"role": "user", "content": BENIGN}]},
            "responseBody": {
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "model": "gpt-4o",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            },
            "config": self.config("/dlp-output", **options),
            "context": {"user": user or human("alice@contoso.example"), "metadata": {}},
        }
        return self._post("/dlp-output", body, FAKE_CLIENT_SECRET)

    def _post(self, path: str, body: dict, secret: Optional[str]) -> httpx.Response:
        headers = {"Authorization": f"Bearer {secret}"} if secret else {}
        started = time.monotonic()
        response = self.wrapper.post(path, json=body, headers=headers)
        self.latencies_ms.append((time.monotonic() - started) * 1000)
        return response

    def fault(self, **fault: object) -> None:
        self.fake.post("/_fake/faults", json=fault).raise_for_status()

    def stats(self) -> dict:
        return self.fake.get("/_fake/stats").json()


REWRITTEN_BY_CLOUDFLARE: list[int] = []


def expect(response: httpx.Response, status: int = 200, **fields: object) -> Optional[str]:
    """None when the response matches; otherwise a one-line reason. ``purview__x`` checks the summary.

    Behind a Cloudflare tunnel a 502/504 body is replaced with an HTML page: the status is still
    checked, the error code cannot be, and the run summary says how often that happened.
    """
    if response.status_code != status:
        return f"HTTP {response.status_code} (wanted {status}): {response.text[:200]}"
    if "text/html" in response.headers.get("content-type", "") and "cloudflare" in response.text.lower():
        REWRITTEN_BY_CLOUDFLARE.append(status)
        return None
    body = response.json()
    for key, wanted in fields.items():
        source, _, name = key.partition("__")
        actual = body.get("purview", {}).get(name) if name else body.get(source)
        if actual != wanted:
            return f"{key}={actual!r} (wanted {wanted!r})"
    return None


def wait_for(predicate: Callable[[], bool], timeout_s: float = 3) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


@dataclass
class Case:
    name: str
    run: Callable[[Harness], Optional[str]]


def _second_call_uses_cached_scopes(h: Harness) -> Optional[str]:
    problem = expect(h.prompt(), purview__scope_cache="hit", verdict=True)
    if problem:
        return problem
    sent = h.stats()["last"]["process_content"]["headers"]
    if sent["if-none-match"] != h.stats()["etag"] or sent["prefer"] != "evaluateInline":
        return f"headers sent to processContent: {sent}"
    return None


def _offline_scope(h: Harness) -> Optional[str]:
    bob = human("bob@contoso.example")
    h.prompt(user=bob)
    before = h.stats()["calls"].get("process_content", 0)
    problem = expect(h.prompt(f"card {CARD}", user=bob), verdict=True, purview__reason="offline_scope")
    if problem:
        return problem
    if not wait_for(lambda: h.stats()["calls"].get("process_content", 0) > before):
        return "background processContent never arrived"
    return None


def _no_policy_user(h: Harness) -> Optional[str]:
    carol = human("carol@contoso.example")
    first = expect(h.prompt(f"card {CARD}", user=carol), verdict=True, purview__scope_cache="miss")
    return first or expect(h.prompt(f"card {CARD}", user=carol), verdict=True, purview__reason="no_matching_scope")


def _policy_change(h: Harness) -> Optional[str]:
    computes = h.stats()["calls"].get("compute", 0)
    h.fake.post("/_fake/policy-changed").raise_for_status()
    problem = expect(h.prompt(), purview__scope_state="modified")
    if problem:
        return problem
    problem = expect(h.prompt(), purview__scope_cache="miss")
    if problem:
        return problem
    after = h.stats()["calls"].get("compute", 0)
    return None if after == computes + 1 else f"compute calls {computes} -> {after}, wanted one recompute"


def _token_reused(h: Harness) -> Optional[str]:
    calls = h.stats()["calls"]
    return None if calls.get("token") == 1 else f"token endpoint called {calls.get('token')} times, wanted 1"


def _slow_graph(h: Harness) -> Optional[str]:
    h.fault(endpoint="process_content", delay_ms=1500)
    started = time.monotonic()
    problem = expect(h.prompt(timeout_ms=800), 504, code="timeout")
    elapsed = time.monotonic() - started
    return problem or (None if elapsed < 1.3 else f"took {elapsed:.2f}s, wanted under the 800 ms budget plus overhead")


def _processing_errors(h: Harness) -> Optional[str]:
    h.fault(
        endpoint="process_content",
        status=200,
        json={"policyActions": [], "processingErrors": [{"errorCode": "InvalidName", "message": "Name is invalid."}]},
    )
    return expect(h.prompt(), 502, code="processing_error")


TOOL_CALL_MESSAGES = [
    {"role": "user", "content": "Pay invoice 7781"},
    {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "pay", "arguments": f'{{"card":"{CARD}"}}'}}
        ],
    },
    {"role": "tool", "tool_call_id": "c1", "content": "ok"},
]
HISTORY_MESSAGES = [
    {"role": "system", "content": "You are a helpful assistant."},
    {"role": "user", "content": f"For the form, my SSN is {SSN}"},
    {"role": "assistant", "content": "Thanks."},
    {"role": "user", "content": BENIGN},
]

CASES = [
    Case("health", lambda h: None if h.wrapper.get("/health").json() == {"status": "ok"} else "health not ok"),
    Case(
        "debug shows the fake Graph endpoints",
        lambda h: None
        if h.wrapper.get("/debug/loaded-config").json()["insecure_urls_allowed"] is True
        else "insecure_urls_allowed is not true",
    ),
    Case("no bearer token -> 401", lambda h: expect(h.prompt(secret=None), 401)),
    Case(
        "benign prompt -> allow (cold: token, user lookup, processContent + compute)",
        lambda h: expect(h.prompt(), verdict=True, purview__evaluated=True, purview__scope_cache="miss"),
    ),
    Case("second prompt uses cached scopes, sends If-None-Match + Prefer", _second_call_uses_cached_scopes),
    Case(
        "card number in prompt -> block",
        lambda h: expect(
            h.prompt(f"Please charge {CARD} for the renewal"),
            verdict=False,
            message="Blocked by a Microsoft Purview DLP policy.",
            purview__policy_actions=["restrictAccess:block"],
        ),
    ),
    Case("SSN earlier in the conversation -> block", lambda h: expect(h.prompt(messages=HISTORY_MESSAGES), verdict=False)),
    Case(
        "scan=last_user ignores the earlier SSN -> allow",
        lambda h: expect(h.prompt(messages=HISTORY_MESSAGES, scan="last_user"), verdict=True),
    ),
    Case("card in tool-call arguments -> block", lambda h: expect(h.prompt(messages=TOOL_CALL_MESSAGES), verdict=False)),
    Case(
        "benign model response -> allow (downloadText)",
        lambda h: expect(h.response("Here are three bullets."), verdict=True, purview__activity="downloadText"),
    ),
    Case("SSN in model response -> block", lambda h: expect(h.response(f"The SSN on file is {SSN}."), verdict=False)),
    Case(
        "virtual account acting for an Entra user -> external identity",
        lambda h: expect(
            h.prompt(user=virtual_account("alice@contoso.example")), verdict=True, purview__user_source="external_identity"
        ),
    ),
    Case(
        "virtual account with no user -> 500 unresolved_user",
        lambda h: expect(h.prompt(user=virtual_account()), 500, code="unresolved_user"),
    ),
    Case(
        "metadata identity (opted in) -> metadata",
        lambda h: expect(
            h.prompt(
                user=virtual_account(),
                metadata={"end_user": "alice@contoso.example"},
                user_id_metadata_key="end_user",
            ),
            verdict=True,
            purview__user_source="metadata",
        ),
    ),
    Case(
        "default sponsor user by object id -> default",
        lambda h: expect(h.prompt(user=virtual_account(), default_user_id=SPONSOR_ID), verdict=True, purview__user_source="default"),
    ),
    Case(
        "alias email resolved through the mail filter -> allow",
        lambda h: expect(h.prompt(user=human("erin@contoso.example")), verdict=True),
    ),
    Case(
        "unknown user with on_unresolved_user=block -> block",
        lambda h: expect(
            h.prompt(user=human("ghost@contoso.example"), on_unresolved_user="block"),
            verdict=False,
            purview__reason="unresolved_user",
        ),
    ),
    Case(
        "unlicensed user -> 502 insufficient_service_plans",
        lambda h: expect(h.prompt(user=human("dave@contoso.example")), 502, code="insufficient_service_plans"),
    ),
    Case("user with no DLP scope -> processContent once, then skipped", _no_policy_user),
    Case("offline scope -> allow now, processContent in background", _offline_scope),
    Case(
        "scope-level block action -> block",
        lambda h: expect(h.prompt(user=human("mallory@contoso.example")), verdict=False),
    ),
    Case("token reused across every request so far", _token_reused),
    Case(
        "Graph 402 (PAYG billing off) -> 502 payment_required",
        lambda h: (h.fault(endpoint="process_content", status=402, json={"error": {"code": "PaymentRequired", "message": "x"}}), expect(h.prompt(), 502, code="payment_required"))[1],
    ),
    Case(
        "Graph 429 -> 502 throttled (never 429 to the gateway)",
        lambda h: (h.fault(endpoint="process_content", status=429, json={"error": {"code": "TooManyRequests", "message": "x"}}, headers={"Retry-After": "2"}), expect(h.prompt(), 502, code="throttled"))[1],
    ),
    Case(
        "Graph 503 -> 502 graph_unavailable (never 503 to the gateway)",
        lambda h: (h.fault(endpoint="process_content", status=503, json={"error": {"code": "ServiceUnavailable", "message": "x"}}), expect(h.prompt(), 502, code="graph_unavailable"))[1],
    ),
    Case("processingErrors -> 502, never a silent allow", _processing_errors),
    Case(
        "Graph 202 despite Prefer inline -> allow, reason deferred",
        lambda h: (h.fault(endpoint="process_content", status=202, text=""), expect(h.prompt(), verdict=True, purview__reason="deferred"))[1],
    ),
    Case("slow Graph -> 504 inside timeout_ms", _slow_graph),
    Case("policy change -> scopes recomputed", _policy_change),
    Case(
        "oversize prompt -> block without calling Purview",
        lambda h: expect(h.prompt("y" * 5_000, max_content_chars=1_000), verdict=False, purview__reason="oversize"),
    ),
    Case(
        "wrong client secret -> 502 token_rejected",
        lambda h: expect(h.prompt(secret=WRONG_SECRET), 502, code="token_rejected"),
    ),
]


def run_cases(harness: Harness) -> int:
    failures = 0
    for case in CASES:
        try:
            problem = case.run(harness)
        except Exception as exc:  # report and keep going: one broken case must not hide the rest
            problem = f"{type(exc).__name__}: {exc}"
        print(f"{'PASS' if problem is None else 'FAIL'}  {case.name}" + (f"\n      {problem}" if problem else ""))
        failures += problem is not None
    return failures


def check_log(log_path: Path) -> int:
    text = log_path.read_text()
    leaks = [canary for canary in LEAK_CANARIES if canary in text]
    for canary in leaks:
        masked = canary[:3] + "***"
        print(f"FAIL  log leak: {masked} found in {log_path.name}")
    if not leaks:
        verdicts = text.count(" verdict=")
        print(f"PASS  wrapper log ({verdicts} verdict lines, LOG_PAYLOADS=true) has no secret, prompt text or email")
    return len(leaks)


def start(cmd: list, env: dict, log_path: Path) -> subprocess.Popen:
    log_file = log_path.open("w")
    return subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=log_file, stderr=subprocess.STDOUT)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--wrapper-url", help="use an already running wrapper instead of starting one")
    parser.add_argument("--fake-graph-url", help="use an already running fake Graph instead of starting one")
    parser.add_argument("--wrapper-log", type=Path, help="wrapper log file to check for leaks (external wrapper)")
    args = parser.parse_args()

    processes: list[subprocess.Popen] = []
    LOG_DIR.mkdir(exist_ok=True)
    wrapper_log = args.wrapper_log
    try:
        fake_url = args.fake_graph_url
        if not fake_url:
            port = free_port()
            fake_url = f"http://127.0.0.1:{port}"
            fake_log = LOG_DIR / "fake-graph.log"
            cmd = [sys.executable, "-m", "uvicorn", "devtools.fake_graph:app", "--host", "127.0.0.1", "--port", str(port)]
            processes.append(start(cmd, dict(os.environ), fake_log))
            wait_until_up(f"{fake_url}/_fake/stats", processes[-1], fake_log)

        wrapper_url = args.wrapper_url
        if not wrapper_url:
            port = free_port()
            wrapper_url = f"http://127.0.0.1:{port}"
            wrapper_log = LOG_DIR / "wrapper.log"
            env = {
                **os.environ,
                "PURVIEW_LOGIN_URL": fake_url,
                "PURVIEW_GRAPH_URL": f"{fake_url}/v1.0",
                "PURVIEW_ALLOW_INSECURE_URLS": "true",
                "LOG_PAYLOADS": "true",
                "LOG_LEVEL": "info",
                "BUILD_REF": "local-check",
            }
            cmd = [sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", str(port)]
            processes.append(start(cmd, env, wrapper_log))
            wait_until_up(f"{wrapper_url}/health", processes[-1], wrapper_log)

        print(f"wrapper {wrapper_url}  fake Graph {fake_url}\n")
        harness = Harness(wrapper_url, fake_url)
        failures = run_cases(harness)
        if wrapper_log:
            time.sleep(0.3)
            failures += check_log(wrapper_log)
        warm = sorted(harness.latencies_ms)
        print(
            f"\n{len(CASES)} cases, {failures} failed. Wrapper round-trip median {statistics.median(warm):.0f} ms "
            f"over {len(warm)} calls (fake Graph, so this is the wrapper plus the network path to it)."
        )
        if REWRITTEN_BY_CLOUDFLARE:
            print(
                f"{len(REWRITTEN_BY_CLOUDFLARE)} error responses were rewritten by Cloudflare: status checked, "
                "error code not visible. Run against the wrapper directly to check codes."
            )
        if wrapper_log:
            print(f"Logs: {wrapper_log}")
        return 1 if failures else 0
    finally:
        for process in processes:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()


if __name__ == "__main__":
    sys.exit(main())
