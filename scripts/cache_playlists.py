#!/usr/bin/env python3
"""
Run the Subsonic playlist cache now and follow its progress.

The playlist cache task (Subsonic plugin -> MA's Background tasks) walks the playlists a
person made or that someone shared, and saves every track the fork's audio cache is missing;
tracks already cached, already local files and blocked songs are skipped. It runs by itself
every 12 hours, and this script starts a run now (or attaches to one that is running) and
shows its progress until it finishes.

  scripts/cache_playlists.py            trigger a run if one is not active, then follow it
  scripts/cache_playlists.py --status   only show the task's current state and last report
  scripts/cache_playlists.py --trigger  start a run and exit

Interrupting the script does not stop the task, which keeps going in MA; cancel it in
MA -> Background tasks if needed.

MA's API token comes from Home Assistant's secrets.yaml (music_assistant_api_auth) and is
never printed, like the other MA scripts. MA_TOKEN and MA_URL override it when set.
"""

# ruff: noqa: T201, S310, S603

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, cast

API = os.environ.get("MA_URL", "http://127.0.0.1:8095") + "/api"
SECRETS = Path.home() / "homeassistant" / "config" / "secrets.yaml"
TASK_NAME = "Cache playlist tracks"
FOLLOW_SECONDS = 5
ACTIVE = ("pending", "running")
FINISHED_WELL = ("success", "partial_success")


def ma(command: str, auth: str, **args: Any) -> Any:
    """
    Call one MA API command and return its result.

    :param command: The API command, e.g. "tasks/run".
    :param auth: The Authorization header value.
    :param args: The command arguments.
    """
    body = json.dumps({"message_id": "cache-playlists", "command": command, "args": args}).encode()
    request = urllib.request.Request(
        API,
        data=body,
        method="POST",
        headers={"Authorization": auth, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read())


def api_auth() -> str:
    """Return the Authorization header value, from the environment or HA's secrets."""
    if token := os.environ.get("MA_TOKEN"):
        return token if " " in token else f"Bearer {token}"
    if SECRETS.is_file():
        raw = SECRETS.read_text(encoding="utf-8")
    else:
        raw = subprocess.run(
            [shutil.which("sudo") or "/usr/bin/sudo", "-n", "cat", str(SECRETS)],
            capture_output=True,
            check=True,
            text=True,
        ).stdout
    match = re.search(r"^music_assistant_api_auth:\s*[\"']?(.+?)[\"']?\s*$", raw, re.MULTILINE)
    if match is None:
        msg = f"music_assistant_api_auth not found in {SECRETS}"
        raise SystemExit(msg)
    return match.group(1)


def find_task(auth: str) -> dict[str, Any]:
    """
    Return the playlist cache task's state.

    :param auth: The Authorization header value.
    """
    for task in ma("tasks/list", auth):
        candidate = cast("dict[str, Any]", task)
        if candidate.get("name") == TASK_NAME or str(candidate.get("id", "")).endswith(
            "_playlist_cache"
        ):
            return candidate
    msg = f"no task named {TASK_NAME!r}: is the Subsonic plugin loaded?"
    raise SystemExit(msg)


def show(task: dict[str, Any], prev_log: str | None = None) -> str | None:
    """
    Print the task's state and, when it moved on, its newest log line.

    :param task: The task state.
    :param prev_log: The last log line printed before.
    """
    parts = [str(task.get("status"))]
    if task.get("progress") is not None:
        parts.append(f"{task['progress']}%")
    if task.get("progress_text"):
        parts.append(str(task["progress_text"]))
    if task.get("failure_count"):
        parts.append(f"failures: {task['failure_count']}")
    print("  ".join(parts), flush=True)
    logs = task.get("logs") or []
    newest = str(logs[-1]) if logs else None
    if newest and newest != prev_log:
        print(f"    {newest}", flush=True)
    return newest


def finish(task: dict[str, Any]) -> None:
    """
    Print the task's report and failures and exit with the task's result.

    :param task: The finished task state.
    """
    if report := task.get("report"):
        print(f"\n{report}")
    for failure in (task.get("failure_messages") or [])[-5:]:
        print(f"failed: {failure}")
    if task.get("status") not in FINISHED_WELL:
        raise SystemExit(1)


def main() -> None:
    """Trigger, follow and report the playlist cache task."""
    args = set(sys.argv[1:])
    auth = api_auth()
    task = find_task(auth)
    if "--status" in args:
        show(task)
        if task.get("status") not in ACTIVE:
            finish(task)
        return
    if task.get("status") not in ACTIVE:
        task = ma("tasks/run", auth, task_id=task["id"])
        print(f"queued {TASK_NAME!r}", flush=True)
    if "--trigger" in args:
        return
    try:
        last: tuple[Any, ...] | None = None
        prev_log: str | None = None
        while task.get("status") in ACTIVE:
            task = ma("tasks/get", auth, task_id=task["id"])
            state = (task.get("status"), task.get("progress"), task.get("progress_text"))
            if state != last:
                prev_log = show(task, prev_log)
                last = state
            time.sleep(FOLLOW_SECONDS)
    except KeyboardInterrupt:
        print("\nstill running in MA; cancel it in Background tasks if needed")
        raise SystemExit(130) from None
    finish(task)


if __name__ == "__main__":
    main()
