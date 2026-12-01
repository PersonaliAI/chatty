#!/usr/bin/env python3
"""Fetch repository metrics and write traction_history.json outside git submodules."""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


def main() -> int:
    repo = os.environ.get("GITHUB_REPOSITORY", "PersonaliAI/chatty")
    url = f"https://api.github.com/repos/{repo}"
    headers = {"User-Agent": "Chatty-Traction-Tracker"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        print(f"Error fetching repo data: {exc}", file=sys.stderr)
        data = {}

    stars = data.get("stargazers_count", 0)
    forks = data.get("forks_count", 0)
    open_issues = data.get("open_issues_count", 0)
    watchers = data.get("watchers_count", 0)

    output_path = Path(
        os.environ.get("TRACTION_OUTPUT_PATH", "traction_history.json")
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)

    history: list[dict[str, object]] = []
    if output_path.exists():
        try:
            history = json.loads(output_path.read_text(encoding="utf-8"))
        except Exception:
            history = []

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    entry = {
        "date": today,
        "stars": stars,
        "forks": forks,
        "open_issues": open_issues,
        "watchers": watchers,
    }

    if history and history[-1].get("date") == today:
        history[-1] = entry
    else:
        history.append(entry)

    output_path.write_text(json.dumps(history, indent=2) + "\n", encoding="utf-8")
    print(f"Recorded metrics for {today} -> {output_path}: Stars={stars}, Forks={forks}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
