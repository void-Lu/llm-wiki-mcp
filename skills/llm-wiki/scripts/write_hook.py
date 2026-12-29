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
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Iterator, Sequence

CODE_EDIT_TOOLS = frozenset(
    {
        "edit", "create",
        "write",
        "multiedit",
        "notebookedit",
        "apply_patch",
        "safe_patch",
        "create_file",
        "replace_string_in_file",
        "edit_file",
        "write_to_file",
    }
)
CHUNK_BYTES = 65_536
STOP_REMINDER = (
    "[llm-wiki] Code edits detected in this turn without a successful wiki_upsert or wiki_spec. "
    "If a durable decision, config change, or bug root cause emerged, persist it in 1 step via "
    "wiki_upsert(ops); otherwise finish without saving."
)


def _read_stdin_payload() -> dict[str, Any]:
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    try:
        raw = sys.stdin.read()
    except OSError:
        return {}
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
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
            if re.search(r"(?:^|__|[-.:/])wiki_(?:upsert|spec)$", name):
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
    parser.add_argument("event", choices=("stop", "session-end"))
    parser.add_argument("--host", choices=("claude", "copilot"), default="claude")
    args = parser.parse_args(argv)
    if args.event == "stop":
        return handle_stop(_read_stdin_payload(), host=args.host)
    return handle_session_end(script_path=Path(__file__))


if __name__ == "__main__":
    raise SystemExit(main())
