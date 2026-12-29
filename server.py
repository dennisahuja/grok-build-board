#!/usr/bin/env python3
"""Local agent board: Grok Build, Claude Code, and VS Code Chat.

  python3 server.py                 # http://127.0.0.1:8787

- Lists open Grok Build sessions (workspaces with agent tabs).
- Session name or chevron: toggles agent details without launching the IDE.
- Open in Grok Build: jumps to that folder in the Agent Window.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sqlite3
import subprocess
import threading
import time
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlencode, urlparse
from uuid import uuid4

HOME = Path.home()
CURSOR_USER = HOME / "Library/Application Support/Cursor/User"
WS_ROOT = CURSOR_USER / "workspaceStorage"
GLOBAL_DB = CURSOR_USER / "globalStorage" / "state.vscdb"
PROJECTS = HOME / ".cursor" / "projects"
CLAUDE = HOME / ".claude"
CODE_STORAGE = HOME / "Library/Application Support/Code/User/workspaceStorage"
COPILOT_STATE = HOME / ".copilot/session-state"
CURSOR_BIN = Path("/Applications/Cursor.app/Contents/Resources/app/bin/cursor")
GROK_BIN = Path("/Applications/Cursor.app/Contents/Resources/app/bin/grok-build")

QUERY_RE = re.compile(r"<user_query>\s*(.*?)\s*</user_query>", re.S)

# Set by main(); used to mark "current" session
CURRENT_PATH: Path | None = None


def open_ro(db: Path) -> sqlite3.Connection | None:
    if not db.is_file():
        return None
    try:
        # Read the WAL too: the IDE may not have checkpointed its latest tab changes.
        return sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=1)
    except sqlite3.Error:
        return None


def word_clip(text: str, hi: int = 20) -> str:
    words = re.findall(r"\S+", text.replace("\n", " ").strip())
    if not words:
        return "(no prompt yet)"
    if len(words) <= hi:
        return " ".join(words)
    return " ".join(words[:hi]) + "…"


def session_name_from_uri(uri: str | None) -> str:
    raw = (uri or "").replace("file://", "")
    name = Path(raw).name or raw or "untitled"
    if name.startswith("Users-") and "-" in name:
        parts = name.split("-")
        if "tickets" in parts:
            i = parts.index("tickets")
            if i + 1 < len(parts):
                return "-".join(parts[i + 1 :])
        return parts[-1]
    return name


def project_dir_for_workspace(fs_path: str | None) -> Path | None:
    if not fs_path:
        return None
    # Match the whole path: different projects can share the same folder name.
    slug = fs_path.strip("/").replace("/", "-")
    for name in (slug, re.sub(r"[^a-zA-Z0-9_-]", "-", slug)):
        if (PROJECTS / name).is_dir():
            return PROJECTS / name
    return None


def search_key(value: str) -> str:
    # PrivateLink, private-link, private_link and private link are equivalent.
    return re.sub(r"[\s_-]+", "", value.casefold())


@lru_cache(maxsize=1024)
def read_prompts(path: Path, mtime_ns: int, size: int) -> tuple:
    """Cache only user prompts in memory. File changes invalidate the cache key."""
    prompts = []
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue  # the last line may still be in flight
            if not isinstance(event, dict) or event.get("role") != "user":
                continue
            content = (event.get("message") or {}).get("content") or []
            raw = content if isinstance(content, str) else "\n".join(
                c.get("text") or "" for c in content
                if isinstance(c, dict) and c.get("type") == "text"
            )
            if "<system_notification>" in raw:
                continue
            match = QUERY_RE.search(raw)
            if not match and raw.lstrip().startswith("<"):
                continue  # never index IDE context or tool messages
            prompt = " ".join((match.group(1) if match else raw).split())
            if prompt:
                prompts.append((prompt, search_key(prompt)))
    return tuple(prompts)


def transcript_files(project: Path | None) -> dict:
    if not project:
        return {}
    directory = project / "agent-transcripts"
    files = {p.stem: p for p in directory.glob("*.jsonl")}
    for path in directory.glob("*/*.jsonl"):
        if path.stem == path.parent.name or path.parent.name not in files:
            files[path.parent.name] = path
    return files


def prompt_history(path: Path | None) -> tuple:
    if path:
        try:
            stat = path.stat()
            return read_prompts(path, stat.st_mtime_ns, stat.st_size), stat.st_mtime
        except OSError:
            pass
    return (), 0


def excerpt(prompt: str, key: str, normalize) -> str:
    # Find the matching word even if it is well beyond the normal 20-word preview.
    words = prompt.split()
    offset = normalize(prompt).find(key)
    index = 0
    for index, word in enumerate(words):
        offset -= len(normalize(word))
        if offset < 0:
            break
    start = max(0, min(index - 7, len(words) - 20))
    return ("…" if start else "") + word_clip(" ".join(words[start:]))


def composer_header(con: sqlite3.Connection | None, composer_id: str) -> dict:
    if not con:
        return {}
    try:
        row = con.execute(
            "SELECT value FROM composerHeaders WHERE composerId=?", (composer_id,)
        ).fetchone()
    except sqlite3.Error:
        return {}
    if not row:
        return {}
    try:
        return json.loads(row[0])
    except json.JSONDecodeError:
        return {}


def agent_state(header):
    if header.get("hasBlockingPendingActions") or header.get("hasPendingPlan"):
        return "waiting"
    return "running" if header.get("unfinishedRunAt") else "idle"


def agent_snapshot() -> dict | None:
    """Read all top-level agent states independently of board filters and open tabs."""
    con = open_ro(GLOBAL_DB)
    if not con:
        return None
    states = {}
    try:
        for cid, wid, value in con.execute(
            "SELECT composerId, workspaceId, value FROM composerHeaders "
            "WHERE coalesce(isArchived, 0)=0 AND coalesce(isSubagent, 0)=0"
        ):
            try:
                header = json.loads(value)
            except (ValueError, TypeError):
                continue
            if not isinstance(header, dict) or header.get("isDraft"):
                continue
            states[cid] = (agent_state(header), wid, header.get("name") or cid[:8])
    except sqlite3.Error:
        return None  # A busy db is not a batch of completed runs.
    finally:
        con.close()
    return states


def agent_events(previous, current):
    for cid, (state, wid, name) in current.items():
        before = previous.get(cid, (None,))[0]
        if state == "waiting" and before != "waiting":
            yield cid, "Needs your input", wid, name
        elif state == "idle" and before == "running":
            yield cid, "Agent finished", wid, name


def notify(title, message):
    # Pass text as arguments, never as AppleScript source. macOS plays the sound once.
    script = '''on run argv
        display notification (item 2 of argv) with title (item 1 of argv) sound name "Glass"
    end run'''
    try:
        subprocess.run(["/usr/bin/osascript", "-", title, message], input=script,
                       text=True, check=True, timeout=5)
        return True
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


class AgentAlerts:
    """One watcher per server, not one per browser tab."""
    def __init__(self, flag):
        self.flag = flag
        self.enabled = flag.is_file()
        self.lock = threading.Lock()
        self.previous = None
        self.error = False
        self.unread = {}

    def by_workspace(self):
        grouped = {}
        with self.lock:
            for cid, (wid, alert) in self.unread.items():
                grouped.setdefault(wid, {})[cid] = alert
        return grouped

    def dismiss(self, alert_id):
        # A click from a stale browser tab must not clear a later notification.
        with self.lock:
            for cid, (_, alert) in self.unread.items():
                if alert["id"] == alert_id:
                    del self.unread[cid]
                    return

    def configure(self, enabled):
        with self.lock:
            if enabled == self.enabled:
                return
            if enabled:
                self.flag.parent.mkdir(parents=True, exist_ok=True)
                self.flag.touch(mode=0o600)
            else:
                self.flag.unlink(missing_ok=True)
            self.enabled = enabled
            self.previous = agent_snapshot() if enabled else None
            self.error = enabled and self.previous is None

    def poll(self):
        with self.lock:
            if not self.enabled:
                return
            current = agent_snapshot()
            if current is None:
                self.error = True
                return
            previous, self.previous = self.previous, current
            self.error = False
            if previous is None:
                return  # Baseline on startup; don't replay old approvals.
        for cid, reason, wid, name in agent_events(previous, current):
            if self.previous is not current:
                break  # Switched off while delivering a batch.
            try:
                meta = json.loads((WS_ROOT / (wid or "") / "workspace.json").read_text())
                session = session_name_from_uri(unquote(meta.get("folder") or ""))
            except (OSError, ValueError, AttributeError):
                session = "Grok Build"
            if not notify(f"{reason} · {session}", word_clip(name)):
                self.error = True
                continue
            with self.lock:
                self.unread[cid] = (wid, {
                    "id": uuid4().hex, "at": time.time(),
                    "kind": "input" if current[cid][0] == "waiting" else "finished",
                })

    def run(self):
        while True:
            self.poll()
            time.sleep(2)


alerts = AgentAlerts(HOME / ".config" / "grok-build-board" / "notifications-enabled")


def _ms_to_s(v) -> float:
    if not v:
        return 0.0
    v = float(v)
    return v / 1000.0 if v > 10_000_000_000 else v


def _is_current(fs: str) -> bool:
    if CURRENT_PATH is None:
        return False
    try:
        return Path(fs).resolve() == CURRENT_PATH.resolve()
    except OSError:
        return False


def open_window_paths() -> set[str]:
    """Folders in currently open Grok Build / Cursor windows."""
    storage = CURSOR_USER / "globalStorage" / "storage.json"
    out: set[str] = set()
    try:
        data = json.loads(storage.read_text())
    except (OSError, json.JSONDecodeError):
        return out
    ws = data.get("windowsState") or {}
    for w in ws.get("openedWindows") or []:
        folder = unquote((w.get("folder") or "").replace("file://", ""))
        if folder:
            out.add(folder.rstrip("/"))
    last = ws.get("lastActiveWindow") or {}
    folder = unquote((last.get("folder") or "").replace("file://", ""))
    if folder:
        out.add(folder.rstrip("/"))
    if CURRENT_PATH is not None:
        out.add(str(CURRENT_PATH).rstrip("/"))
    return out


def iter_open_workspaces(history=False, workspace_id=None) -> list[dict]:
    """Keep notifying chats visible even if their tabs have since closed."""
    out: list[dict] = []
    if not WS_ROOT.is_dir():
        return out
    unread = alerts.by_workspace()
    for d in WS_ROOT.iterdir():
        if workspace_id is not None and d.name != workspace_id:
            continue
        wj, db = d / "workspace.json", d / "state.vscdb"
        if not wj.is_file():
            continue
        try:
            meta = json.loads(wj.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        folder = meta.get("folder") or ""
        fs = unquote(folder.replace("file://", ""))
        if not fs:
            continue
        con = open_ro(db)
        cdata = {}
        if con:
            try:
                row = con.execute(
                    "SELECT value FROM ItemTable WHERE key='composer.composerData'"
                ).fetchone()
                if row:
                    cdata = json.loads(row[0]) or {}
            except (sqlite3.Error, json.JSONDecodeError):
                pass
            finally:
                con.close()
        notices = unread.get(d.name, {})
        selected = list(dict.fromkeys([*(cdata.get("selectedComposerIds") or []), *notices]))
        if selected or history:
            out.append({
                "workspace_id": d.name,
                "path": fs,
                "session": session_name_from_uri(fs),
                "selected": selected,
                "alerts": notices,
                "focused": cdata.get("lastFocusedComposerIds") or [],
                "project_dir": project_dir_for_workspace(fs),
                "current": _is_current(fs),
            })
    return out


def build_agents(ws: dict, gcon: sqlite3.Connection | None, query="", summary=False) -> list[dict]:
    agents = []
    focused = ws.get("focused") or []
    files = transcript_files(ws["project_dir"])
    ids = set(ws["selected"])
    normalize = search_key if search_key(query) else str.casefold
    key = normalize(query)
    workspace_match = key in normalize(ws["path"]) or key in normalize(ws["session"])
    if query:
        ids.update(files)
        if gcon:
            try:
                ids.update(row[0] for row in gcon.execute(
                    "SELECT composerId FROM composerHeaders WHERE workspaceId=? "
                    "AND coalesce(isSubagent, 0)=0", (ws["workspace_id"],)
                ))
            except sqlite3.Error:
                pass
    for cid in ids:
        hdr = composer_header(gcon, cid)
        history, t_mtime = prompt_history(files.get(cid))
        name = hdr.get("name") or cid[:8]
        if cid not in ws["selected"] and not history and not hdr.get("name"):
            continue
        matches = []
        if query:
            matches = [p for p, indexed in reversed(history)
                       if key in (indexed if normalize is search_key else p.casefold())]
            if not matches and not workspace_match and key not in normalize(name):
                continue
        updated_s = max(_ms_to_s(hdr.get("lastUpdatedAt")), t_mtime or 0)
        age = time.time() - updated_s
        agent = {"live": age < 15 * 60, "updated_at": updated_s, "match_count": len(matches),
                 "alert": ws.get("alerts", {}).get(cid)}
        if not summary:
            agent.update({
                "id": cid, "name": name,
                "mode": hdr.get("unifiedMode") or hdr.get("forceMode") or "agent",
                "focused": bool(focused and focused[0] == cid),
                "prompt": word_clip(history[-1][0] if history else "") if not matches else "",
                "matches": [excerpt(p, key, normalize) for p in matches],
            })
        agents.append(agent)
    if not summary:
        agents.sort(key=lambda a: (-(a["alert"] or {}).get("at", 0), not a["match_count"],
                                   not a["focused"], -a["updated_at"], a["id"]))
    return agents


def alert_summary(notices):
    return {"alert_count": len(notices), "last_alert": max((a["at"] for a in notices), default=0)}


def read_object(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def chat_events(path):
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                yield event


def claude_chat(path):
    cwd, title, prompts = "", "", []
    for event in chat_events(path):
        if not cwd and isinstance(event.get("cwd"), str):
            cwd = event["cwd"]
        if event.get("type") == "custom-title":
            title = event.get("customTitle") or ""
        if (event.get("type") != "user" or event.get("isMeta") or event.get("isSidechain")
                or event.get("isCompactSummary") or "toolUseResult" in event):
            continue
        msg = event.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list):
            if any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
                continue
            content = "\n".join(c["text"] for c in content if isinstance(c, dict)
                                and c.get("type") == "text" and isinstance(c.get("text"), str))
        if isinstance(content, str):
            content = re.sub(r"<ide_(opened_file|selection)>.*?</ide_\1>", "", content, flags=re.S).strip()
        if isinstance(content, str) and not content.startswith("<"):
            prompts.append(content)
    return cwd, title, prompts


def vscode_chat(path):
    """VS Code stores a snapshot followed by incremental edits. Ignore responses."""
    title, requests = "", []
    for event in chat_events(path):
        kind, key, value = event.get("kind"), event.get("k"), event.get("v")
        if kind == 0 and isinstance(value, dict):
            title = value.get("customTitle") or ""
            requests = value.get("requests") if isinstance(value.get("requests"), list) else []
        elif key == ["customTitle"] and kind == 1:
            title = value
        elif key == ["requests"] and kind == 1 and isinstance(value, list):
            requests = list(value)
        elif key == ["requests"] and kind == 2:
            start = event.get("i", len(requests))
            if isinstance(start, int) and isinstance(value, list):
                requests[start:] = value
    prompts = []
    for request in requests:
        if not isinstance(request, dict) or request.get("hiddenFromTranscript"):
            continue
        message = request.get("message")
        text = message.get("text") if isinstance(message, dict) else message
        if isinstance(text, str):
            prompts.append(text)
    return "", title, prompts


def copilot_chat(path):
    """Read only original SDK turns, never hooks, transformed inputs or tool output."""
    cwd, prompts, seen = "", [], set()
    for event in chat_events(path):
        data = event.get("data")
        if not isinstance(data, dict):
            continue
        if event.get("type") == "session.start":
            context = data.get("context")
            if isinstance(context, dict) and isinstance(context.get("cwd"), str):
                cwd = context["cwd"]
        # VS Code also sets parentAgentTaskId on ordinary top-level user prompts.
        elif event.get("type") == "user.message":
            content = data.get("content")
            if not isinstance(content, str) or not content.strip():
                continue
            message_id = data.get("messageId") or event.get("id")
            if isinstance(message_id, str):
                if message_id in seen:
                    continue
                seen.add(message_id)
            prompts.append(content)
    return cwd, "", prompts


@lru_cache(maxsize=512)
def local_chat(source, path, mtime_ns, size):
    reader = {"claude": claude_chat, "vscode": vscode_chat, "copilot": copilot_chat}[source]
    cwd, title, prompts = reader(path)
    history = tuple((p, search_key(p)) for p in (" ".join(t.split()) for t in prompts) if p)
    return cwd, title if isinstance(title, str) else "", history


def live_claude_sessions():
    live = {}
    for path in (CLAUDE / "sessions").glob("*.json"):
        meta = read_object(path)
        cid, pid = meta.get("sessionId"), meta.get("pid")
        if not isinstance(cid, str) or not isinstance(pid, int) or pid <= 0:
            continue
        try:
            os.kill(pid, 0)  # Existence check only; stale PID files can survive an exit.
        except (OSError, OverflowError):
            continue
        live[cid] = meta
    return live


def code_folder(directory):
    uri = read_object(directory / "workspace.json").get("folder")
    if isinstance(uri, str) and uri.startswith("file:///"):
        return unquote(urlparse(uri).path)
    return ""


def copilot_catalog():
    """VS Code's chat URI and the underlying Copilot SDK session ID are different."""
    con = open_ro(CODE_STORAGE.parent / "globalStorage/agent-host.db")
    if not con:
        return {}
    catalog = {}
    try:
        for provider, metadata in con.execute(
            "SELECT provider_data, metadata FROM chats_v2 "
            "WHERE owner_session_uri LIKE 'copilotcli:%' "
            "AND coalesce(archived, 0)=0 AND coalesce(tombstoned, 0)=0"
        ):
            try:
                cid = json.loads(provider).get("sdkSessionId")
                if not isinstance(cid, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", cid):
                    continue
                catalog.setdefault(cid, "")
                title = json.loads(metadata).get("data", {}).get("summary")
                if isinstance(title, str) and title.strip():
                    catalog[cid] = title.strip()
            except (ValueError, TypeError, AttributeError):
                continue
    except sqlite3.Error:
        return {}  # Older versions use only workspaceStorage/chatSessions.
    finally:
        con.close()
    return catalog


def copilot_chats(history, workspace_id):
    for cid, title in copilot_catalog().items():
        wid = "vscode:copilot:" + cid
        if workspace_id and workspace_id != wid:
            continue
        path = COPILOT_STATE / cid / "events.jsonl"
        try:
            stat = path.stat()
            saved = time.time() - stat.st_mtime >= 15 * 60
            if saved and not history:
                continue
            folder, _, prompts = local_chat("copilot", path, stat.st_mtime_ns, stat.st_size)
        except OSError:
            continue
        if not prompts:
            continue
        # A no-folder chat's SDK cwd is an internal scratch directory, not a project.
        if not folder.startswith("/") or Path(folder).is_relative_to(COPILOT_STATE.parent / "chats"):
            folder = ""
        yield wid, folder, cid, title or "Copilot Chat", prompts, stat.st_mtime, saved, "Copilot"


def other_chats(source, history, workspace_id, details):
    """Yield chat metadata; parse user messages only for details, history or search."""
    if source in ("all", "claude"):
        live = live_claude_sessions()
        files = {f.stem: f for f in (CLAUDE / "projects").glob("*/*.jsonl")}
        for cid in (files.keys() | live.keys() if history else live.keys()):
            wid = "claude:" + cid
            if workspace_id and workspace_id != wid:
                continue
            meta = live.get(cid, {})
            folder, title, prompts = meta.get("cwd"), "", ()
            updated = meta.get("updatedAt") or meta.get("startedAt")
            updated = _ms_to_s(updated) if isinstance(updated, (int, float)) else 0
            path = files.get(cid)
            if path:
                try:
                    stat = path.stat()
                    updated = max(updated, stat.st_mtime)
                    if details or history or not folder:
                        cwd, title, prompts = local_chat("claude", path, stat.st_mtime_ns, stat.st_size)
                        folder = folder or cwd
                except OSError:
                    pass
            if isinstance(folder, str) and folder.startswith("/") and (meta or prompts):
                status = meta.get("status") or ("active" if meta else "saved")
                yield wid, folder, cid, title, prompts, updated, not meta, str(status)
    if source in ("all", "vscode"):
        sdk_ids = set()
        sdk_detail = workspace_id and workspace_id.startswith("vscode:copilot:")
        for chat in copilot_chats(history, workspace_id if sdk_detail else None):
            sdk_ids.add(chat[2])
            if not workspace_id or sdk_detail:
                yield chat
        if sdk_detail:
            return
        for directory in CODE_STORAGE.glob("*"):
            wid = "vscode:" + directory.name
            if workspace_id and workspace_id != wid:
                continue
            folder = code_folder(directory)
            if not folder:
                continue
            for path in (directory / "chatSessions").glob("*.jsonl"):
                if path.stem in sdk_ids:
                    continue
                try:
                    stat = path.stat()
                    saved = time.time() - stat.st_mtime >= 15 * 60
                    if saved and not history:
                        continue
                    _, title, prompts = local_chat("vscode", path, stat.st_mtime_ns, stat.st_size)
                except OSError:
                    continue
                if prompts:
                    yield wid, folder, path.stem, title, prompts, stat.st_mtime, saved, "Chat"


def other_sessions(source, history=False, query="", workspace_id=None):
    normalize = search_key if search_key(query) else str.casefold
    key = normalize(query)
    grouped = {}
    for wid, folder, cid, title, prompts, updated, saved, mode in other_chats(
            source, history or bool(query), workspace_id, bool(workspace_id)):
        app = "Claude Code" if wid.startswith("claude:") else "VS Code"
        matches = [p for p, indexed in reversed(prompts)
                   if query and key in (indexed if normalize is search_key else p.casefold())]
        copilot = wid.startswith("vscode:copilot:")
        label = "VS Code · Copilot" if copilot else app
        if query and not matches and not any(key in normalize(s) for s in (folder, label, title)):
            continue
        row = grouped.setdefault(wid, {
            "workspace_id": wid, "session": title if copilot else session_name_from_uri(folder),
            "path": folder, "label": label,
            "app": app, "current": False, "saved": True, "updated_at": 0,
            "agent_count": 0, "live_count": 0, "match_count": 0, "alert_count": 0, "last_alert": 0,
        })
        recent = time.time() - updated < 15 * 60
        row["saved"] &= saved
        row["agent_count"] += 1
        row["live_count"] += int(recent)
        row["match_count"] += len(matches)
        row["updated_at"] = max(row["updated_at"], updated)
        if workspace_id:
            row.setdefault("agents", []).append({
                "id": cid, "name": title or (word_clip(prompts[0][0], 8) if prompts else app),
                "mode": mode, "updated_at": updated, "live": recent,
                "prompt": word_clip(prompts[-1][0]) if prompts else "(no prompt yet)",
                "matches": [excerpt(p, key, normalize) for p in matches],
            })
        if app == "Claude Code" and re.fullmatch(r"[0-9a-fA-F-]{36}", cid):
            row["resume"] = f"cd -- {shlex.quote(folder)} && claude --resume {cid}"
    return list(grouped.values())


def session_index(include_all: bool = False, query: str = "", source: str = "all") -> dict:
    """List sessions without agent bodies (except counts / live hint)."""
    raw = iter_open_workspaces(history=bool(query)) if source in ("all", "grok") else []
    gcon = open_ro(GLOBAL_DB)
    open_paths = open_window_paths()
    sessions = []
    try:
        for ws in raw:
            is_open = ws["path"].rstrip("/") in open_paths or ws["current"]
            if not query and not include_all and open_paths and not is_open and not ws["alerts"]:
                continue
            # An old search match must not make an active session look inactive.
            live_n = 0
            newest = 0.0
            for cid in ws["selected"]:
                hdr = composer_header(gcon, cid)
                updated_s = _ms_to_s(hdr.get("lastUpdatedAt"))
                if ws["project_dir"]:
                    transcript = ws["project_dir"] / "agent-transcripts" / cid / f"{cid}.jsonl"
                    try:
                        updated_s = max(updated_s, transcript.stat().st_mtime)
                    except OSError:
                        pass
                newest = max(newest, updated_s)
                if time.time() - updated_s < 15 * 60:
                    live_n += 1
            if query:
                agents = build_agents(ws, gcon, query, summary=True)
                if agents:
                    sessions.append({
                        "workspace_id": ws["workspace_id"], "session": ws["session"],
                        "path": ws["path"], "current": ws["current"], "saved": not is_open,
                        "agent_count": len(agents),
                        **alert_summary([a["alert"] for a in agents if a["alert"]]),
                        "match_count": sum(a["match_count"] for a in agents),
                        "live_count": sum(a["live"] for a in agents),
                        "updated_at": max(newest, max(a["updated_at"] for a in agents)),
                    })
                continue
            sessions.append(
                {
                    "workspace_id": ws["workspace_id"],
                    "session": ws["session"],
                    "path": ws["path"],
                    "current": ws["current"],
                    "saved": bool(open_paths) and not is_open,
                    **alert_summary(ws["alerts"].values()),
                    "agent_count": len(ws["selected"]),
                    "live_count": live_n,
                    "updated_at": newest,
                    "open_url": "/api/open?" + urlencode({"path": ws["path"]}),
                    "detail_url": "/api/session?" + urlencode({"id": ws["workspace_id"]}),
                }
            )
    finally:
        if gcon:
            gcon.close()

    for session in sessions:
        session["app"] = "Grok Build"
    sessions.extend(other_sessions(source, include_all or source in ("claude", "vscode"), query))
    sessions.sort(
        key=lambda s: (-s["last_alert"], not s["current"], -(s["updated_at"] or 0), s["session"])
    )
    return {
        "product": "Local agent board",
        "notifications": alerts.enabled,
        "notification_error": alerts.error,
        "generated_at": time.time(),
        "generated_at_iso": time.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "session_count": len(sessions),
        "sessions": sessions,
        "filtered_to_open_windows": not (include_all or query),
    }


def session_detail(workspace_id: str, query: str = "", history=False) -> dict | None:
    if workspace_id.startswith(("claude:", "vscode:")):
        app = workspace_id.split(":", 1)[0]
        rows = other_sessions(app, history, query, workspace_id)
        if not rows:
            return None
        rows[0]["agents"].sort(key=lambda a: -a["updated_at"])
        return rows[0]
    raw = iter_open_workspaces(history=bool(query), workspace_id=workspace_id)
    if not raw:
        return None
    ws = raw[0]
    gcon = open_ro(GLOBAL_DB)
    try:
        agents = build_agents(ws, gcon, query)
    finally:
        if gcon:
            gcon.close()
    return {
        "workspace_id": ws["workspace_id"],
        "session": ws["session"],
        "path": ws["path"],
        "current": ws["current"],
        "agent_count": len(agents),
        "agents": agents,
        "generated_at": time.time(),
    }


def resource_totals(output: str) -> dict:
    """Assign each process to one app, even when Claude runs inside VS Code."""
    apps = {app: {"cpu_percent": 0.0, "ram_bytes": 0, "process_count": 0}
            for app in ("Grok Build", "Claude Code", "VS Code")}
    for line in output.splitlines():
        fields = line.split(None, 2)
        if len(fields) != 3:
            continue
        percent, kib, command = fields
        name = os.path.basename(command).split(":", 1)[0]
        if name in ("claude", "claude-code"):
            app = "Claude Code"
        elif (command.endswith(("/Visual Studio Code.app/Contents/MacOS/Code",
                                "/Visual Studio Code - Insiders.app/Contents/MacOS/Code - Insiders"))
              or re.fullmatch(r"Code(?: - Insiders)? Helper(?: \([^)]+\))?", name)):
            app = "VS Code"
        elif (command.endswith(("/Cursor.app/Contents/MacOS/Cursor",
                                "/Grok Build.app/Contents/MacOS/Grok Build"))
              or name == "grok-agents"
              or re.fullmatch(r"(?:Cursor|Grok Build) Helper(?: \([^)]+\))?", name)):
            app = "Grok Build"
        else:
            continue
        apps[app]["cpu_percent"] += float(percent)
        apps[app]["ram_bytes"] += int(kib) * 1024
        apps[app]["process_count"] += 1
    for values in apps.values():
        values["cpu_percent"] = round(values["cpu_percent"], 1)
    return {"apps": apps, "cpu_percent": round(sum(v["cpu_percent"] for v in apps.values()), 1),
            "ram_bytes": sum(v["ram_bytes"] for v in apps.values()),
            "process_count": sum(v["process_count"] for v in apps.values())}


# Share a recent reading between tabs. Nothing runs unless the UI requests it.
_usage_lock = threading.Lock()
_usage_cache = None


def resource_usage() -> dict:
    global _usage_cache
    with _usage_lock:
        if _usage_cache and time.monotonic() - _usage_cache[0] < 2:
            return _usage_cache[1]
        output = subprocess.check_output(
            ["/bin/ps", "-U", str(os.getuid()), "-ww", "-o", "pcpu=,rss=,comm="],
            env={**os.environ, "LC_ALL": "C"}, text=True, errors="replace", timeout=2,
        )
        totals = resource_totals(output)
        _usage_cache = (time.monotonic(), totals)
        return totals


def open_in_grok_build(folder: str) -> dict:
    path = Path(folder).expanduser()
    if not path.is_dir():
        return {"ok": False, "error": f"not a directory: {folder}"}
    bin_path = GROK_BIN if GROK_BIN.is_file() else CURSOR_BIN
    if not bin_path.is_file():
        # fallback: macOS open with cursor URL
        url = "cursor://file" + path.resolve().as_posix()
        try:
            subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {"ok": True, "via": "open", "url": url, "path": str(path)}
        except OSError as e:
            return {"ok": False, "error": str(e)}
    cmd = [str(bin_path), "--glass", "-r", str(path.resolve())]
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True, "via": "cli", "cmd": cmd, "path": str(path)}
    except OSError as e:
        return {"ok": False, "error": str(e)}


FAVICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <rect width="64" height="64" rx="14" fill="#0f1210"/>
  <path d="M14 40 L32 12 L50 40 Z" fill="none" stroke="#c8f06c" stroke-width="4" stroke-linejoin="round"/>
  <circle cx="32" cy="36" r="5" fill="#c8f06c"/>
</svg>
"""

HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Local agent board</title>
<link rel="icon" href="/favicon.svg" type="image/svg+xml" />
<link rel="apple-touch-icon" href="/favicon.svg" />
<script>
  // Restore the theme before the first paint, even on a slow refresh.
  const themeKey = "grok-board-theme";
  try {
    if (localStorage.getItem(themeKey) === "light") document.documentElement.dataset.theme = "light";
  } catch { /* Storage is optional. */ }
</script>
<style>
  :root {
    color-scheme: dark;
    --bg: #101311;
    --panel: #181c19;
    --ink: #f0f3ed;
    --muted: #a1ada4;
    --line: #303832;
    --accent: #c8f06c;
    --accent-line: #495a39;
    --live: #5ee0a0;
    --stale: #6b7368;
    --error: #ffc18c;
    --control: #dfe6dd;
    --hover: #2b342c;
    --strong-line: #566358;
    --selected: #303b2a;
    --columns: #141815;
    --current: #1d251b;
    --details: #121613;
    --prompt: #c4cfc5;
    --mono: "IBM Plex Mono", "SF Mono", ui-monospace, Menlo, monospace;
    --sans: "IBM Plex Sans", "Segoe UI", system-ui, sans-serif;
  }
  :root[data-theme="light"] {
    color-scheme: light;
    --bg: #f6f8f5;
    --panel: #fff;
    --ink: #18221b;
    --muted: #526157;
    --line: #d5ded5;
    --accent: #39630f;
    --accent-line: #a5bf8a;
    --live: #087249;
    --stale: #818d82;
    --error: #a33d0d;
    --control: #27372c;
    --hover: #e7efe5;
    --strong-line: #869884;
    --selected: #deedcc;
    --columns: #eef3ed;
    --current: #f0f8e8;
    --details: #f8faf7;
    --prompt: #34473b;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; min-height: 100%; background: var(--bg); color: var(--ink); font-family: var(--sans); }
  [hidden] { display: none !important; }
  .wrap {
    display: grid; grid-template-columns: clamp(206px, 17vw, 254px) minmax(0, 1fr);
    height: 100vh; height: 100dvh; min-height: 300px;
  }
  .sidebar {
    display: flex; flex-direction: column; padding: 22px 14px 18px; gap: 24px;
    background: var(--columns); border-right: 1px solid var(--line); overflow: auto;
  }
  .toolbar, .brand, .sync, .actions, .search, .activity, .detail-head {
    display: flex; align-items: center; gap: 8px;
  }
  .brand { font-size: 18px; font-weight: 620; letter-spacing: -.03em; padding: 0 6px; }
  .brand img { width: 32px; height: 32px; }
  .sync, #counts, .path, .activity, .empty, .loading, .side-label, #stamp { color: var(--muted); }
  .sync, #stamp { font-size: 13px; font-variant-numeric: tabular-nums; }
  .sync { font-weight: 550; }
  #stamp { display: block; margin-top: 5px; }
  .side-label { margin: 0 10px 8px; font-size: 12px; font-weight: 600; letter-spacing: .04em; }
  #settings { padding-top: 18px; border-top: 1px solid var(--line); }
  #settings-button { display: none; }
  .sidebar .setting, .filters button {
    width: 100%; justify-content: flex-start; border: 0; padding: 0 10px; font-size: 14px;
    gap: 9px; min-height: 39px; text-align: left;
  }
  .setting svg { color: var(--muted); }
  .setting span { background: var(--stale); flex: 0 0 32px; height: 18px; padding: 3px; margin-left: auto; border-radius: 12px; }
  .setting span::after { content: ""; display: block; background: white; width: 12px; height: 12px; border-radius: 50%; }
  .setting[aria-checked=true] span { background: var(--accent); }
  .setting[aria-checked=true] span::after { background: var(--panel); transform: translateX(14px); }
  #alert-info, #alert-message { font-size: 13px; line-height: 1.45; margin: 0 10px 8px; color: var(--muted); }
  #alert-message.error { color: var(--error); }
  #alert-test { font-size: 13px; margin: 0 0 6px 8px; min-height: 32px; padding-inline: 9px; }
  #usage { margin: 0 2px 6px; font-size: 12px; color: var(--muted); font-variant-numeric: tabular-nums; }
  #usage table { border-collapse: collapse; width: 100%; font-size: inherit; }
  #usage th, #usage td { text-align: right; padding: 4px 0; font-weight: 450; white-space: nowrap; }
  #usage th:first-child { text-align: left; }
  #usage tbody, #usage tfoot { color: var(--ink); }
  #usage tfoot { border-top: 1px solid var(--line); color: var(--accent); }
  #usage-caption { margin: 0 0 8px; font-size: 12px; line-height: 1.4; }
  #usage small { display: block; margin-top: 4px; font-size: 12px; }
  .app-picker { display: flex; gap: 8px; align-items: center; width: min(530px, 58%); }
  .app-picker .search { flex: 1; min-width: 0; }
  #source { background: var(--panel); color: var(--ink); border: 1px solid var(--line);
    border-radius: 8px; font: 500 13px var(--sans); height: 42px; padding: 0 8px; cursor: pointer; }
  #source:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  .session-app { display: block; font-size: 12px; color: var(--muted); margin-top: 2px; font-weight: 400; }
  .session[data-source="claude"] .session-app { color: var(--error); }
  .session[data-source="vscode"] .session-app { color: var(--live); }
  .btn-open .copy { display: none; }
  .session[data-source="claude"] .btn-open .copy { display: inline; }
  .session[data-source="claude"] .btn-open .external { display: none; }
  @media (min-width: 921px) and (max-width: 1280px) {
    .sidebar .setting { gap: 6px; padding-inline: 6px; }
  }
  @media (min-width: 921px) and (max-height: 740px) {
    .sidebar { padding-block: 12px; gap: 12px; }
    #settings, .connection { padding-top: 10px; }
    .sidebar .setting, .filters button { min-height: 34px; }
  }
  @media (min-width: 921px) and (max-height: 670px) {
    .sidebar { padding-block: 8px; gap: 8px; }
    .sidebar .side-label { margin-bottom: 3px; }
    #usage th, #usage td { padding-block: 2px; }
    .sidebar .setting, .filters button { min-height: 32px; }
    .connection { display: flex; align-items: center; gap: 8px; padding: 8px 4px 0; }
    #stamp { margin: 0; font-size: 11px; }
  }
  .connection { margin-top: auto; padding: 14px 10px 0; border-top: 1px solid var(--line); }
  .sync::before, .activity::before, .status {
    content: ""; width: 7px; height: 7px; border-radius: 50%; background: var(--stale);
  }
  .sync.ok::before, .recent::before, .status.live { background: var(--live); }
  .sync.error, .error { color: var(--error); }
  .sync.error::before { background: currentColor; }
  main {
    min-width: 0; min-height: 0; display: flex; flex-direction: column;
    padding: clamp(14px, 2.5vh, 26px) clamp(16px, 2vw, 36px);
  }
  h1 { font-size: 25px; letter-spacing: -.035em; margin: 0; font-weight: 600; line-height: 1.2; }
  #counts { font-size: 13px; margin: 4px 0 0; line-height: 1.35; }
  .toolbar { justify-content: space-between; gap: 14px; margin-bottom: clamp(12px, 2vh, 20px); }
  svg { width: 17px; height: 17px; fill: none; stroke: currentColor; stroke-width: 1.7;
    stroke-linecap: round; stroke-linejoin: round; flex-shrink: 0; }
  .search, button { border: 1px solid var(--line); border-radius: 8px; }
  .search { width: min(420px, 49%); flex-shrink: 0; padding: 0 12px; color: var(--muted); background: var(--panel); }
  .search input { width: 100%; min-width: 0; height: 40px; font: inherit; font-size: 14px;
    background: none; border: 0; outline: none; color: var(--ink); }
  .search input::placeholder { color: var(--muted); }
  kbd { font: 12px var(--mono); padding: 2px 5px; border: 1px solid var(--strong-line); border-radius: 4px; }
  .search:focus-within kbd, input:not(:placeholder-shown) + kbd { display: none; }
  button { min-height: 36px; padding: 0 12px; display: inline-flex; gap: 6px; align-items: center;
    justify-content: center; font: 500 13px var(--sans); white-space: nowrap; cursor: pointer;
    color: var(--control); background: transparent; }
  button:hover:not(:disabled) { background: var(--hover); border-color: var(--strong-line); }
  button:disabled { opacity: .6; cursor: wait; }
  button:focus-visible, .search:focus-within { outline: 2px solid var(--accent); outline-offset: 2px; }
  .filters { display: grid; gap: 3px; }
  .filters button { color: var(--control); }
  .filters [aria-pressed=true] { background: var(--selected); color: var(--accent); }
  .filters span { margin-left: auto; font-variant-numeric: tabular-nums; font-size: 13px; }
  .workspace { display: flex; gap: 14px; min-height: 0; align-items: flex-start; flex: 1; }
  .board, #inspector {
    min-width: 0; max-height: 100%; border: 1px solid var(--line); background: var(--panel);
    border-radius: 12px; overflow: auto; scrollbar-color: var(--strong-line) transparent; scrollbar-width: thin;
  }
  .board { flex: 1; container: board / inline-size; }
  #inspector { width: clamp(325px, 43%, 620px); background: var(--details); }
  .detail-head {
    position: sticky; top: 0; z-index: 1; justify-content: space-between;
    padding: 14px 16px; border-bottom: 1px solid var(--line); background: var(--panel);
  }
  .detail-head > div { min-width: 0; }
  .detail-head h2 { overflow-wrap: anywhere; }
  #close-details { width: 32px; min-height: 32px; padding: 0; flex-shrink: 0; }
  .columns, .session-head {
    display: grid; grid-template-columns: minmax(0, 1fr) 42px 96px 192px;
    gap: 12px; align-items: center; padding: 0 16px;
  }
  .columns { position: sticky; top: 0; z-index: 1; background: var(--columns); color: var(--muted);
    font-size: 12px; font-weight: 550; height: 36px; }
  .columns span:last-child { text-align: right; }
  .session { border-top: 1px solid var(--line); }
  .session-head { min-height: clamp(40px, calc((100dvh - 150px) / var(--rows, 10)), 60px); padding-block: 4px; }
  .session.current { background: var(--current); }
  .session:hover { background: var(--hover); }
  .session.expanded { box-shadow: inset 3px 0 var(--accent); background: var(--selected); }
  .identity, .session-name { min-width: 0; }
  h2 { font-size: 15px; font-weight: 550; margin: 0; letter-spacing: -.015em; }
  .btn-toggle {
    width: 100%; min-height: 32px; padding: 0; border: 0; gap: 8px; justify-content: flex-start;
    text-align: left; font: inherit; letter-spacing: inherit; color: var(--ink); border-radius: 4px;
  }
  .btn-toggle:hover:not(:disabled) { background: transparent; color: var(--accent); }
  .chevron { width: 16px; height: 16px; color: var(--muted); stroke-width: 2; }
  .btn-toggle:hover .chevron, .current .chevron, .expanded .chevron { color: var(--accent); }
  .btn-toggle[aria-expanded=true] .chevron { transform: rotate(90deg); }
  .session-label { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .session-title::after { font-size: 12px; font-weight: 500; }
  .current .session-title::after { content: "Current"; color: var(--accent); }
  .saved .session-title::after { content: "Saved"; color: var(--muted); }
  .path { margin-top: 4px; display: block; font: 12px/1.4 var(--mono); overflow-wrap: anywhere; }
  .number, .activity { font-size: 13px; font-variant-numeric: tabular-nums; }
  .number, .columns span:nth-child(2) { text-align: center; }
  .recent { color: var(--live); }
  .actions { justify-content: end; gap: 6px; }
  .actions button { min-height: 32px; padding-inline: 8px; gap: 5px; border-radius: 6px; }
  .actions svg { width: 15px; height: 15px; }
  .btn-open { color: var(--accent); border-color: transparent; }
  .actions .inactivity { width: 32px; padding: 0; color: var(--error); border: 0; }
  .actions .inactivity svg { width: 17px; height: 17px; }
  .actions .inactivity:disabled { visibility: hidden; }
  .tabs { padding-inline: 16px; }
  .tab {
    display: grid; grid-template-columns: 7px minmax(0,1fr); gap: 8px;
    padding: 10px 0; border-top: 1px solid var(--line); overflow-wrap: anywhere;
  }
  .tab:first-child { border-top: none; }
  .status { margin-top: 7px; }
  .tab-title { font-size: 15px; font-weight: 550; margin: 0 0 4px; }
  .session-title, .tab-heading { display: flex; align-items: center; gap: 4px 8px; }
  .tab-heading { margin-bottom: 4px; flex-wrap: wrap; }
  .tab-heading .tab-title { margin: 0; min-width: 0; }
  .alert-count, .alert-tag {
    display: inline-flex; align-items: center; gap: 5px; border-radius: 6px;
    padding: 3px 7px; font-size: 12px; font-weight: 550; color: var(--accent);
    background: var(--selected); white-space: nowrap; flex-shrink: 0;
  }
  .alert-count svg { width: 14px; height: 14px; }
  .alert-tag { padding: 0 0 0 8px; color: var(--live); background: var(--current); }
  .alert-tag.input { color: var(--error); background: color-mix(in srgb, var(--error) 10%, var(--details)); }
  .alert-tag button { min-height: 28px; width: 28px; padding: 0; border: 0; color: inherit; }
  .alert-tag svg { width: 15px; height: 15px; }
  .tab.notified { background: color-mix(in srgb, var(--accent) 5%, var(--details));
    box-shadow: inset 3px 0 var(--accent); margin-left: -12px; padding-left: 12px; }
  .tab.notified.input { box-shadow: inset 3px 0 var(--error); }
  .mode, .when { font-size: 12px; font-weight: 400; color: var(--muted); }
  .mode { text-transform: capitalize; padding-left: 8px; }
  .focused .mode { color: var(--accent); }
  .prompt { margin: 0; font-size: 14px; line-height: 1.45; color: var(--prompt); }
  .match-info { display: block; font-size: 12px; color: var(--accent); margin-top: 5px; white-space: normal; }
  .tab summary { cursor: pointer; font-size: 13px; color: var(--accent); padding: 8px 0; }
  .tab details .prompt { border-left: 2px solid var(--accent-line); margin: 6px 0 12px; padding-left: 12px; }
  mark { background: var(--selected); color: var(--accent); font-weight: 600; border-radius: 3px; }
  .when { white-space: nowrap; margin-left: auto; }
  .empty, .loading { padding: 22px 0; font-size: 14px; }
  #empty { text-align: center; padding: 36px 12px; }
  #reset { margin-left: 10px; }
  .board, #inspector { scroll-padding-top: 42px; }
  #inspector { scroll-padding-top: 94px; }
  @container board (max-width: 795px) {
    .columns, .session-head { grid-template-columns: minmax(0, 1fr) 36px 82px 70px; gap: 10px; padding-inline: 12px; }
    .btn-open span { display: none; }
    .actions .btn-open { width: 32px; border-color: var(--accent-line); }
    .actions .btn-open svg { width: 17px; height: 17px; }
  }
  @container board (max-width: 580px) {
    .columns, .session-head { grid-template-columns: minmax(0, 1fr) 32px 76px 70px; gap: 7px; padding-inline: 10px; }
    .btn-toggle, .session-title { gap: 5px; }
    .identity { font-size: 14px; }
    .session-title::after { display: none; }
    .current .session-label { color: var(--accent); }
    .alert-count { padding: 3px 5px; }
    .alert-count svg { display: none; }
  }
  @container board (max-width: 430px) {
    .columns, .session-head { grid-template-columns: minmax(0, 1fr) 30px 82px; }
    .columns span:nth-child(3), .activity { display: none; }
    .btn-toggle, .actions .btn-open { min-height: 38px; }
    .actions .btn-open, .actions .inactivity { width: 38px; min-height: 38px; }
  }
  @media (max-width: 920px) {
    .wrap { grid-template-columns: 1fr; grid-template-rows: auto minmax(0, 1fr); }
    .sidebar { position: relative; flex-direction: row; gap: 10px; padding: 8px 14px; align-items: center;
      border: 0; border-bottom: 1px solid var(--line); overflow: visible; }
    .brand { padding: 0; font-size: 16px; gap: 4px; }
    .side-label, #stamp, .filters svg { display: none; }
    .filters { display: flex; margin-right: auto; }
    .filters button { font-size: 13px; gap: 5px; padding-inline: 8px; min-height: 34px; }
    .connection { margin: 0; padding: 0; border: 0; }
    #settings-button { display: inline-flex; padding: 0; width: 38px; }
    #settings {
      display: none; position: absolute; right: 12px; top: calc(100% + 4px); padding: 12px;
      width: min(265px, calc(100vw - 24px)); border: 1px solid var(--line); background: var(--panel);
      z-index: 3; border-radius: 10px; box-shadow: 0 10px 28px #0002; max-height: 75dvh; overflow: auto;
    }
    #settings-button[aria-expanded=true] + #settings { display: block; }
    main { padding: 12px 14px; }
    h1 { font-size: 22px; }
    .session-head { min-height: clamp(40px, calc((100dvh - 190px) / var(--rows, 10)), 54px); }
  }
  @media (max-width: 760px) {
    .workspace:has(#inspector:not([hidden])) .board { display: none; }
    #inspector { width: 100%; }
    .brand span, .connection { display: none; }
    .sidebar { gap: 5px; padding: 8px; }
    .filters button { padding-inline: 6px; }
    .toolbar { flex-direction: column; align-items: stretch; gap: 8px; }
    .toolbar > div:first-child { display: flex; align-items: baseline; flex-wrap: wrap; gap: 2px 10px; }
    .app-picker { width: 100%; }
    #source { height: 38px; max-width: 40%; }
    .search { width: 100%; }
    .search input { font-size: 16px; height: 36px; }
    .session-head { min-height: clamp(44px, calc((100dvh - 216px) / var(--rows, 10)), 56px); }
  }
  @media (max-width: 470px) {
    .brand, kbd { display: none; }
    main { padding: 10px; }
    .filters button, .filters span { font-size: 12px; }
    .filters button { padding-inline: 4px; gap: 3px; }
    .filters { flex: 1; }
    .filters span { margin: 0; }
    #settings-button { width: 32px; }
    h1 { font-size: 19px; }
    #counts { font-size: 12px; }
  }
  .toast {
    position: fixed; bottom: 18px; right: 18px; background: var(--current); border: 1px solid var(--line);
    color: var(--ink); padding: 10px 14px; border-radius: 8px; font-size: 12px; max-width: calc(100vw - 36px);
    font-family: var(--mono); opacity: 0; pointer-events: none; transition: opacity .2s;
  }
  .toast.show { opacity: 1; }
</style>
</head>
<body>
  <div class="wrap">
    <aside class="sidebar" aria-label="Board controls">
      <div class="brand">
        <img src="/favicon.svg" alt="" width="28" height="28" />
        <span>Local agents</span>
      </div>
      <div class="filters" role="group" aria-label="Filter sessions">
        <p class="side-label">Sessions</p>
        <button id="all" aria-pressed="true">
          <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>
          All sessions <span></span>
        </button>
        <button id="recent" aria-pressed="false">
          <svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>
          Last 15 min <span></span>
        </button>
        <button id="unread" aria-pressed="false" title="Sessions with unread alerts">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 5h16v14H4zM4 13h4l2 3h4l2-3h4"/></svg>
          Alerts <span></span>
        </button>
      </div>
      <button id="settings-button" aria-label="Settings" aria-controls="settings" aria-expanded="false">
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 7h3m4 0h11M3 17h11m4 0h3"/><circle cx="8" cy="7" r="2"/><circle cx="16" cy="17" r="2"/></svg>
      </button>
      <div id="settings">
        <p class="side-label">Settings</p>
        <button id="alert-switch" class="setting" role="switch" aria-checked="false" aria-describedby="alert-info" disabled>
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M18 9a6 6 0 0 0-12 0c0 6-3 6-3 8h18c0-2-3-2-3-8M10 21a3 3 0 0 0 4 0"/></svg>
          Notifications <span aria-hidden="true"></span>
        </button>
        <p id="alert-info">Grok Build only: one sound on completion or input.</p>
        <button id="alert-test" aria-label="Send test notification">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 9h4l5-4v14l-5-4H3zM16 9q3 3 0 6M19 6q6 6 0 12"/></svg>
          Test notification
        </button>
        <p id="alert-message" role="status" hidden></p>
        <button id="theme" class="setting" role="switch" aria-checked="true">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M21 13A9 9 0 0 1 11 3a9 9 0 1 0 10 10Z"/></svg>
          Dark mode <span aria-hidden="true"></span>
        </button>
        <button id="usage-switch" class="setting" role="switch" aria-checked="false" aria-controls="usage">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M2 12h5l3-8 4 16 3-8h5"/></svg>
          RAM &amp; CPU <span aria-hidden="true"></span>
        </button>
        <div id="usage" hidden>
          <p id="usage-caption"></p>
          <div id="usage-values" hidden>
            <table aria-label="Running apps, including their helper processes">
              <thead><tr><th>App</th><th title="Summed resident memory">RAM</th><th>CPU</th></tr></thead>
              <tbody></tbody>
              <tfoot></tfoot>
            </table>
            <small>100% CPU = 1 core</small>
          </div>
        </div>
      </div>
      <div class="connection" title="Refreshes every 3 seconds">
        <div class="sync" id="sync"><span role="status" id="connection">Connecting…</span></div>
        <span id="stamp"></span>
      </div>
    </aside>
    <main>
      <div class="toolbar">
        <div>
          <h1>Agent board</h1>
          <p id="counts">Loading sessions…</p>
        </div>
        <div class="app-picker">
          <select id="source" aria-label="Filter by app">
            <option value="all">All apps</option>
            <option value="grok">Grok Build</option>
            <option value="claude">Claude Code</option>
            <option value="vscode">VS Code</option>
          </select>
          <label class="search">
            <svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="10" cy="10" r="7"/><path d="m15 15 6 6"/></svg>
            <input type="search" id="search" placeholder="Search sessions, chats and prompts" aria-label="Search local sessions, paths, chat titles and prompts" aria-keyshortcuts="/" autocomplete="off" maxlength="200">
            <kbd>/</kbd>
          </label>
        </div>
      </div>
      <div class="workspace">
        <div class="board">
          <div class="columns" aria-hidden="true">
            <span>Session</span><span>Chats</span><span>Last activity</span><span>Actions</span>
          </div>
          <div id="root"></div>
          <div class="empty" id="empty"><span role="status">Loading sessions…</span><button hidden id="reset">Clear filters</button></div>
        </div>
        <section id="inspector" aria-labelledby="detail-name" hidden>
          <div class="detail-head">
            <div><h2 id="detail-name"></h2><span class="path"></span></div>
            <button id="close-details" aria-label="Close details" title="Close details (Esc)">
              <svg viewBox="0 0 24 24" aria-hidden="true"><path d="m6 6 12 12M6 18 18 6"/></svg>
            </button>
          </div>
          <div class="tabs"></div>
        </section>
      </div>
    </main>
  </div>
  <template id="row">
    <section class="session">
      <div class="session-head">
        <h2 class="identity">
          <button type="button" class="btn-toggle" data-action="toggle" aria-controls="inspector" aria-expanded="false">
            <svg class="chevron" viewBox="0 0 24 24" aria-hidden="true"><path d="m9 6 6 6-6 6"/></svg>
            <span class="session-name">
              <span class="session-title">
                <span class="session-label"></span>
                <span class="alert-count" hidden>
                  <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M18 9a6 6 0 0 0-12 0c0 6-3 6-3 8h18c0-2-3-2-3-8M10 21a3 3 0 0 0 4 0"/></svg>
                  <span></span>
                </span>
              </span>
              <span class="session-app"></span>
              <span class="match-info" hidden></span>
            </span>
          </button>
        </h2>
        <span class="number"></span>
        <span class="activity"></span>
        <div class="actions">
          <button class="btn-open" data-action="open" title="Open in Grok Build"><span>Open in Grok Build</span>
            <svg class="external" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 18 18 6M7 6h11v11"/></svg>
            <svg class="copy" viewBox="0 0 24 24" aria-hidden="true"><rect x="8" y="8" width="12" height="13" rx="2"/><path d="M15 5V3H3v12h2"/></svg>
          </button>
          <button type="button" class="inactivity" data-action="info" disabled>
            <svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 11v5m0-9v.5"/></svg>
          </button>
        </div>
      </div>
    </section>
  </template>
  <div class="toast" id="toast" role="status"></div>
<script>
const $ = selector => document.querySelector(selector);
const themeButton = $("#theme");
function updateThemeButton() {
  themeButton.setAttribute("aria-checked", document.documentElement.dataset.theme !== "light");
}
updateThemeButton();
themeButton.onclick = () => {
  const page = document.documentElement;
  page.dataset.theme = page.dataset.theme === "light" ? "dark" : "light";
  updateThemeButton();
  try { localStorage.setItem(themeKey, page.dataset.theme); } catch { /* Keep the in-page choice. */ }
};
const root = $("#root");
const search = $("#search");
const source = $("#source");
const inspector = $("#inspector"), panel = $(".tabs");
const rows = new Map();
const showHistory = new URLSearchParams(location.search).get("all") === "1";
let sessions = [];
let filter = "all";
let selected = null;
let detailRequest = 0;
let loaded = false;
let query = "";
let timer, requestId = 0;

function ago(ts) {
  if (!ts) return "—";
  const s = Math.max(0, Math.floor(Date.now()/1000 - ts));
  if (s < 60) return "Just now";
  if (s < 3600) return Math.floor(s/60) + "m ago";
  if (s < 86400) return Math.floor(s/3600) + "h ago";
  return Math.floor(s/86400) + "d ago";
}
function esc(s) {
  return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.remove("show"), 2200);
}

const settingsButton = $("#settings-button"), toggleAlerts = $("#alert-switch");
let alertRevision = 0;
settingsButton.onclick = () => {
  settingsButton.setAttribute("aria-expanded", settingsButton.getAttribute("aria-expanded") !== "true");
};
document.addEventListener("click", e => {
  if (!e.target.closest("#settings, #settings-button")) settingsButton.setAttribute("aria-expanded", false);
});
document.addEventListener("keydown", e => {
  if (e.key !== "Escape") return;
  if (settingsButton.getAttribute("aria-expanded") === "true") {
    settingsButton.setAttribute("aria-expanded", false);
    settingsButton.focus();
  } else if (selected && e.target !== search) {
    closeDetails();
  }
});
function alertMessage(value, error=false) {
  const message = $("#alert-message");
  message.hidden = !value;
  message.classList.toggle("error", error);
  text(message, value);
}
function renderAlerts(enabled) {
  toggleAlerts.setAttribute("aria-checked", enabled);
  toggleAlerts.disabled = false;
}
async function postNotification(payload) {
  const response = await fetch("/api/notifications", {
    method: "POST", headers: {"Content-Type": "application/json", "X-Board-Request": "1"},
    body: JSON.stringify(payload), signal: AbortSignal.timeout(8000)
  });
  if (!response.ok) throw new Error();
  return response.json();
}
async function setAlerts(action) {
  const test = $("#alert-test");
  ++alertRevision;
  toggleAlerts.disabled = test.disabled = true;
  alertMessage("");
  try {
    renderAlerts((await postNotification({action})).notifications);
    if (action === "test") alertMessage("No sound? Allow notifications and sounds for Script Editor in macOS System Settings.");
  } catch {
    alertMessage(action === "test" ? "Could not send a test notification." : "Could not save the setting. Try again.", true);
  } finally {
    ++alertRevision;
    toggleAlerts.disabled = test.disabled = false;
  }
}
toggleAlerts.onclick = () => setAlerts(toggleAlerts.getAttribute("aria-checked") === "true" ? "off" : "on");
$("#alert-test").onclick = () => setAlerts("test");

function highlight(value) {
  if (!query) return esc(value);
  // Map a separator-insensitive match back to the original, escaped text.
  const compact = s => s.toLowerCase().replace(/[\s_-]/g, "");
  const key = compact(query);
  if (!key) return esc(value);
  const start = compact(value).indexOf(key);
  if (start < 0) return esc(value);
  const positions = [...value.matchAll(/[^\s_-]/g)];
  const from = positions[start]?.index, to = positions[start + key.length - 1]?.index;
  if (to === undefined) return esc(value);
  return esc(value.slice(0, from)) + "<mark>" + esc(value.slice(from, to + 1)) + "</mark>" + esc(value.slice(to + 1));
}

function prompts(agent) {
  const [latest, ...older] = agent.matches || [];
  const preview = `<p class="prompt">${highlight(latest || agent.prompt)}</p>`;
  if (!older.length) return preview;
  return preview + `<details><summary>${older.length} earlier matching prompt${older.length === 1 ? "" : "s"}</summary>
    ${older.map(p => `<p class="prompt">${highlight(p)}</p>`).join("")}</details>`;
}

function alertTag(agent) {
  const alert = agent.alert;
  if (!alert) return "";
  const reason = alert.kind === "input" ? "Input requested" : "Finished";
  const time = new Date(alert.at * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
  return `<span class="alert-tag ${esc(alert.kind)}" title="${esc(timestamp(alert.at))}">
    ${reason} · ${esc(time)}
    <button data-action="dismiss" data-alert="${esc(alert.id)}" title="Mark as read"
      aria-label="Mark notification for ${esc(agent.name)} as read">
      <svg viewBox="0 0 24 24" aria-hidden="true"><path d="m6 6 12 12M6 18 18 6"/></svg>
    </button>
  </span>`;
}
function renderAgents(agents) {
  if (!agents || !agents.length) return '<div class="empty">No agent tabs in this session.</div>';
  return agents.map(a => `
    <article data-chat="${esc(a.id)}" class="tab${a.focused?' focused':''}${a.alert?' notified '+esc(a.alert.kind):''}">
      <div class="status${a.live?' live':''}" title="${a.live?'active recently':'idle'}"></div>
      <div>
        <div class="tab-heading">
          <h3 class="tab-title">${highlight(a.name)}<span class="mode">${esc(a.mode)}${a.focused?' · focused':''}</span></h3>
          <span class="when" title="${esc(timestamp(a.updated_at))}">${ago(a.updated_at)}</span>
          ${alertTag(a)}
        </div>
        ${prompts(a)}
      </div>
    </article>`).join("");
}

function timestamp(seconds) {
  return seconds ? new Date(seconds * 1000).toLocaleString() : "No activity recorded";
}
function text(node, value) {
  if (node.textContent !== String(value)) node.textContent = value;
}
function filterRows() {
  for (const button of document.querySelectorAll(".filters button")) {
    button.setAttribute("aria-pressed", button.id === filter);
  }
  if (!loaded) return;
  let shown = 0, tabs = 0, matches = 0;
  for (const s of sessions) {
    const row = rows.get(s.workspace_id);
    const hidden = (filter === "recent" && !s.live_count) || (filter === "unread" && !s.alert_count);
    row.hidden = hidden;
    if (hidden) continue;
    shown++;
    tabs += s.agent_count;
    matches += s.match_count || 0;
  }
  if (selected && (!selected.isConnected || selected.hidden)) closeDetails(false);
  root.style.setProperty("--rows", Math.max(shown, 1));
  const total = filter !== "all" ? `${shown} of ${sessions.length}` : shown;
  const countLabel = `${total} session${sessions.length === 1 ? "" : "s"} · ${tabs} chat${tabs === 1 ? "" : "s"}`;
  text($("#counts"), query ? `${countLabel} · ${matches} matching prompt${matches === 1 ? "" : "s"}` : countLabel);
  $("#empty").hidden = shown !== 0;
  $("#reset").hidden = !query && filter === "all" && source.value === "all";
  if (!shown) text($("#empty span"), filter === "unread" ? "No unread alerts in this view." :
    sessions.length ? "No sessions updated in the last 15 minutes." :
    query ? "No matching sessions, chat titles or prompts." : "No local chats found for this view.");
}

function renderIndex(data) {
  sessions = data.sessions;
  loaded = true;
  root.hidden = false;
  root.classList.toggle("searching", !!query);
  const ids = new Set(sessions.map(s => s.workspace_id));
  for (const [id, row] of rows) {
    if (!ids.has(id)) {
      row.remove();
      rows.delete(id);
    }
  }
  // Keep controls and expanded panels mounted across polls so keyboard focus survives.
  sessions.forEach((s, index) => {
    const id = s.workspace_id;
    let row = rows.get(id);
    if (!row) {
      row = $("#row").content.firstElementChild.cloneNode(true);
      row.dataset.id = id;
      row.dataset.source = id.startsWith("claude:") ? "claude" : id.startsWith("vscode:") ? "vscode" : "grok";
      text(row.querySelector(".session-app"), s.label || s.app);
      rows.set(id, row);
    }
    // Copilot can assign a title after the first prompt has already appeared.
    row.dataset.path = s.path;
    text(row.querySelector(".session-label"), s.session);
    row.querySelector(".btn-toggle").title = s.path || s.session;
    const open = row.querySelector(".btn-open");
    const action = s.resume ? "Copy resume" : s.path ? `Open in ${s.app}` : "Show VS Code";
    text(open.querySelector("span"), action);
    open.title = s.resume ? "Copy Claude Code resume command" : action;
    open.setAttribute("aria-label", `${open.title}: ${s.session}`);
    open.hidden = row.dataset.source === "claude" && !s.resume;
    if (row === selected) {
      text($("#detail-name"), s.session);
      text($("#inspector .path"), s.path || "VS Code · Copilot Chat");
    }
    if (root.children[index] !== row) root.insertBefore(row, root.children[index] || null);
    row.classList.toggle("current", s.current);
    row.classList.toggle("saved", !!s.saved);
    const inactivity = row.querySelector(".inactivity");
    inactivity.disabled = !(s.updated_at > 0 && data.generated_at - s.updated_at >= 7 * 86400);
    if (!inactivity.disabled) {
      inactivity.title = `No activity in the last 7 days. Last active: ${timestamp(s.updated_at)}`;
      inactivity.setAttribute("aria-label", `${s.session}: ${inactivity.title}`);
    }
    const badge = row.querySelector(".alert-count");
    badge.hidden = !s.alert_count;
    if (s.alert_count) {
      text(badge.querySelector("span"), `${s.alert_count} alert${s.alert_count === 1 ? "" : "s"}`);
      badge.title = `Latest notification: ${timestamp(s.last_alert)} · Select the session to review`;
    }
    const info = row.querySelector(".match-info");
    info.hidden = !query;
    if (query) text(info, s.match_count
      ? `${s.match_count} matching prompt${s.match_count === 1 ? "" : "s"}`
      : "Session, path or chat title match");
    const number = row.querySelector(".number");
    text(number, s.agent_count);
    number.classList.toggle("single", s.agent_count === 1);
    number.title = `${s.live_count} of ${s.agent_count} chats updated in the last 15 minutes`;
    const activity = row.querySelector(".activity");
    text(activity, ago(s.updated_at));
    activity.title = timestamp(s.updated_at);
    activity.classList.toggle("recent", s.live_count > 0);
  });
  text($("#all span"), sessions.length);
  text($("#recent span"), sessions.filter(s => s.live_count).length);
  text($("#unread span"), sessions.filter(s => s.alert_count).length);
  filterRows();
  refreshDetail();
}

async function getJSON(url, timeout=8000) {
  const response = await fetch(url, {cache: "no-store", headers: {"X-Board-Request": "1"},
                                     signal: AbortSignal.timeout(timeout)});
  if (!response.ok) throw new Error("Request failed");
  return response.json();
}

function clearDetail() {
  detailRequest++;
  panel.removeAttribute("aria-busy");
  panel.replaceChildren();
  panel.lastHTML = null;
  inspector.scrollTop = 0;
}
function closeDetails(restoreFocus=true) {
  if (!selected) return;
  const button = selected.querySelector(".btn-toggle");
  selected.classList.remove("expanded");
  button.setAttribute("aria-expanded", false);
  selected = null;
  inspector.hidden = true;
  clearDetail();
  if (restoreFocus) button.focus({preventScroll: true});
}
$("#close-details").onclick = () => closeDetails();

async function refreshDetail() {
  if (!selected || !loaded || panel.hasAttribute("aria-busy")) return;
  const id = ++detailRequest;
  panel.setAttribute("aria-busy", "true");
  if (!panel.childElementCount) panel.innerHTML = '<div class="loading">Loading agent tabs…</div>';
  try {
    const data = await getJSON("/api/session?" + new URLSearchParams({
      id: selected.dataset.id, q: query, all: showHistory || source.value !== "all" ? "1" : "0"
    }));
    if (id !== detailRequest) return;
    const html = renderAgents(data.agents);
    if (html !== panel.lastHTML) {
      const open = new Set([...panel.querySelectorAll("details[open]")].map(d => d.closest("article").dataset.chat));
      panel.innerHTML = html;
      for (const d of panel.querySelectorAll("details")) d.open = open.has(d.closest("article").dataset.chat);
      panel.lastHTML = html;
    }
  } catch {
    if (id === detailRequest) {
      panel.lastHTML = null;
      panel.innerHTML = '<div class="empty error">Could not refresh agent tabs. Retrying…</div>';
    }
  } finally {
    if (id === detailRequest) panel.removeAttribute("aria-busy");
  }
}

panel.addEventListener("click", async event => {
  const button = event.target.closest('[data-action="dismiss"]');
  if (!button) return;
  button.disabled = true;
  try {
    await postNotification({action: "dismiss", id: button.dataset.alert});
    clearTimeout(timer);
    tick();
  } catch {
    button.disabled = false;
    toast("Could not mark the notification as read. Try again.");
  }
});
root.addEventListener("click", async event => {
  const button = event.target.closest("button");
  if (!button) return;
  const row = button.closest(".session");
  if (button.dataset.action === "info") {
    toast(button.title);
    return;
  }
  if (button.dataset.action === "toggle") {
    if (row === selected) return closeDetails();
    closeDetails(false);
    selected = row;
    row.classList.add("expanded");
    button.setAttribute("aria-expanded", true);
    text($("#detail-name"), row.querySelector(".session-label").textContent);
    text($("#inspector .path"), row.dataset.path || "VS Code · Copilot Chat");
    inspector.hidden = false;
    if (matchMedia("(max-width: 760px)").matches) $("#close-details").focus();
    refreshDetail();
    return;
  }
  if (button.dataset.action !== "open") return;
  button.disabled = true;
  try {
    if (row.dataset.source === "claude") {
      const session = sessions.find(s => s.workspace_id === row.dataset.id);
      await navigator.clipboard.writeText(session.resume);
      toast("Resume command copied. Paste it in your terminal.");
      return;
    }
    const result = await getJSON("/api/open?" + new URLSearchParams({path: row.dataset.path, source: row.dataset.source}));
    toast(result.ok ? `Opening ${row.dataset.path ? row.querySelector(".session-label").textContent : "VS Code"}…` : result.error);
  } catch {
    toast(row.dataset.source === "claude" ? "Could not copy the resume command." : "Could not open the workspace.");
  } finally {
    button.disabled = false;
  }
});
function changeQuery(force=false) {
  const next = search.value.trim();
  if (!force && next === query) return;
  query = next;
  requestId++;
  clearTimeout(timer);
  // Never show stale prompts under a new search.
  loaded = false;
  root.hidden = true;
  if (matchMedia("(max-width: 760px)").matches) closeDetails(false);
  else clearDetail();
  text($("#counts"), query ? "Searching all local sessions…" : "Loading sessions…");
  $("#empty").hidden = true;
  timer = setTimeout(tick, query ? 250 : 0);
}
search.addEventListener("input", () => changeQuery());
source.onchange = () => {
  closeDetails(false);
  filter = "all";
  changeQuery(true);
};
for (const button of document.querySelectorAll(".filters button")) {
  button.onclick = () => {
    filter = button.id;
    if (matchMedia("(max-width: 760px)").matches) closeDetails(false);
    filterRows();
    $(".board").scrollTop = 0;
  };
}
$("#reset").onclick = () => {
  search.value = "";
  filter = "all";
  source.value = "all";
  changeQuery(true);
  filterRows();
  search.focus();
};
document.addEventListener("keydown", event => {
  if (event.key === "/" && event.target !== search && !event.metaKey && !event.ctrlKey && !event.altKey) {
    event.preventDefault();
    search.select();
  }
});

const usageKey = "grok-board-resource-usage";
const usageSwitch = $("#usage-switch"), usagePanel = $("#usage");
let usageTimer, usageRevision = 0;

function usageRow(name, stats) {
  const gb = stats.ram_bytes / 1e9;
  const memory = gb >= 1 ? `${gb.toFixed(2)} GB` : `${Math.round(gb * 1000)} MB`;
  return `<tr><th scope="row">${esc(name)}</th><td>${memory}</td><td>${stats.cpu_percent.toFixed(1)}%</td></tr>`;
}
async function refreshUsage(revision) {
  try {
    const data = await getJSON("/api/usage", 4000);
    if (revision !== usageRevision) return;
    const running = Object.entries(data.apps).filter(([, stats]) => stats.process_count);
    $("#usage tbody").innerHTML = running.map(([name, stats]) => usageRow(name, stats)).join("");
    $("#usage tfoot").innerHTML = running.length > 1 ? usageRow("Total", data) : "";
    $("#usage-caption").hidden = !!data.process_count;
    text($("#usage-caption"), "No supported apps running");
    $("#usage-values").hidden = !data.process_count;
  } catch {
    if (revision !== usageRevision) return;
    $("#usage-values").hidden = true;
    $("#usage-caption").hidden = false;
    text($("#usage-caption"), "Usage unavailable · Retrying…");
  } finally {
    if (revision === usageRevision) usageTimer = setTimeout(() => refreshUsage(revision), 3000);
  }
}
function setUsage(enabled) {
  clearTimeout(usageTimer);
  ++usageRevision;
  usageSwitch.setAttribute("aria-checked", enabled);
  usagePanel.hidden = !enabled;
  if (!enabled || document.hidden) return;
  $("#usage-values").hidden = true;
  $("#usage-caption").hidden = false;
  text($("#usage-caption"), "Reading usage…");
  refreshUsage(usageRevision);
}
usageSwitch.onclick = () => {
  setUsage(usagePanel.hidden);
  try { localStorage.setItem(usageKey, usagePanel.hidden ? "off" : "on"); } catch { /* In-page only. */ }
};
window.addEventListener("storage", event => {
  if (event.key === usageKey) setUsage(event.newValue === "on");
});
document.addEventListener("visibilitychange", () => setUsage(!usagePanel.hidden));
try { setUsage(localStorage.getItem(usageKey) === "on"); } catch { /* Off by default. */ }

async function tick() {
  const id = ++requestId;
  const revision = alertRevision;
  try {
    const params = new URLSearchParams({all: showHistory ? "1" : "0", q: query, source: source.value});
    const data = await getJSON("/api/sessions?" + params, query ? 30000 : 8000);
    if (id !== requestId) return;
    renderIndex(data);
    if (revision === alertRevision && !$("#alert-test").disabled) {
      renderAlerts(data.notifications);
      if (data.notification_error) alertMessage("Could not check or deliver alerts. Try a test notification.", true);
    }
    $("#sync").className = "sync ok";
    text($("#connection"), "Live");
    text($("#stamp"), "Updated " + new Date(data.generated_at * 1000).toLocaleTimeString());
  } catch {
    if (id !== requestId) return;
    $("#sync").className = "sync error";
    text($("#connection"), "Disconnected · Retrying…");
    if (!loaded) {
      $("#empty").hidden = false;
      $("#reset").hidden = !query;
      text($("#counts"), "Waiting for the local server");
      text($("#empty span"), "Run gw-board in Terminal to start the board.");
    }
  } finally {
    if (id === requestId) timer = setTimeout(tick, 3000);
  }
}
tick();
</script>
</body>
</html>
"""


# Only these hosts may serve the board. Anything else could expose private chat history.
LOCAL_HOSTS = ("127.0.0.1", "localhost")
# Static headers for every response: no framing (clickjacking), no MIME sniffing, no referrers.
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
}


class Handler(BaseHTTPRequestHandler):
    def end_headers(self) -> None:
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        super().end_headers()

    def _host_allowed(self) -> bool:
        # DNS rebinding: a hostile page can point its own hostname at 127.0.0.1 and then
        # read the board as "same origin". The browser still sends that hostname in Host.
        port = self.server.server_port
        return self.headers.get("Host") in {f"{h}:{port}" for h in LOCAL_HOSTS}

    def _api_request_allowed(self) -> bool:
        # Cross-site pages can't add a custom header without a CORS preflight, which this
        # server never approves. That blocks <img src="/api/open?...">-style requests.
        return self.headers.get("X-Board-Request") == "1"

    def log_message(self, fmt: str, *args) -> None:
        msg = args[0] if args else ""
        if isinstance(msg, str) and "/api/" in msg:
            return
        super().log_message(fmt, *args)

    def _json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        if self.path != "/api/notifications":
            self.send_error(404)
            return
        host = self.headers.get("Host")
        if (not self._host_allowed() or not self._api_request_allowed() or
                self.headers.get("Origin") != f"http://{host}" or
                self.headers.get_content_type() != "application/json"):
            self.send_error(403)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 128:
                raise ValueError
            payload = json.loads(self.rfile.read(length))
            action = payload.get("action")
            if action == "dismiss" and isinstance(payload.get("id"), str):
                alerts.dismiss(payload["id"])
            elif action == "test":
                if not notify("Grok Build", "Agent notifications are working."):
                    self.send_error(503)
                    return
            elif action in ("on", "off"):
                alerts.configure(action == "on")
            else:
                raise ValueError
        except (ValueError, AttributeError):
            self.send_error(400)
            return
        except OSError:
            self.send_error(500)
            return
        self._json(200, {"notifications": alerts.enabled})

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if not self._host_allowed():
            self.send_error(403, "Open the board at http://127.0.0.1 or http://localhost")
            return
        if path.startswith("/api/") and not self._api_request_allowed():
            self.send_error(403)
            return

        if path in ("/", "/index.html"):
            body = HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return

        if path in ("/favicon.svg", "/favicon.ico"):
            body = FAVICON_SVG.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/usage":
            try:
                usage = resource_usage()
            except (OSError, ValueError, subprocess.SubprocessError):
                self._json(503, {"error": "Resource usage unavailable"})
                return
            self._json(200, usage)
            return

        if path == "/api/sessions":
            include_all = (qs.get("all") or [""])[0] == "1"
            self._json(200, session_index(include_all=include_all, query=qs.get("q", [""])[0].strip(),
                                          source=qs.get("source", ["all"])[0]))
            return

        if path == "/api/session":
            wid = (qs.get("id") or [""])[0]
            if not wid:
                self._json(400, {"error": "id required"})
                return
            detail = session_detail(wid, query=qs.get("q", [""])[0].strip(), history=qs.get("all") == ["1"])
            if not detail:
                self._json(404, {"error": "session not found"})
                return
            self._json(200, detail)
            return

        if path == "/api/open":
            folder = (qs.get("path") or [""])[0]
            vscode = qs.get("source") == ["vscode"]
            if not folder and not vscode:
                self._json(400, {"error": "path required"})
                return
            p = Path(folder).expanduser().resolve() if folder else None
            if p is not None and not p.is_relative_to(HOME.resolve()):
                self._json(403, {"error": "path outside home"})
                return
            if vscode:
                if p is not None and not p.is_dir():
                    self._json(404, {"error": "Folder not found"})
                    return
                command = ["/usr/bin/open", "-a", "Visual Studio Code"]
                if p is not None:
                    command.append(str(p))
                try:
                    subprocess.run(command, timeout=5, check=True, stderr=subprocess.DEVNULL)
                    self._json(200, {"ok": True})
                except (OSError, subprocess.SubprocessError):
                    self._json(503, {"error": "Could not open VS Code"})
                return
            self._json(200, open_in_grok_build(str(p)))
            return

        self.send_error(404)


def main() -> None:
    global CURRENT_PATH
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument(
        "--current",
        default=str(Path.cwd()),
        help="Path marked as the current Grok Build session (default: cwd)",
    )
    args = ap.parse_args()
    if args.host not in LOCAL_HOSTS:
        ap.error("the board serves private chat history; --host must be 127.0.0.1 or localhost")
    CURRENT_PATH = Path(args.current).expanduser().resolve() if args.current else None
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    threading.Thread(target=alerts.run, daemon=True, name="agent-alerts").start()
    print(f"Local agent board → http://{args.host}:{args.port}")
    print(f"Current session path → {CURRENT_PATH}")
    print("Select a session to view its chats.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
