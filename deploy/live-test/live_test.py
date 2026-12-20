#!/usr/bin/env python3
"""Drive the disposable live-test stack. Standard library + AWS CLI only.

    AWS_PROFILE=sandbox python3 deploy/live-test/live_test.py setup   # users, OpenFGA store, stack params
    AWS_PROFILE=sandbox python3 deploy/live-test/live_test.py test    # allow/deny matrix
    AWS_PROFILE=sandbox python3 deploy/live-test/live_test.py outage  # OpenFGA frozen: must still deny

Passwords are random, reset on every run and never printed or kept.
"""

from __future__ import annotations

import base64
import json
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

STACK = "agentcore-openfga-live"
ROOT = Path(__file__).resolve().parents[2]
CLI_IMAGE = "openfga/cli:v0.9.0"
SEARCH_TOOL = "x_amz_bedrock_agentcore_search"


def aws(*args: str, payload: dict | None = None, check: bool = True) -> dict:
    cmd = ["aws", *args, "--output", "json", "--no-cli-pager"]
    with tempfile.NamedTemporaryFile("w", suffix=".json") as fh:  # mode 0600, removed right after the call
        if payload is not None:  # keeps secrets out of the process list
            json.dump(payload, fh)
            fh.flush()
            cmd += ["--cli-input-json", f"file://{fh.name}"]
        done = subprocess.run(cmd, capture_output=True, text=True)
    if done.returncode and check:
        sys.exit(f"aws {args[0]} {args[1]} failed: {done.stderr.strip()}")
    return json.loads(done.stdout) if done.returncode == 0 and done.stdout.strip() else {}


def outputs() -> dict[str, str]:
    stack = aws("cloudformation", "describe-stacks", "--stack-name", STACK)["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in stack["Outputs"]}


def login(out: dict[str, str], user: str, client_ids: list[str]) -> list[str]:
    """Return one access token per client id for a test user with a fresh random password."""
    pool, password = out["UserPoolId"], "Aa1!" + secrets.token_urlsafe(24)
    if not aws("cognito-idp", "admin-get-user", "--user-pool-id", pool, "--username", user, check=False):
        aws(
            "cognito-idp",
            "admin-create-user",
            payload={"UserPoolId": pool, "Username": user, "MessageAction": "SUPPRESS"},
        )
    aws(
        "cognito-idp",
        "admin-set-user-password",
        payload={"UserPoolId": pool, "Username": user, "Password": password, "Permanent": True},
    )
    return [
        aws(
            "cognito-idp",
            "admin-initiate-auth",
            payload={
                "UserPoolId": pool,
                "ClientId": client_id,
                "AuthFlow": "ADMIN_USER_PASSWORD_AUTH",
                "AuthParameters": {"USERNAME": user, "PASSWORD": password},
            },
        )["AuthenticationResult"]["AccessToken"]
        for client_id in client_ids
    ]


def claims(token: str) -> dict:
    part = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def on_openfga_host(instance: str, script: str) -> str:
    sent = aws(
        "ssm",
        "send-command",
        payload={
            "InstanceIds": [instance],
            "DocumentName": "AWS-RunShellScript",
            "Parameters": {"commands": [script], "executionTimeout": ["300"]},
        },
    )
    command_id = sent["Command"]["CommandId"]
    for _ in range(100):
        time.sleep(3)
        got = aws(
            "ssm",
            "get-command-invocation",
            "--command-id",
            command_id,
            "--instance-id",
            instance,
            check=False,
        )
        if got.get("Status") == "Success":
            return got["StandardOutputContent"]
        if got.get("Status") in ("Failed", "Cancelled", "TimedOut"):
            output = got["StandardOutputContent"] + got["StandardErrorContent"]
            sys.exit(f"remote command {got['Status']}:\n{output}")
    sys.exit("remote command did not finish")


def setup() -> None:
    out = outputs()
    subs = {u: claims(login(out, u, [out["SupportBotClientId"]])[0])["sub"] for u in ("anne", "beth")}
    # The example tuples use readable ids; the gateway sees Cognito's sub and client_id.
    store = (ROOT / "examples/store.fga.yaml").read_text()
    for old, new in {
        "user:anne": f"user:{subs['anne']}",
        "user:beth": f"user:{subs['beth']}",
        "agent:support-bot": f"agent:{out['SupportBotClientId']}",
        "agent:finance-bot": f"agent:{out['FinanceBotClientId']}",
    }.items():
        store = re.sub(rf"{re.escape(old)}\b", new, store)
    model = (ROOT / "examples/model.fga").read_text()

    def b64(text: str) -> str:
        return base64.b64encode(text.encode()).decode()

    result = on_openfga_host(
        out["OpenFgaInstanceId"],
        f"""set -eu
cloud-init status --wait >/dev/null
for i in $(seq 60); do curl -sf localhost:8080/healthz >/dev/null && break; sleep 2; done
mkdir -p /opt/fga && chmod 755 /opt/fga && cd /opt/fga
echo {b64(model)} | base64 -d > model.fga
echo {b64(store)} | base64 -d > store.fga.yaml
docker pull -q {CLI_IMAGE} >/dev/null
docker run --rm --network host -v /opt/fga:/w:ro {CLI_IMAGE} \\
  store import --file /w/store.fga.yaml --api-url http://localhost:8080 2>/dev/null""",
    )
    store_id = re.search(r'"store":\s*\{.*?"id":\s*"([0-9A-Z]{26})"', result, re.S)
    model_id = re.search(r'"authorization_model_id":\s*"([0-9A-Z]{26})"', result)
    if not store_id or not model_id:
        sys.exit(f"could not find ids in import output:\n{result}")
    print("store", store_id[1], "model", model_id[1])
    aws(
        "cloudformation",
        "update-stack",
        payload={
            "StackName": STACK,
            "UsePreviousTemplate": True,
            "Capabilities": ["CAPABILITY_IAM", "CAPABILITY_AUTO_EXPAND"],
            "Parameters": [
                {"ParameterKey": "FgaStoreId", "ParameterValue": store_id[1]},
                {"ParameterKey": "FgaModelId", "ParameterValue": model_id[1]},
                {"ParameterKey": "FgaRules", "UsePreviousValue": True},
                {"ParameterKey": "OpenFgaVersion", "UsePreviousValue": True},
                {"ParameterKey": "AmiId", "UsePreviousValue": True},
            ],
        },
    )
    aws("cloudformation", "wait", "stack-update-complete", "--stack-name", STACK)
    print("interceptor now uses the imported store")


def mcp(
    url: str, token: str | None, method: str, params: dict | None = None
) -> tuple[int, dict | str, float]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode()
    start = time.monotonic()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, body, headers), timeout=60) as resp:
            status, text = resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        status, text = exc.code, exc.read().decode()
    took = time.monotonic() - start
    if text.startswith(("event:", "data:")):
        text = "".join(line[5:].strip() for line in text.splitlines() if line.startswith("data:"))
    try:
        return status, json.loads(text), took
    except ValueError:
        return status, text, took


def verdict(body: dict | str) -> str:
    """'allow' only with proof that the dummy tool ran; 'deny' only for the interceptor's own error."""
    text = json.dumps(body)
    if isinstance(body, dict) and "executed" in text:
        return "allow"
    if isinstance(body, dict) and (body.get("error") or {}).get("code") == -32003:
        return "deny"
    return "other"


def call(url: str, token: str, tool: str, **arguments: str) -> tuple[int, dict | str, float]:
    return mcp(url, token, "tools/call", {"name": tool, "arguments": arguments})


def report(
    label: str, expected: object, actual: object, status: int, took: float, body: object = None
) -> bool:
    ok = expected == actual
    print(f"{'PASS' if ok else 'FAIL'}  {label}: {actual} (HTTP {status}, {took * 1000:.0f} ms)")
    if not ok:
        print(f"      expected {expected}; body: {json.dumps(body)[:700]}")
    return ok


def test() -> None:
    out = outputs()
    url, support, finance = out["GatewayUrl"], out["SupportBotClientId"], out["FinanceBotClientId"]
    anne, anne_fin = login(out, "anne", [support, finance])
    beth_sup, beth = login(out, "beth", [support, finance])
    results = []

    status, body, took = mcp(url, None, "tools/list")
    results.append(report("no token", 401, status, status, took, body))

    doc, update, refund = "docs___get_document", "docs___update_document", "billing___issue_refund"
    matrix = [
        ("anne/support-bot reads kb-001 (via folder)", "allow", anne, doc, {"document_id": "kb-001"}),
        ("anne/support-bot reads case-42 (owner)", "allow", anne, doc, {"document_id": "case-42"}),
        ("anne/support-bot reads kb-002 (no relation)", "deny", anne, doc, {"document_id": "kb-002"}),
        (
            "anne/support-bot updates case-42 (owner)",
            "allow",
            anne,
            update,
            {"document_id": "case-42", "content": "x"},
        ),
        (
            "anne/support-bot updates kb-001 (viewer only)",
            "deny",
            anne,
            update,
            {"document_id": "kb-001", "content": "x"},
        ),
        ("anne/support-bot refunds (tool level)", "deny", anne, refund, {"order_id": "1"}),
        ("anne/finance-bot reads kb-001 (agent level)", "deny", anne_fin, doc, {"document_id": "kb-001"}),
        ("beth/finance-bot refunds", "allow", beth, refund, {"order_id": "1"}),
        ("beth/support-bot refunds (agent level)", "deny", beth_sup, refund, {"order_id": "1"}),
        ("beth/finance-bot gets time (public tool)", "allow", beth, "time___get_datetime", {}),
        ("anne sends 'kb-001#viewer' (injection)", "deny", anne, doc, {"document_id": "kb-001#viewer"}),
        ("anne sends '*' (wildcard)", "deny", anne, doc, {"document_id": "*"}),
    ]
    first_deny = None
    for label, expected, token, tool, arguments in matrix:
        status, body, took = call(url, token, tool, **arguments)
        if verdict(body) == "deny" and first_deny is None:
            first_deny = (status, body)
        results.append(report(label, expected, verdict(body), status, took, body))

    status, body, took = mcp(
        url,
        anne,
        "initialize",
        {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
    )
    results.append(report("initialize still works", True, "result" in body, status, took, body))
    for method, params in (
        ("resources/list", {}),
        ("resources/read", {"uri": "file:///x"}),
        ("prompts/list", {}),
        ("prompts/get", {"name": "x"}),
    ):
        status, body, took = mcp(url, anne, method, params)
        results.append(report(f"{method} is not forwarded", False, "result" in body, status, took, body))
        print("      raw:", json.dumps(body)[:200])

    listings = [
        (
            "tools/list anne/support-bot",
            anne,
            {"docs___get_document", "docs___update_document", "time___get_datetime"},
        ),
        ("tools/list beth/finance-bot", beth, {"billing___issue_refund", "time___get_datetime"}),
    ]
    for label, token, expected_tools in listings:
        status, body, took = mcp(url, token, "tools/list")
        names = (
            {t["name"] for t in body.get("result", {}).get("tools", [])} if isinstance(body, dict) else set()
        )
        results.append(
            report(label, sorted(expected_tools), sorted(names - {SEARCH_TOOL}), status, took, body)
        )
        print(f"      search tool listed: {SEARCH_TOOL in names}")

    status, body, took = call(url, anne, SEARCH_TOOL, query="refund an order")
    text = json.dumps(body)
    found = "result" in body if isinstance(body, dict) else False
    results.append(
        report(
            "anne's semantic search hides the refund tool",
            (True, False),
            (found, refund in text),
            status,
            took,
            body,
        )
    )
    print("\nraw search response:", text[:900])
    print("raw deny as seen by the client:", json.dumps(first_deny))
    print(f"\n{sum(results)}/{len(results)} passed")
    sys.exit(0 if all(results) else 1)


def outage() -> None:
    out = outputs()
    url = out["GatewayUrl"]
    (anne,) = login(out, "anne", [out["SupportBotClientId"]])
    status, body, took = call(url, anne, "docs___get_document", document_id="kb-001")
    results = [report("before: normally allowed call", "allow", verdict(body), status, took, body)]
    on_openfga_host(out["OpenFgaInstanceId"], "docker pause openfga")  # keeps the in-memory data
    try:
        status, body, took = call(url, anne, "docs___get_document", document_id="kb-001")
        results.append(report("OpenFGA frozen: same call", "deny", verdict(body), status, took, body))
        print("      raw:", json.dumps(body)[:500])
        status, body, took = mcp(url, anne, "tools/list")
        tools = body.get("result", {}).get("tools") if isinstance(body, dict) else None
        results.append(report("OpenFGA frozen: tools listed", [], tools, status, took, body))
        print("      raw:", json.dumps(body)[:500])
    finally:
        on_openfga_host(out["OpenFgaInstanceId"], "docker unpause openfga")
    status, body, took = call(url, anne, "docs___get_document", document_id="kb-001")
    results.append(report("after: call allowed again", "allow", verdict(body), status, took, body))
    print(f"\n{sum(results)}/{len(results)} passed")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    commands = {"setup": setup, "test": test, "outage": outage}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        sys.exit(__doc__)
    commands[sys.argv[1]]()
