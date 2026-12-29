#!/usr/bin/env python3
"""SessionEnd index-sync hook for llm-wiki."""

from __future__ import annotations

import argparse
import importlib.util
import os
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Sequence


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
    parser = argparse.ArgumentParser(description="Refresh the stale active index on session exit.")
    parser.add_argument("event", choices=("session-end",))
    parser.add_argument("--host", choices=("claude", "copilot"), default="claude")
    parser.parse_args(argv)
    return handle_session_end(script_path=Path(__file__))


if __name__ == "__main__":
    raise SystemExit(main())
