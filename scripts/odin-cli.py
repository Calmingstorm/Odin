#!/usr/bin/env python3
"""Odin CLI — talk to Odin from the terminal.

Usage:
    odin "check disk on all hosts"
    odin "restart nginx and verify"
    echo "deploy latest" | odin
    odin --json "health check" | jq .tools_used

Configuration:
    Set ODIN_URL and ODIN_API_TOKEN in environment, or pass --url and --token.
    Defaults to http://localhost:3000 with no auth.

    export ODIN_URL=http://localhost:3000
    export ODIN_API_TOKEN=your-api-token
"""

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


def main() -> int:
    if legacy_server_arguments(sys.argv[1:]):
        print("The server command is now odin-server; no prompt was sent. "
              "Run odin-server with your configuration arguments.", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(
        description="Talk to Odin from the command line.",
        epilog="Set ODIN_URL and ODIN_API_TOKEN environment variables for defaults.",
    )
    parser.add_argument("prompt", nargs="?", help="Prompt to send (reads stdin if omitted)")
    parser.add_argument(
        "--url",
        default=os.environ.get("ODIN_URL", "http://localhost:3000"),
        help="Odin API URL (default: $ODIN_URL or http://localhost:3000)",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("ODIN_API_TOKEN", ""),
        help="API token (default: $ODIN_API_TOKEN)",
    )
    parser.add_argument(
        "--json", action="store_true", dest="json_output", help="Output raw JSON response"
    )
    parser.add_argument(
        "--timeout", type=int, default=600, help="Request timeout in seconds (default: 600)"
    )
    args = parser.parse_args()

    # Get prompt from argument or stdin
    prompt = args.prompt
    if not prompt:
        if sys.stdin.isatty():
            parser.print_help()
            return 1
        prompt = sys.stdin.read().strip()

    if not prompt:
        print("Error: empty prompt", file=sys.stderr)
        return 1

    # Build request
    url = f"{args.url.rstrip('/')}/api/execute"
    headers = {"Content-Type": "application/json"}
    if args.token:
        headers["Authorization"] = f"Bearer {args.token}"

    body = json.dumps({"prompt": prompt}).encode()
    req = urllib.request.Request(url, data=body, headers=headers)

    try:
        resp = urllib.request.urlopen(req, timeout=args.timeout)
        data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            raw = e.read()
        except Exception:
            raw = b""
        error_body = raw.decode("utf-8", "replace")  # for diagnostics only
        try:
            # Strict decoding: a body that is not valid UTF-8 is not a reply.
            err = json.loads(raw.decode("utf-8"))
        except Exception:
            err = None
        if (e.code == 502 and isinstance(err, dict) and err.get("source") == "web_api"
                and err.get("is_error") is True and _printable(err.get("response"))
                and isinstance(err.get("tools_used", []), list)
                and all(_printable(tool) for tool in err.get("tools_used", []))):
            # A turn that ran and failed: HTTP 502 carrying the normal response
            # object. Render it like any reply; is_error makes the exit 1.
            data = err
        else:
            if isinstance(err, dict):
                detail = err.get("error", error_body)
            else:
                detail = error_body[:200]
            print(f"Error {e.code}: {detail}", file=sys.stderr)
            return 1
    except urllib.error.URLError as e:
        print(f"Connection error: {e.reason}", file=sys.stderr)
        print(f"Is Odin running at {args.url}?", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1

    if args.json_output:
        print(json.dumps(data, indent=2))
    else:
        response = data.get("response", "")
        if response:
            print(response)
        tools = data.get("tools_used", [])
        if tools and not response:
            print(f"Tools used: {', '.join(tools)}")
    # Machine-readable output changes presentation, not the process outcome.
    if data.get("is_error"):
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
