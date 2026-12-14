"""Walk a real tenant through every call the wrapper makes and say which step fails and why.

Uses the wrapper's own Graph client, so a pass here means the wrapper will work with the same
values. Steps: token (and the Graph permissions it carries), user lookup, protection scopes,
then processContent with a benign prompt and with a test card number.

Fill these in .env (or the shell), then run from the integration root:

    PURVIEW_TENANT_ID     Entra directory (tenant) id
    PURVIEW_CLIENT_ID     app registration's application (client) id
    PURVIEW_CLIENT_SECRET app registration's client secret value
    PURVIEW_TEST_USER     UPN or object id of a licensed user covered by the DLP policy

    .venv/bin/python devtools/check_purview.py

Works against devtools/fake_graph.py too: set PURVIEW_LOGIN_URL, PURVIEW_GRAPH_URL and
PURVIEW_ALLOW_INSECURE_URLS=true. Prints no secret and no prompt text beyond the fixed probes.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from guardrail._errors import WrapperError  # noqa: E402
from guardrail._graph_client import (  # noqa: E402
    Credentials,
    Deadline,
    access_token,
    close_client,
    compute_scopes,
    process_content,
    resolve_object_id,
    token_roles,
)
from guardrail._identity import UserRef  # noqa: E402
from guardrail._purview import ACTIVITIES, describe_action, is_blocking, match_scopes, process_content_body  # noqa: E402
from guardrail._settings import DEFAULT_APP_NAME, endpoints, is_guid  # noqa: E402

REQUIRED_ROLES = ("Content.Process.All", "ProtectionScopes.Compute.All", "User.Read.All")
STEP_TIMEOUT_MS = 15_000
BENIGN_PROBE = "What is the capital of France?"
SENSITIVE_PROBE = "Please charge my card 4111 1111 1111 1111 for the renewal."
HINTS = {
    "token_rejected": "Check tenant id, client id and that the secret is the secret VALUE, not its id.",
    "forbidden": "Grant the Graph application permissions above and click 'Grant admin consent'.",
    "insufficient_service_plans": "Assign the test user a Microsoft 365 E5 or E5 Compliance licence.",
    "payment_required": "Enable Purview pay-as-you-go billing (Purview portal > Settings > Billing).",
    "not_found": "The user id is not in this tenant.",
    "processing_error": "Purview rejected the request shape; send the detail to whoever owns the wrapper.",
}


def fail(step: str, exc: WrapperError) -> int:
    print(f"\nFAIL at {step}: {exc.code}\n  {exc.detail}")
    if exc.request_id:
        print(f"  Graph request-id {exc.request_id} (quote this to Microsoft support)")
    if exc.code in HINTS:
        print(f"  Next: {HINTS[exc.code]}")
    return 1


async def run() -> int:
    tenant_id = os.environ.get("PURVIEW_TENANT_ID", "").strip()
    client_id = os.environ.get("PURVIEW_CLIENT_ID", "").strip()
    secret = os.environ.get("PURVIEW_CLIENT_SECRET", "").strip()
    test_user = os.environ.get("PURVIEW_TEST_USER", "").strip()
    missing = [n for n, v in (("PURVIEW_TENANT_ID", tenant_id), ("PURVIEW_CLIENT_ID", client_id),
                              ("PURVIEW_CLIENT_SECRET", secret), ("PURVIEW_TEST_USER", test_user)) if not v]
    if missing:
        print(f"Set {', '.join(missing)} in .env or the shell.")
        return 2
    if not (is_guid(tenant_id) and is_guid(client_id)):
        print("PURVIEW_TENANT_ID and PURVIEW_CLIENT_ID must be GUIDs.")
        return 2

    resolved = endpoints()
    creds = Credentials(tenant_id.lower(), client_id.lower(), secret)
    print(f"login {resolved.login_url}  graph {resolved.graph_url}")

    try:
        token = await access_token(creds, resolved, Deadline(STEP_TIMEOUT_MS))
    except WrapperError as exc:
        return fail("token", exc)
    roles = token_roles(token)
    missing_roles = [r for r in REQUIRED_ROLES if r not in roles]
    print(f"1. token ok. Graph application permissions: {', '.join(roles) or 'none'}")
    if missing_roles:
        print(f"   Missing: {', '.join(missing_roles)}. Add them and grant admin consent, then rerun.")
        return 1

    try:
        object_id = await resolve_object_id(UserRef(test_user, "test"), creds, token, resolved, Deadline(STEP_TIMEOUT_MS))
    except WrapperError as exc:
        return fail("user lookup", exc)
    if object_id is None:
        print(f"FAIL at user lookup: {test_user} not found by UPN or mail in this tenant.")
        return 1
    print(f"2. user ok. object id {object_id}")

    try:
        scopes = await compute_scopes(object_id, creds, token, resolved, Deadline(STEP_TIMEOUT_MS))
    except WrapperError as exc:
        return fail("protectionScopes/compute", exc)
    print(f"3. protection scopes ok. ETag {scopes.etag or '(none)'}; {len(scopes.scopes)} scope(s)")
    for scope in scopes.scopes:
        actions = ", ".join(describe_action(a) for a in scope.get("policyActions") or []) or "none"
        print(f"   - activities={scope.get('activities')} mode={scope.get('executionMode')} actions={actions}")
    for direction, activity in ACTIVITIES.items():
        match = match_scopes(scopes.scopes, activity, creds.client_id)
        state = "not covered" if not match.applies else ("offline" if match.offline else "inline")
        print(f"   {activity} in this app: {state}")
    if not match_scopes(scopes.scopes, ACTIVITIES["input"], creds.client_id).applies:
        print(
            "   No DLP policy covers this app for uploadText. Create one with devtools/create-dlp-policy.ps1 "
            "for this client id. New policies can take about an hour to apply."
        )

    for label, probe in (("benign", BENIGN_PROBE), ("test card number", SENSITIVE_PROBE)):
        body = process_content_body(
            text=probe, direction="input", app_name=DEFAULT_APP_NAME, client_id=creds.client_id, correlation_id=None
        )
        try:
            result = await process_content(
                object_id, body, token, resolved, Deadline(STEP_TIMEOUT_MS), etag=scopes.etag, inline=True
            )
        except WrapperError as exc:
            return fail(f"processContent ({label})", exc)
        actions = ", ".join(describe_action(a) for a in result.policy_actions) or "none"
        verdict = "BLOCK" if any(is_blocking(a) for a in result.policy_actions) else "allow"
        deferred = " (deferred: HTTP 202/204, not evaluated inline)" if result.deferred else ""
        print(f"4. processContent {label}: {verdict}{deferred}; actions={actions}; scope state={result.scope_state}")
    print("\nDone. The wrapper will make these same calls.")
    return 0


async def main() -> int:
    try:
        return await run()
    finally:
        await close_client()


if __name__ == "__main__":
    load_dotenv(ROOT / ".env")
    sys.exit(asyncio.run(main()))
