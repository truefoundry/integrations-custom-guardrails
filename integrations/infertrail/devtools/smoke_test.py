"""Call Infertrail's scoring endpoint through the wrapper's own request builder.

Usage (from integrations/infertrail):
    cp .env.example .env     # fill in INFERTRAIL_API_KEY (and INFERTRAIL_URL)
    .venv/bin/python devtools/smoke_test.py
    .venv/bin/python devtools/smoke_test.py --account-id cust_123 --expect-block

Sends one score request for ``--account-id`` with only the fields the wrapper would
send: a model name and a token estimate. No prompt text is built or sent. Prints
the decision, tier, score, reasons and latency. Run it twice with the same account
id to see a duplicate-free repeat, or with an account an operator blocked in
Infertrail (``--expect-block``) to see ``blocked: true``.

Failure shapes it explains:
    401 / 403                       the API key is missing, wrong or revoked
    403 with error code 1010        the edge rejected the User-Agent
    400                             Infertrail rejected the request body
    200 with reasons scoring_unavailable
                                    Infertrail couldn't read its data; blocks and caps may not apply
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv  # noqa: E402

from guardrail._decision import blocking_reason, parse_response  # noqa: E402
from guardrail._infertrail_client import ScoringError, close_client, post_score  # noqa: E402
from guardrail._request import SOURCE_METADATA, Account, build_score_request  # noqa: E402
from guardrail._settings import ConfigError, parse_settings  # noqa: E402

DEFAULT_ACCOUNT_ID = "tfy-smoke-test"
SMOKE_REQUEST_BODY = {"model": "smoke/test-model", "messages": [{"role": "user", "content": "x" * 400}]}


async def _run(account_id: str, expect_block: bool) -> int:
    api_key = os.environ.get("INFERTRAIL_API_KEY", "").strip()
    if not api_key:
        print("INFERTRAIL_API_KEY is not set; nothing to run.", file=sys.stderr)
        return 2
    try:
        settings = parse_settings({"infertrail_url": os.environ.get("INFERTRAIL_URL") or "https://api.infertrail.com"})
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    body = build_score_request(Account(account_id, SOURCE_METADATA, None), settings, SMOKE_REQUEST_BODY, {})
    print(f"POST {settings.base_url}/v1/score  body={body}")
    try:
        data, latency_ms = await post_score(settings, body, api_key)
        score = parse_response(data)
    except ScoringError as exc:
        print(f"FAILED  code={exc.code} status={exc.status_code} transient={exc.transient}  {exc.detail}")
        return 1
    finally:
        await close_client()

    reason = blocking_reason(score)
    print(
        f"blocked={score.blocked} tier={score.tier} score={score.score} scored={score.scored} "
        f"latency_ms={latency_ms} reasons={score.reasons} flags={score.flags}"
    )
    failures = 0
    if not score.scored:
        print("  Infertrail could not read its data for this call (scoring_unavailable).")
        failures += 1
    if expect_block and reason is None:
        print("  expected blocked=true; is the account blocked or over its spend cap in Infertrail?")
        failures += 1
    if not expect_block and reason is not None:
        print(f"  unexpected block: {reason}")
        failures += 1
    return 1 if failures else 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--account-id", default=DEFAULT_ACCOUNT_ID, help="account_id to score")
    parser.add_argument("--expect-block", action="store_true", help="fail unless Infertrail answers blocked=true")
    args = parser.parse_args()
    load_dotenv(override=True)
    sys.exit(asyncio.run(_run(args.account_id, args.expect_block)))


if __name__ == "__main__":
    main()
