#!/usr/bin/env python3
"""Lightweight conditional Stop reminder and SessionEnd index-sync hook for llm-wiki."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Iterator, Sequence

CHUNK_BYTES = 65_536
try:
    policy = json.loads(Path(__file__).with_name("write_policy.json").read_text(encoding="utf-8"))
    CODE_EDIT_TOOLS = frozenset(policy["edit"])
    WIKI_TOOLS = frozenset(policy["wiki"])
    STOP_REMINDER = policy["reminder"]
    if not isinstance(STOP_REMINDER, str) or not STOP_REMINDER.strip() or not all(
        isinstance(policy[k], list) and policy[k] and all(isinstance(x, str) and x for x in policy[k])
        for k in ("edit", "wiki")
    ):
        raise ValueError
except (OSError, ValueError, KeyError, TypeError, RecursionError):
    STOP_REMINDER = ""
    CODE_EDIT_TOOLS = WIKI_TOOLS = frozenset()


def _read_stdin_payload() -> dict[str, Any]:
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    try:
        raw = sys.stdin.read()
    except (OSError, UnicodeError):
        return {}
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _reverse_lines(path: Path) -> Iterator[tuple[int, bytes]]:
    with path.open("rb") as stream:
        pos = stream.seek(0, os.SEEK_END)
        fragments = []
        while pos:
            length = min(pos, CHUNK_BYTES)
            pos -= length
            stream.seek(pos)
            chunk = stream.read(length)
            end = len(chunk)
            while (split := chunk.rfind(b"\n", 0, end)) >= 0:
                fragments.append(chunk[split + 1:end])
                yield pos + split + 1, b"".join(reversed(fragments))
                fragments.clear()
                end = split
            fragments.append(chunk[:end])
        yield 0, b"".join(reversed(fragments))


def _edited_turn(path: Path) -> str | None:
    failed = set()
    edited = False
    for offset, line in _reverse_lines(path):
        if not line:
            continue
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(entry, dict):
            continue
        event = entry.get("type")
        data = entry.get("data")
        if not isinstance(data, dict):
            data = {}
        message = entry.get("message")
        if not isinstance(message, dict):
            message = entry
        content = message.get("content")
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        results = [b for b in blocks if b.get("type") == "tool_result"]
        if results:
            failed.update(str(b["tool_use_id"]) for b in results if b.get("is_error") and b.get("tool_use_id"))
            continue
        if event == "user.message" or (message.get("role") or event) == "user":
            if entry.get("isMeta") or entry.get("isCompactSummary"):
                continue
            turn = entry.get("uuid") or entry.get("id") or f"{offset}:{hashlib.sha256(line).hexdigest()}"
            return str(turn) if edited else None
        if event == "tool.execution_complete" and data.get("success") is False and data.get("toolCallId"):
            failed.add(str(data["toolCallId"]))
        calls = [b for b in blocks if b.get("type") in {"tool_use", "tool_call"}]
        tool = data if event == "tool.execution_start" else entry
        calls.append({"name": tool.get("toolName") or tool.get("tool_name"), "id": tool.get("toolCallId")})
        for call in calls:
            if str(call.get("id")) in failed:
                continue
            name = str(call.get("name", "")).lower()
            if re.split(r"__|[-.:/]", name)[-1] in WIKI_TOOLS:
                return None
            if re.split(r"__|[.:/]", name)[-1] in CODE_EDIT_TOOLS:
                edited = True
    return None


def handle_stop(payload: dict[str, Any], *, host: str) -> int:
    if payload.get("stop_hook_active") or payload.get("stopHookActive"):
        return 0
    transcript = payload.get("transcript_path") or payload.get("transcriptPath")
    if not isinstance(transcript, str) or not transcript.strip():
        return 0
    transcript_path = Path(transcript).expanduser()
    if not transcript_path.is_file():
        return 0

    try:
        turn = _edited_turn(transcript_path)
        if turn is None:
            return 0
        session = payload.get("session_id") or payload.get("sessionId") or transcript_path
        key = hashlib.sha256(f"{host}:{session}:{turn}".encode()).hexdigest()
        # Exclusive creation also suppresses concurrent Stop invocations.
        (Path(tempfile.gettempdir()) / f"llm-wiki-stop-{key}").touch(exist_ok=False)
    except FileExistsError:
        return 0
    except OSError as exc:
        print(f"llm-wiki Stop skipped: {exc}", file=sys.stderr)
        return 0
    print(json.dumps({"decision": "block", "reason": STOP_REMINDER}))
    return 0


def _identifier(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _boundary(path: Path, step: int | None) -> tuple[int, str] | None:
    if not path.is_file():
        return None
    newer = None
    for _, line in _reverse_lines(path):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            return None
        if not isinstance(row, dict) or not _identifier(row.get("type")):
            return None
        index = row.get("step_index")
        if type(index) is not int or index < 0 or (newer is not None and newer != index + 1):
            return None
        if step is not None and newer is None and index < step:
            return None
        newer = index
        if row["type"] == "USER_INPUT":
            stamp = row.get("created_at") or row.get("id")
            if row.get("source") == "USER_EXPLICIT" and _identifier(stamp) and (step is None or index < step):
                return index, stamp
            return None
    return None


def _decode(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            return None
    return value


def _outcome(value: Any) -> bool | None:
    result = _decode(value)
    if not isinstance(result, dict):
        return None
    if result.get("error") or any(result.get(k, False) is not False for k in ("isError", "is_error")):
        return False
    if any(result.get(k, True) is not True for k in ("ok", "success")):
        return False
    confirmed = result.get("ok") is True or result.get("success") is True
    nested = [result[k] for k in ("structuredContent", "structured_content", "result") if result.get(k) is not None]
    content = result.get("content")
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "text" or not _identifier(block.get("text")):
                continue
            parsed = _decode(block["text"])
            if isinstance(parsed, dict):
                nested.append(parsed)
            elif result.get("isError") is False or result.get("is_error") is False:
                confirmed = True
    # Check every representation before accepting success. A conflict can be in a later block.
    for item in nested:
        outcome = _outcome(item)
        if outcome is False:
            return False
        if outcome is True:
            confirmed = True
    return True if confirmed else None


def _success(result: Any) -> bool:
    return _outcome(result) is True


def _fact(host: str, data: dict[str, Any]) -> str | None:
    codex = host == "codex"
    call = data.get("toolCall")
    if codex:
        call = {"name": data.get("tool_name"), "id": data.get("tool_use_id")}
    if not isinstance(call, dict) or not _identifier(call.get("id")) or not _identifier(call.get("name")):
        return None
    name = call["name"].lower()
    result = data.get("tool_response" if codex else "result")
    if not codex and name == "call_mcp_tool":
        args = _decode(call.get("args"))
        if not isinstance(args, dict) or args.get("ServerName") not in ("llm-wiki", "llm_wiki"):
            return None
        name = str(args.get("ToolName")).lower()
    if name in CODE_EDIT_TOOLS:
        if codex:
            if name != "apply_patch":
                return None
            if isinstance(result, str) and re.match(
                r"^(?:Exit code: 0\r?\nWall time: [^\n]+\nOutput:\r?\n)?Success\. Updated the following files:", result
            ):
                return "edit"
        elif isinstance(result, str) and not result.lstrip().startswith(("{", "[")):
            return "edit"
        return "edit" if _success(result) else None
    prefix = r"^mcp__llm[-_]wiki__" if codex else r"^(?:mcp__llm[-_]wiki__|mcp_llm[-_]wiki_)"
    if re.sub(prefix, "", name) in WIKI_TOOLS and _success(result):
        return "wiki"
    return None


def _fresh(path: Path, cutoff: float) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_mtime >= cutoff


def _expire(folder: Path, cutoff: float) -> None:
    # Use directory access time only as a scan throttle, never as turn evidence.
    if folder.stat().st_atime > time.time() - 3600:
        return
    os.utime(folder, (time.time(), folder.stat().st_mtime))
    for path in folder.iterdir():
        if re.fullmatch(r"[0-9a-f]{64}\.(edit|wiki|reminded)", path.name):
            with suppress(OSError):
                info = path.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                    path.unlink()


def _turn_event(host: str, event: str, data: dict[str, Any]) -> dict[str, str]:
    post = event == "post-tool-use"
    if data.get("error") or data.get("aborted") or data.get("cancelled"):
        return {}
    if host == "codex":
        session, turn = data.get("session_id"), data.get("turn_id")
        if any(data.get(k) is not None for k in ("agent_id", "agent_type", "parent_thread_id", "subagent_id")):
            return {}
        if not _identifier(session) or not _identifier(turn) or (not post and data.get("stop_hook_active")):
            return {}
    else:
        session = data.get("conversationId")
        if not _identifier(session) or data.get("rootConversationId") != session:
            return {}
        if not post and (data.get("terminationReason") != "NO_TOOL_CALL" or
                         data.get("fullyIdle") is not True or data.get("continuationActive") is not False):
            return {}
        step = data.get("stepIdx") if post else None
        if post and type(step) is not int:
            return {}
        turn = None
    fact = _fact(host, data) if post else None
    if post and not fact:
        return {}
    if host == "antigravity":
        transcript = data.get("transcriptPath")
        if not _identifier(transcript):
            return {}
        try:
            turn = _boundary(Path(transcript).expanduser(), step)
        except RuntimeError:
            return {}
        if turn is None:
            return {}
    key = hashlib.sha256(json.dumps([host, session, turn]).encode()).hexdigest()
    folder = Path(tempfile.gettempdir()) / "llm-wiki-write-v1"
    folder.mkdir(mode=0o700, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or (os.name != "nt" and
            (info.st_uid != os.getuid() or info.st_mode & 0o077)):
        return {}
    if fact:
        with suppress(FileExistsError):
            (folder / f"{key}.{fact}").touch(mode=0o600, exist_ok=False)
        return {}
    cutoff = time.time() - 7 * 86400
    with suppress(OSError):
        _expire(folder, cutoff)
    if not _fresh(folder / f"{key}.edit", cutoff) or _fresh(folder / f"{key}.wiki", cutoff):
        return {}
    try:
        (folder / f"{key}.reminded").touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        return {}
    return {"decision": "block" if host == "codex" else "continue", "reason": STOP_REMINDER}


def _load_run_cli_resolver(script_dir: Path) -> Any | None:
    run_cli_path = script_dir / "run_cli.py"
    if not run_cli_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("llm_wiki_run_cli", run_cli_path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def handle_session_end(*, script_path: Path, timeout: float = 6.0) -> int:
    cutoff = time.time() - 7 * 86400
    with suppress(OSError):
        for marker in Path(tempfile.gettempdir()).glob("llm-wiki-stop-*"):
            with suppress(OSError):
                if marker.is_file() and marker.lstat().st_mtime < cutoff:
                    marker.unlink()

    run_cli = _load_run_cli_resolver(script_path.resolve().parent)
    if run_cli is None:
        return 0
    command, error = run_cli.resolve_command(
        ["index", "update", "--scope", "active", "--if-stale"],
        script_path=script_path.resolve().with_name("run_cli.py"),
    )
    if error or not command:
        print(f"llm-wiki SessionEnd skipped: {error}", file=sys.stderr)
        return 0
    try:
        with subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, start_new_session=os.name != "nt",
        ) as process:
            try:
                status = process.wait(timeout=timeout)
                if status:
                    print(f"llm-wiki active index check exited {status}", file=sys.stderr)
            except subprocess.TimeoutExpired:
                print("llm-wiki active index check timed out", file=sys.stderr)
                try:
                    if os.name == "nt":
                        subprocess.run(
                            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1, check=True,
                        )
                    else:
                        os.killpg(process.pid, signal.SIGKILL)
                except (OSError, subprocess.SubprocessError) as exc:
                    process.kill()
                    print(f"llm-wiki process tree cleanup failed: {exc}", file=sys.stderr)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"llm-wiki SessionEnd skipped: {exc}", file=sys.stderr)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="llm-wiki conditional Stop and SessionEnd hook.")
    parser.add_argument("event", choices=("stop", "session-end", "post-tool-use"))
    parser.add_argument("--host", choices=("claude", "copilot", "codex", "antigravity"), default="claude")
    args = parser.parse_args(argv)
    if args.host in ("codex", "antigravity"):
        reply = {}
        if STOP_REMINDER and args.event != "session-end":
            with suppress(OSError, ValueError, TypeError, RecursionError):
                reply = _turn_event(args.host, args.event, _read_stdin_payload())
        print(json.dumps(reply))
        return 0
    if args.event == "post-tool-use":
        return 0
    if args.event == "stop":
        return handle_stop(_read_stdin_payload(), host=args.host)
    return handle_session_end(script_path=Path(__file__))


if __name__ == "__main__":
    raise SystemExit(main())
