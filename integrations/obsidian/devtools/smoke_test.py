"""Call Obsidian's Unified Evaluation endpoint through the wrapper's own request builder.

Usage (from integrations/obsidian):
    cp .env.example .env     # fill in OBSIDIAN_GATEWAY_TOKEN
    .venv/bin/python devtools/smoke_test.py

Sends one event per stage with content no policy should match. Against an enrolled
org with the Unified source registered, each answers ``pass`` WITH an evaluation_id.
Add a block policy on ``tool.tool_name`` = ``obsidian_smoke_block`` in the console to
see a block too (``--expect-block``).

Failure shapes it explains:
    400 "client_platform ... not a supported platform"  the org isn't enrolled in Early Access
    ``pass`` with no evaluation_id                      no policy set yet: register the Unified source first
    403 error 1010                                      the edge rejected the User-Agent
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
from guardrail._event import STAGE_POST_TOOL, STAGE_PRE_TOOL, STAGE_USER_PROMPT, build_event  # noqa: E402
from guardrail._obsidian_client import ObsidianCallError, close_client, post_evaluation  # noqa: E402
from guardrail._settings import ConfigError, parse_settings  # noqa: E402

SMOKE_TARGET = "truefoundry-smoke-test"
BLOCK_TOOL_NAME = "obsidian_smoke_block"
USER = {"subjectId": "smoke-test", "subjectType": "user", "emailForExternalIdentity": "smoke-test@example.com"}


def _settings() -> object:
    config: dict = {"obsidian_url": os.environ.get("OBSIDIAN_URL") or "https://agent-guard.obsec.io"}
    namespace = os.environ.get("OBSIDIAN_RUNTIME_EXTENSION_NAMESPACE", "").strip()
    version = os.environ.get("OBSIDIAN_RUNTIME_EXTENSION_VERSION", "").strip()
    if namespace and version:
        config["runtime_extension"] = {"namespace": namespace, "version": version, "data": {}}
    return parse_settings(config)


def _cases(expect_block: bool) -> list:
    tool = BLOCK_TOOL_NAME if expect_block else "obsidian_smoke_tool"
    return [
        (STAGE_PRE_TOOL, {"tool_name": tool, "args": {"query": "select 1"}}),
        (STAGE_POST_TOOL, {"tool_name": tool, "tool_response": {"content": [{"type": "text", "text": "1"}]}}),
        (STAGE_USER_PROMPT, {"prompt": "What is the capital of France?"}),
    ]


async def _run(expect_block: bool) -> int:
    token = os.environ.get("OBSIDIAN_GATEWAY_TOKEN", "").strip()
    if not token:
        print("OBSIDIAN_GATEWAY_TOKEN is not set; nothing to run.", file=sys.stderr)
        return 2
    settings = _settings()
    failures = 0
    try:
        for stage, action_param in _cases(expect_block):
            event = build_event(
                stage=stage,
                action_param=action_param,
                settings=settings,
                target_service=SMOKE_TARGET,
                user=USER,
                metadata={"session_id": "smoke-test-session"},
            )
            try:
                data, latency_ms = await post_evaluation(settings, event, token)
            except (ObsidianCallError, ConfigError) as exc:
                print(f"{stage:<18} FAILED  {exc}")
                failures += 1
                continue
            evaluation = parse_response(data)
            reason = blocking_reason(evaluation, settings.on_not_evaluated)
            print(
                f"{stage:<18} decision={evaluation.decision:<5} evaluated={evaluation.evaluated} "
                f"evaluation_id={evaluation.evaluation_id} latency_ms={latency_ms} "
                f"policies={[p.get('name') for p in evaluation.matched_policies]}"
            )
            if not evaluation.evaluated:
                print(f"  not evaluated by Obsidian: {evaluation.message}")
                failures += 1
            if expect_block and stage != STAGE_USER_PROMPT and reason is None:
                print("  expected a block on the smoke tool name; is the policy saved and enabled?")
                failures += 1
    finally:
        await close_client()
    return 1 if failures else 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--expect-block", action="store_true", help=f"use tool name {BLOCK_TOOL_NAME} and expect a block")
    args = parser.parse_args()
    load_dotenv(override=True)
    sys.exit(asyncio.run(_run(args.expect_block)))


if __name__ == "__main__":
    main()
