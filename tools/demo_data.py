#!/usr/bin/env python3
"""Create a fake home directory with demo Grok Build, Claude Code and VS Code chats.

Use it for screenshots, tests, or to try the board without any real chat history:

  python3 tools/demo_data.py /tmp/board-demo
  HOME=/tmp/board-demo python3 server.py --port 8790

Nothing here reads or copies your real data. Paths such as /Users/alex/... are display
strings only; they don't need to exist.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import time
from pathlib import Path

NOW = time.time()
MIN, DAY = 60, 86400

# (workspace id, folder, [(composer id, chat name, mode, state, age in seconds, prompts)])
GROK = [
    ("ws-infra", "/Users/alex/work/infra-terraform", [
        ("c-karpenter", "Move EKS GPU node groups to Karpenter", "agent", "running", 1 * MIN, [
            "Replace the p4d managed node group with a Karpenter NodePool and keep the nvidia taint",
            "Also cap the pool at 8 GPUs so a bad deploy can't scale us into a huge bill",
        ]),
        ("c-terratest", "Fix flaky terratest in vpc module", "agent", "waiting", 3 * MIN, [
            "The vpc terratest fails about 1 in 5 runs with a NAT gateway timeout, find out why",
        ]),
        ("c-privatelink", "PrivateLink endpoint for model registry", "ask", "idle", 2 * DAY, [
            "How do I expose the MLflow model registry to the training VPC over PrivateLink?",
        ]),
    ]),
    ("ws-vllm", "/Users/alex/work/vllm-serving", [
        ("c-maxseqs", "Tune max-num-seqs for Llama 70B on 2xH100", "agent", "idle", 6 * MIN, [
            "Load test the 70B deployment at 8k context and find the max-num-seqs before p95 TTFT goes over 2s",
        ]),
        ("c-alerts", "Prometheus rules for TTFT p95", "plan", "idle", 40 * MIN, [
            "Write recording and alert rules for TTFT p95 and KV cache usage above 90 percent",
        ]),
    ]),
    ("ws-runbooks", "/Users/alex/work/runbooks", [
        ("c-runbook", "GPU node NotReady runbook", "agent", "idle", 9 * DAY, [
            "Draft a runbook for GPU nodes going NotReady after a driver update",
        ]),
    ]),
]

CLAUDE = [
    # (session id, folder, title, live, age, prompts)
    ("3f1c2a9e-7b4d-4e8a-9c1f-2d6b8e0a4c11", "/Users/alex/work/feature-store", "Backfill Feast offline store",
     True, 2 * MIN, [
         "Backfill the Feast offline store for the last 90 days without double-writing late events",
         "Use a watermark per partition and make it resumable",
     ]),
    ("8a2e4c6d-1f3b-4a5c-8e7d-9b0c1d2e3f40", "/Users/alex/work/eval-gates", "Block deploys on eval regression",
     False, 3 * DAY, [
         "Fail the CI job if the new model's exact-match drops more than 2 points on the golden set",
     ]),
]

VSCODE = [
    # (storage id, folder, chat id, title, age, prompts)
    ("vs-drift", "/Users/alex/work/drift-monitor", "chat-psi", "PSI vs KS for drift alerts", 8 * MIN, [
        "Explain when PSI is better than a KS test for feature drift alerts",
    ]),
]

COPILOT = [
    # (sdk session id, title, age, prompts) – a folderless Copilot chat
    ("copilot-regex-01", "Regex for k8s event reasons", 25 * MIN, [
        "Regex that matches FailedScheduling and Insufficient nvidia.com/gpu in kubectl events",
    ]),
]


def _write(path: Path, text: str, age: float = 0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.utime(path, (NOW - age, NOW - age))


def _jsonl(rows) -> str:
    return "".join(json.dumps(r) + "\n" for r in rows)


def _header(name, mode, state, age, wid):
    header = {"name": name, "unifiedMode": mode, "lastUpdatedAt": int((NOW - age) * 1000), "workspaceId": wid}
    if state == "running":
        header["unfinishedRunAt"] = int((NOW - age) * 1000)
    elif state == "waiting":
        header["hasBlockingPendingActions"] = True
    return header


def set_agent_state(home: Path, composer_id: str, state: str) -> None:
    """Change one demo agent's state, e.g. to trigger a notification in a running board."""
    db = home / "Library/Application Support/Cursor/User/globalStorage/state.vscdb"
    with sqlite3.connect(db) as con:
        (value,) = con.execute("SELECT value FROM composerHeaders WHERE composerId=?", (composer_id,)).fetchone()
        header = json.loads(value)
        for key in ("unfinishedRunAt", "hasBlockingPendingActions", "hasPendingPlan"):
            header.pop(key, None)
        if state == "running":
            header["unfinishedRunAt"] = int(time.time() * 1000)
        elif state == "waiting":
            header["hasBlockingPendingActions"] = True
        header["lastUpdatedAt"] = int(time.time() * 1000)
        con.execute("UPDATE composerHeaders SET value=? WHERE composerId=?", (json.dumps(header), composer_id))


def build(home: Path, live_pid: int | None = None) -> Path:
    """Write demo data under `home`. `live_pid` marks live Claude Code sessions (must exist)."""
    home = Path(home)
    cursor = home / "Library/Application Support/Cursor/User"
    gdb = cursor / "globalStorage/state.vscdb"
    gdb.parent.mkdir(parents=True, exist_ok=True)
    gdb.unlink(missing_ok=True)
    with sqlite3.connect(gdb) as con:
        con.execute("CREATE TABLE composerHeaders (composerId TEXT PRIMARY KEY, workspaceId TEXT, value TEXT,"
                    " isArchived INTEGER DEFAULT 0, isSubagent INTEGER DEFAULT 0)")
        for wid, folder, agents in GROK:
            for cid, name, mode, state, age, prompts in agents:
                con.execute("INSERT INTO composerHeaders (composerId, workspaceId, value) VALUES (?, ?, ?)",
                            (cid, wid, json.dumps(_header(name, mode, state, age, wid))))
                slug = folder.strip("/").replace("/", "-")
                rows = [{"role": "user", "message": {"content": [
                    {"type": "text", "text": f"<user_query>{p}</user_query>"}]}} for p in prompts]
                _write(home / ".cursor/projects" / slug / "agent-transcripts" / cid / f"{cid}.jsonl",
                       _jsonl(rows), age)
            _write(cursor / "workspaceStorage" / wid / "workspace.json", json.dumps({"folder": "file://" + folder}))
            wdb = cursor / "workspaceStorage" / wid / "state.vscdb"
            wdb.unlink(missing_ok=True)
            with sqlite3.connect(wdb) as wcon:
                wcon.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT)")
                ids = [a[0] for a in agents]
                wcon.execute("INSERT INTO ItemTable VALUES ('composer.composerData', ?)",
                             (json.dumps({"selectedComposerIds": ids, "lastFocusedComposerIds": ids[:1]}),))
    windows = [{"folder": "file://" + folder} for _, folder, _ in GROK]
    _write(cursor / "globalStorage/storage.json",
           json.dumps({"windowsState": {"openedWindows": windows, "lastActiveWindow": windows[0]}}))

    claude = home / ".claude"
    for sid, folder, title, live, age, prompts in CLAUDE:
        rows = [{"type": "custom-title", "customTitle": title}]
        rows += [{"type": "user", "cwd": folder, "message": {"role": "user", "content": p}} for p in prompts]
        _write(claude / "projects" / folder.strip("/").replace("/", "-") / f"{sid}.jsonl", _jsonl(rows), age)
        if live and live_pid:
            _write(claude / "sessions" / f"{sid}.json", json.dumps({
                "sessionId": sid, "pid": live_pid, "cwd": folder, "status": "active",
                "updatedAt": int((NOW - age) * 1000)}))

    code = home / "Library/Application Support/Code/User"
    for sid, folder, chat, title, age, prompts in VSCODE:
        _write(code / "workspaceStorage" / sid / "workspace.json", json.dumps({"folder": "file://" + folder}))
        snapshot = {"kind": 0, "v": {"customTitle": title, "requests": [{"message": {"text": p}} for p in prompts]}}
        _write(code / "workspaceStorage" / sid / "chatSessions" / f"{chat}.jsonl", _jsonl([snapshot]), age)
    adb = code / "globalStorage/agent-host.db"
    adb.parent.mkdir(parents=True, exist_ok=True)
    adb.unlink(missing_ok=True)
    with sqlite3.connect(adb) as con:
        con.execute("CREATE TABLE chats_v2 (owner_session_uri TEXT, provider_data TEXT, metadata TEXT,"
                    " archived INTEGER DEFAULT 0, tombstoned INTEGER DEFAULT 0)")
        for cid, title, age, prompts in COPILOT:
            con.execute("INSERT INTO chats_v2 (owner_session_uri, provider_data, metadata) VALUES (?, ?, ?)",
                        ("copilotcli:" + cid, json.dumps({"sdkSessionId": cid}),
                         json.dumps({"data": {"summary": title}})))
            rows = [{"type": "session.start", "data": {"context": {"cwd": str(home / ".copilot/chats" / cid)}}}]
            rows += [{"type": "user.message", "id": f"e{i}", "data": {"content": p, "messageId": f"m{i}"}}
                     for i, p in enumerate(prompts)]
            _write(home / ".copilot/session-state" / cid / "events.jsonl", _jsonl(rows), age)
    return home


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("home", type=Path, help="Empty directory to use as the demo HOME")
    ap.add_argument("--pid", type=int, default=os.getppid(),
                    help="A running process ID that marks Claude Code sessions as live "
                         "(default: your shell, so they stay live while the terminal is open)")
    args = ap.parse_args()
    build(args.home, args.pid)
    print(f"Demo data written to {args.home}")
    print(f"Run: HOME={args.home} python3 server.py --port 8790")


if __name__ == "__main__":
    main()
