"""HTTP client CLI entrypoint (distinct from the ``odin-server`` daemon)."""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path


def legacy_server_arguments(argv: list[str]) -> bool:
    """Fence old server invocations before interpreting anything as a prompt."""
    if any(arg in {"-c", "--config", "--env-file"}
           or arg.startswith(("--config=", "--env-file="))
           or (arg.startswith("-c") and not arg.startswith("--")) for arg in argv):
        return True
    value_options = {"--url", "--token", "--timeout"}
    skip = False
    positional = []
    for arg in argv:
        if skip:
            skip = False
            continue
        if arg in value_options:
            skip = True
        elif not arg.startswith("-"):
            positional.append(arg)
    for arg in positional:
        path = Path(arg).expanduser()
        try:
            if path.is_file():
                return True
        except OSError:
            pass
        if not any(char.isspace() for char in arg) and path.suffix.lower() in {".yaml", ".yml"}:
            return True
    return False


def _printable(text: object) -> bool:
    """A string that encodes as UTF-8 (no lone surrogate from a JSON escape)."""
    if not isinstance(text, str):
        return False
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def failed_execution(error: urllib.error.HTTPError) -> dict | None:
    """Return the execution API's failed-turn object carried by *error*, if any.

    ``/api/execute`` answers a turn that ran and failed with HTTP 502 and the
    same object a successful turn returns: ``is_error`` true, ``source``
    ``web_api``, a text ``response`` and a list of tool names. Anything else
    (authentication, a gateway's own 502 page, a body that is not valid UTF-8
    or carries text that cannot be printed) is not a reply.
    """
    if error.code != 502:
        return None
    try:
        # Strict decoding: a body that is not valid UTF-8 is not a reply.
        body = json.loads(error.read().decode("utf-8"))
    except Exception:
        return None
    if not (isinstance(body, dict) and body.get("source") == "web_api"
            and body.get("is_error") is True and _printable(body.get("response"))):
        return None
    tools = body.get("tools_used", [])
    if not (isinstance(tools, list) and all(_printable(tool) for tool in tools)):
        return None
    return body


def main() -> int:
    if legacy_server_arguments(sys.argv[1:]):
        print("The server command is now odin-server; no prompt was sent. "
              "Run odin-server with your configuration arguments.", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(description="Send a prompt to an Odin API.")
    parser.add_argument("prompt", nargs="?")
    parser.add_argument("--url", default=os.environ.get("ODIN_URL", "http://localhost:3000"))
    parser.add_argument("--token", default=os.environ.get("ODIN_API_TOKEN", ""))
    parser.add_argument("--json", action="store_true", dest="json_output")
    parser.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args()
    prompt = args.prompt or (sys.stdin.read().strip() if not sys.stdin.isatty() else "")
    if not prompt:
        parser.print_help()
        return 1
    headers = {"Content-Type": "application/json"}
    if args.token:
        headers["Authorization"] = f"Bearer {args.token}"
    request = urllib.request.Request(
        f"{args.url.rstrip('/')}/api/execute",
        data=json.dumps({"prompt": prompt}).encode(), headers=headers,
    )
    try:
        with urllib.request.urlopen(request, timeout=args.timeout) as response:
            data = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        # A turn that ran and failed arrives as HTTP 502 carrying its normal
        # response object; render it like any reply (exit 1 via is_error).
        failed = failed_execution(exc)
        if failed is None:
            print(f"Connection/API error: {exc}", file=sys.stderr)
            return 1
        data = failed
    except urllib.error.URLError as exc:
        print(f"Connection/API error: {exc}", file=sys.stderr)
        return 1
    if args.json_output:
        print(json.dumps(data, indent=2))
    else:
        print(data.get("response", ""))
    return 1 if data.get("is_error") else 0
