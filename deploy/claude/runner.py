#!/usr/bin/python3
"""One `claude -p` call per socket connection, under the owner's subscription login.

systemd starts a copy for every connection of the bot (see the .socket unit).
The bot sends one JSON request and closes its side; the answer is one JSON object:
{"result": <the CLI's own JSON>} or {"error": "<code>"}.
Only the model, the effort and the texts come from the bot: the call has no tools,
no settings, no memory and no saved session. Prompts are never logged.
"""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

MODELS = {"claude-sonnet-5-6", "claude-opus-5-6"}
EFFORTS = {"low", "medium", "high", "xhigh"}
MAX_REQUEST = 1024 * 1024
MAX_TIMEOUT = 240
FLAGS = ("--safe-mode", "--restricted", "--strict-mcp-config", "--disable-slash-commands", "--tools", "",
         "--permission-mode", "dontAsk", "--no-session-persistence", "--output-format", "json")


def environment():
    # Never an API key: the subscription login in ~/.claude is the only way to pay.
    env = {name: os.environ[name] for name in ("HOME", "PATH", "LANG", "USER") if name in os.environ}
    return env | {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "CLAUDE_CODE_MAX_RETRIES": "2"}


def parse(raw):
    if len(raw) > MAX_REQUEST:
        raise ValueError("request too large")
    request = json.loads(raw)
    timeout = float(request["timeout"])
    if (request["model"] not in MODELS or request["effort"] not in EFFORTS or not 0 < timeout <= MAX_TIMEOUT
            or not all(isinstance(request[name], str) and request[name] for name in ("system", "prompt"))
            or not isinstance(request.get("schema"), (dict, type(None)))):
        raise ValueError("bad request")
    return request, timeout


def answer(raw, cli=None):
    try:
        request, timeout = parse(raw)
    except (ValueError, KeyError, TypeError):
        return {"error": "bad_request"}
    cli = cli or Path.home() / ".local/bin/claude"
    with tempfile.TemporaryDirectory(prefix="fh-claude-") as directory:
        system = Path(directory, "system.txt")
        system.write_text(request["system"], encoding="utf-8")
        command = [str(cli), "--print", "--model", request["model"], "--effort", request["effort"], *FLAGS,
                   "--system-prompt-file", str(system)]
        if request.get("schema"):
            command += ["--json-schema", json.dumps(request["schema"], ensure_ascii=False)]
        try:
            run = subprocess.run(command, input=request["prompt"].encode(), capture_output=True,
                                 cwd=directory, env=environment(), timeout=timeout)
        except subprocess.TimeoutExpired:
            return {"error": "timeout"}
        except OSError as exc:
            print(f"cannot start claude: {type(exc).__name__}", file=sys.stderr)
            return {"error": "no_cli"}
    try:
        result = json.loads(run.stdout)
        if not isinstance(result, dict):
            raise ValueError
    except ValueError:
        print(f"claude exited with {run.returncode} and no JSON", file=sys.stderr)
        return {"error": "no_result"}
    if result.get("is_error"):
        print(f"claude failed: status={result.get('api_error_status')} subtype={result.get('subtype')}",
              file=sys.stderr)
    return {"result": result}


if __name__ == "__main__":
    reply = answer(sys.stdin.buffer.read(MAX_REQUEST + 1))
    try:
        sys.stdout.buffer.write(json.dumps(reply, ensure_ascii=False).encode())
        sys.stdout.buffer.flush()
    except BrokenPipeError:
        os._exit(0)  # the bot restarted and no longer waits
