#!/usr/bin/env python3
"""Live Grok Build board: sessions → (on click) agent tabs + open in Grok Build.

  python3 server.py                 # http://127.0.0.1:8787

- Lists open Grok Build sessions (workspaces with agent tabs).
- Details (down arrow): expands agent-tab prompts only.
- Open in Grok Build: jumps to that folder in the Agent Window.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

HOME = Path.home()
CURSOR_USER = HOME / "Library/Application Support/Cursor/User"
WS_ROOT = CURSOR_USER / "workspaceStorage"
GLOBAL_DB = CURSOR_USER / "globalStorage" / "state.vscdb"
PROJECTS = HOME / ".cursor" / "projects"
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
            if header.get("hasBlockingPendingActions") or header.get("hasPendingPlan"):
                state = "waiting"
            elif header.get("unfinishedRunAt"):
                state = "running"
            else:
                state = "idle"
            states[cid] = (state, wid, header.get("name") or cid[:8])
    except sqlite3.Error:
        return None  # A busy db is not a batch of completed runs.
    finally:
        con.close()
    return states


def agent_events(previous, current):
    for cid, (state, wid, name) in current.items():
        before = previous.get(cid, (None,))[0]
        if state == "waiting" and before != "waiting":
            yield "Needs your input", wid, name
        elif state == "idle" and before == "running":
            yield "Agent finished", wid, name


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
        for reason, wid, name in agent_events(previous, current):
            if self.previous is not current:
                break  # Switched off while delivering a batch.
            try:
                meta = json.loads((WS_ROOT / (wid or "") / "workspace.json").read_text())
                session = session_name_from_uri(unquote(meta.get("folder") or ""))
            except (OSError, ValueError, AttributeError):
                session = "Grok Build"
            if not notify(f"{reason} · {session}", word_clip(name)):
                self.error = True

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
    """Include workspaces without selected tabs only for global searches."""
    out: list[dict] = []
    if not WS_ROOT.is_dir():
        return out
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
        selected = cdata.get("selectedComposerIds") or []
        if selected or history:
            out.append({
                "workspace_id": d.name,
                "path": fs,
                "session": session_name_from_uri(fs),
                "selected": selected,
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
        agent = {"live": age < 15 * 60, "updated_at": updated_s, "match_count": len(matches)}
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
        agents.sort(key=lambda a: (not a["match_count"], not a["focused"], -a["updated_at"], a["id"]))
    return agents


def session_index(include_all: bool = False, query: str = "") -> dict:
    """List sessions without agent bodies (except counts / live hint)."""
    raw = iter_open_workspaces(history=bool(query))
    gcon = open_ro(GLOBAL_DB)
    open_paths = open_window_paths()
    sessions = []
    try:
        for ws in raw:
            is_open = ws["path"].rstrip("/") in open_paths or ws["current"]
            if not query and not include_all and open_paths and not is_open:
                continue
            if query:
                agents = build_agents(ws, gcon, query, summary=True)
                if agents:
                    sessions.append({
                        "workspace_id": ws["workspace_id"], "session": ws["session"],
                        "path": ws["path"], "current": ws["current"], "saved": not is_open,
                        "agent_count": len(agents),
                        "match_count": sum(a["match_count"] for a in agents),
                        "live_count": sum(a["live"] for a in agents),
                        "updated_at": max(a["updated_at"] for a in agents),
                    })
                continue
            # Normal polling only reads timestamps, never historical prompt bodies.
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
            sessions.append(
                {
                    "workspace_id": ws["workspace_id"],
                    "session": ws["session"],
                    "path": ws["path"],
                    "current": ws["current"],
                    "agent_count": len(ws["selected"]),
                    "live_count": live_n,
                    "updated_at": newest,
                    "open_url": f"/api/open?path={ws['path']}",
                    "detail_url": f"/api/session?id={ws['workspace_id']}",
                }
            )
    finally:
        if gcon:
            gcon.close()

    sessions.sort(
        key=lambda s: (not s["current"], -(s["updated_at"] or 0), s["session"])
    )
    return {
        "product": "Grok Build",
        "notifications": alerts.enabled,
        "notification_error": alerts.error,
        "generated_at": time.time(),
        "generated_at_iso": time.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "session_count": len(sessions),
        "sessions": sessions,
        "filtered_to_open_windows": not (include_all or query),
    }


def session_detail(workspace_id: str, query: str = "") -> dict | None:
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
<title>Grok Build — Agent board v2</title>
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
  .wrap { max-width: 1120px; margin: auto; padding: 0 28px 48px; }
  header, .toolbar, .brand, .sync, .actions, .identity, .filters, .search, .activity {
    display: flex; align-items: center; gap: 8px;
  }
  header, .toolbar { justify-content: space-between; }
  header { min-height: 64px; border-bottom: 1px solid var(--line); }
  .brand { font-weight: 600; letter-spacing: -.02em; }
  .brand img { width: 32px; height: 32px; margin-left: -5px; }
  .sync, #counts, .path, .activity, footer, .empty, .loading { color: var(--muted); }
  .sync, footer { font-size: 13px; }
  .sync { font-variant-numeric: tabular-nums; margin-left: auto; }
  #theme { background: var(--panel); min-width: 118px; }
  #theme svg, #bell.active { color: var(--accent); }
  .alerts { position: relative; margin-left: 8px; }
  #bell { background: var(--panel); }
  #bell.active { background: var(--selected); border-color: var(--accent-line); }
  #bell:hover { background: var(--hover); }
  #alert-panel {
    position: absolute; right: 0; top: calc(100% + 8px); z-index: 2;
    width: min(326px, calc(100vw - 86px)); padding: 16px; background: var(--panel);
    border: 1px solid var(--strong-line); border-radius: 12px; box-shadow: 0 10px 30px #0002;
  }
  #alert-panel p { font-size: 14px; line-height: 1.45; margin: 8px 0 12px; color: var(--muted); }
  #alert-panel .error { color: var(--error); }
  #alert-switch { width: 100%; padding: 0; border: none; justify-content: space-between; font-size: 15px; }
  #alert-switch:hover { background: transparent; color: var(--accent); }
  #alert-switch span { background: var(--stale); width: 38px; height: 22px; padding: 3px; border-radius: 12px; flex-shrink: 0; }
  #alert-switch span::after { content: ""; display: block; background: white; width: 16px; height: 16px; border-radius: 50%; }
  #alert-switch[aria-checked=true] span { background: var(--accent); }
  #alert-switch[aria-checked=true] span::after { background: var(--panel); transform: translateX(16px); }
  :root[data-theme="light"] .sun, :root:not([data-theme="light"]) .moon { display: none; }
  .sync::before, .activity::before, .status {
    content: ""; width: 7px; height: 7px; border-radius: 50%; background: var(--stale);
  }
  .sync.ok::before, .recent::before, .status.live { background: var(--live); }
  .sync.error, .error { color: var(--error); }
  .sync.error::before { background: currentColor; }
  h1 { font-size: 30px; letter-spacing: -.035em; margin: 26px 0 5px; font-weight: 600; }
  #counts { font-size: 14px; margin: 0; }
  .toolbar { margin: 22px 0 14px; gap: 14px; }
  svg { width: 17px; height: 17px; fill: none; stroke: currentColor; stroke-width: 1.7;
    stroke-linecap: round; stroke-linejoin: round; flex-shrink: 0; }
  .search, .filters, button { border: 1px solid var(--line); border-radius: 8px; }
  .search { width: min(400px, 52%); padding: 0 12px; color: var(--muted); background: var(--panel); }
  .search input { width: 100%; min-width: 0; height: 40px; font: inherit; font-size: 14px;
    background: none; border: 0; outline: none; color: var(--ink); }
  .search input::placeholder { color: var(--muted); }
  kbd { font: 12px var(--mono); padding: 2px 5px; border: 1px solid var(--strong-line); border-radius: 4px; }
  .search:focus-within kbd, input:not(:placeholder-shown) + kbd { display: none; }
  button { min-height: 36px; padding: 0 12px; display: inline-flex; gap: 6px; align-items: center;
    justify-content: center; font: 500 13px var(--sans); white-space: nowrap; cursor: pointer;
    color: var(--control); background: transparent; }
  button:hover:not(:disabled), #theme:hover { background: var(--hover); border-color: var(--strong-line); }
  button:disabled { opacity: .6; cursor: wait; }
  button:focus-visible, .search:focus-within { outline: 2px solid var(--accent); outline-offset: 2px; }
  .filters { padding: 3px; gap: 2px; background: var(--panel); }
  .filters button { color: var(--muted); border: 0; border-radius: 5px; min-height: 34px; }
  .filters [aria-pressed=true] { background: var(--selected); color: var(--accent); }
  .filters span { font-variant-numeric: tabular-nums; font-size: 12px; }
  .board { border: 1px solid var(--line); background: var(--panel); border-radius: 12px; overflow: hidden; }
  .columns, .session-head {
    display: grid; grid-template-columns: minmax(0, 1fr) 48px 104px 260px;
    gap: 18px; align-items: center; padding: 14px 18px;
  }
  .columns { background: var(--columns); color: var(--muted); font-size: 12px; font-weight: 500; padding-block: 11px; }
  .columns span:last-child { text-align: right; }
  .session { border-top: 1px solid var(--line); }
  .session.current { box-shadow: inset 3px 0 var(--accent); background: var(--current); }
  .identity { gap: 12px; min-width: 0; }
  .folder { width: 21px; height: 21px; color: var(--muted); }
  .current .folder, .expanded .folder { color: var(--accent); }
  .session-name { min-width: 0; }
  h2 { font-size: 16px; font-weight: 550; margin: 0; letter-spacing: -.015em; overflow-wrap: anywhere; }
  .current h2::after { content: "Current"; font: 500 12px var(--sans); color: var(--accent); margin-left: 10px; }
  .path { margin-top: 4px; display: block; font: 12px/1.4 var(--mono);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .expanded .path { white-space: normal; overflow-wrap: anywhere; }
  .number, .activity { font-size: 14px; font-variant-numeric: tabular-nums; }
  .number, .columns span:nth-child(2) { text-align: center; }
  .recent { color: var(--live); }
  .actions { justify-content: end; }
  .btn-open { color: var(--accent); border-color: var(--accent-line); }
  .btn-toggle { min-width: 90px; }
  .btn-toggle[aria-expanded=true] { color: var(--ink); background: var(--selected); }
  .btn-toggle[aria-expanded=true] svg { transform: rotate(180deg); }
  .tabs { border-top: 1px solid var(--line); background: var(--details); padding-inline: 50px 18px; }
  .tab {
    display: grid; grid-template-columns: 8px minmax(0,1fr) auto; gap: 12px;
    padding: 15px 0; border-top: 1px solid var(--line); overflow-wrap: anywhere;
  }
  .tab:first-child { border-top: none; }
  .status { margin-top: 7px; }
  .tab-title { font-size: 15px; font-weight: 550; margin: 0 0 4px; }
  .mode, .when { font-size: 12px; font-weight: 400; color: var(--muted); }
  .mode { text-transform: capitalize; padding-left: 8px; }
  .focused .mode { color: var(--accent); }
  .prompt { margin: 0; font-size: 14px; line-height: 1.55; color: var(--prompt); }
  .match-info { font-size: 12px; color: var(--accent); margin-top: 5px; }
  .saved h2::after { content: "Saved"; margin-left: 10px; font: 500 12px var(--sans); color: var(--muted); }
  .tab summary { cursor: pointer; font-size: 13px; color: var(--accent); padding: 8px 0; }
  .tab details .prompt { border-left: 2px solid var(--accent-line); margin: 6px 0 12px; padding-left: 12px; }
  mark { background: var(--selected); color: var(--accent); font-weight: 600; border-radius: 3px; }
  .when { white-space: nowrap; margin-top: 2px; }
  .empty, .loading { padding: 22px 0; font-size: 14px; }
  #empty { text-align: center; padding: 36px 12px; }
  #reset { margin-left: 10px; }
  footer { margin-top: 18px; line-height: 1.5; }
  @media (max-width: 820px) {
    .wrap { padding-inline: 16px; }
    #theme, #bell { min-width: 42px; min-height: 42px; padding: 0; }
    #theme span, #bell span { display: none; }
    .alerts { margin-left: 0; }
    .columns { display: none; }
    .session:first-child { border-top: 0; }
    .session-head { grid-template-columns: auto 1fr auto; gap: 12px; padding: 16px; }
    .identity { grid-column: 1 / -1; }
    .number::after { content: " tabs"; }
    .number.single::after { content: " tab"; }
    .searching .number::after { content: " chats"; }
    .searching .number.single::after { content: " chat"; }
    .tabs { padding-inline: 16px; }
  }
  @media (max-width: 560px) {
    .wrap { padding-inline: 12px; }
    .toolbar { flex-direction: column; gap: 10px; margin-top: 16px; }
    .search, .filters { width: 100%; }
    .filters button, .actions button { flex: 1; }
    .search input { font-size: 16px; }
    kbd, .folder, #stamp { display: none; }
    h1 { font-size: 26px; margin-top: 18px; }
    .session-head { padding: 14px; grid-template-columns: auto 1fr; }
    .actions { grid-column: 1 / -1; }
    .actions button { min-height: 42px; padding-inline: 6px; }
    .btn-open { flex-grow: 2 !important; }
    .number, .activity { font-size: 13px; }
    .tab { grid-template-columns: 7px minmax(0,1fr); gap: 6px 10px; }
    .when { grid-column: 2; }
  }
  .toast {
    position: fixed; bottom: 18px; right: 18px; background: var(--current); border: 1px solid var(--line);
    color: var(--ink); padding: 10px 14px; border-radius: 8px; font-size: 12px;
    font-family: var(--mono); opacity: 0; pointer-events: none; transition: opacity .2s;
  }
  .toast.show { opacity: 1; }
</style>
</head>
<body>
  <div class="wrap">
    <header>
      <div class="brand">
        <img src="/favicon.svg" alt="" width="28" height="28" />
        Grok Build
      </div>
      <div class="sync" id="sync">
        <span role="status" id="connection">Connecting…</span>
        <span id="stamp"></span>
      </div>
      <div class="alerts">
        <button id="bell" type="button" aria-controls="alert-panel" aria-expanded="false" aria-label="Notifications">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M18 9a6 6 0 0 0-12 0c0 6-3 6-3 8h18c0-2-3-2-3-8M10 21a3 3 0 0 0 4 0"/></svg>
          <span>Notifications</span>
        </button>
        <div id="alert-panel" hidden>
          <button id="alert-switch" type="button" role="switch" aria-checked="false" aria-describedby="alert-info" disabled>
            Agent notifications <span aria-hidden="true"></span>
          </button>
          <p id="alert-info">Play one sound and show a Mac notification when an agent finishes or needs your input.</p>
          <button id="alert-test" type="button">Send test notification</button>
          <p id="alert-message" role="status" hidden></p>
        </div>
      </div>
      <button id="theme" type="button">
        <svg class="sun" viewBox="0 0 24 24" aria-hidden="true">
          <circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5"/>
        </svg>
        <svg class="moon" viewBox="0 0 24 24" aria-hidden="true">
          <path d="M21 13A9 9 0 0 1 11 3a9 9 0 1 0 10 10Z"/>
        </svg>
        <span></span>
      </button>
    </header>
    <main>
      <h1>Agent board</h1>
      <p id="counts">Loading sessions…</p>
      <div class="toolbar">
        <label class="search">
          <svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="10" cy="10" r="7"/><path d="m15 15 6 6"/></svg>
          <input type="search" id="search" placeholder="Search sessions, chats and prompts" aria-label="Search all local sessions, paths, chat titles and prompts" aria-keyshortcuts="/" autocomplete="off" maxlength="200">
          <kbd>/</kbd>
        </label>
        <div class="filters" role="group" aria-label="Filter by last activity">
          <button id="all" aria-pressed="true">All sessions <span></span></button>
          <button id="recent" aria-pressed="false">Last 15 min <span></span></button>
        </div>
      </div>
      <div class="board">
        <div class="columns" aria-hidden="true">
          <span>Session</span><span id="unit">Tabs</span><span>Last activity</span><span>Actions</span>
        </div>
        <div id="root"></div>
        <div class="empty" id="empty"><span role="status">Loading sessions…</span><button hidden id="reset">Clear filters</button></div>
      </div>
    </main>
    <footer>Agent board v2 · Refreshes every 3 seconds · Green dots indicate activity in the last 15 minutes.</footer>
  </div>
  <template id="row">
    <section class="session">
      <div class="session-head">
        <div class="identity">
          <svg class="folder" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 5a1 1 0 0 1 1-1h6l2 3h8a1 1 0 0 1 1 1v11a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1zM3 10h18"/></svg>
          <div class="session-name"><h2></h2><span class="path"></span><div class="match-info" hidden></div></div>
        </div>
        <span class="number"></span>
        <span class="activity"></span>
        <div class="actions">
          <button class="btn-toggle" data-action="toggle" aria-expanded="false">
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>Details
          </button>
          <button class="btn-open" data-action="open">Open in Grok Build
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 18 18 6M7 6h11v11"/></svg>
          </button>
        </div>
      </div>
      <div class="tabs" hidden></div>
    </section>
  </template>
  <div class="toast" id="toast" role="status"></div>
<script>
const $ = selector => document.querySelector(selector);
const themeButton = $("#theme");
function updateThemeButton() {
  const target = document.documentElement.dataset.theme === "light" ? "Dark mode" : "Light mode";
  themeButton.querySelector("span").textContent = target;
  themeButton.title = `Switch to ${target.toLowerCase()}`;
  themeButton.setAttribute("aria-label", themeButton.title);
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
const rows = new Map();
const showHistory = new URLSearchParams(location.search).get("all") === "1";
let sessions = [];
let recentOnly = false;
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

const bell = $("#bell"), panel = $("#alert-panel"), toggleAlerts = $("#alert-switch");
let alertRevision = 0;
function showAlerts(open) {
  panel.hidden = !open;
  bell.setAttribute("aria-expanded", open);
  if (open) toggleAlerts.focus();
}
bell.onclick = () => showAlerts(panel.hidden);
document.addEventListener("click", e => {
  if (!e.target.closest(".alerts")) showAlerts(false);
});
document.addEventListener("keydown", e => {
  if (e.key === "Escape" && !panel.hidden) {
    showAlerts(false);
    bell.focus();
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
  bell.classList.toggle("active", enabled);
  bell.title = `Notifications: ${enabled ? "on" : "off"}`;
  bell.setAttribute("aria-label", bell.title);
}
async function setAlerts(action) {
  const test = $("#alert-test");
  ++alertRevision;
  toggleAlerts.disabled = test.disabled = true;
  alertMessage("");
  try {
    const response = await fetch("/api/notifications", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({action}), signal: AbortSignal.timeout(8000)
    });
    if (!response.ok) throw new Error();
    renderAlerts((await response.json()).notifications);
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

function renderAgents(agents) {
  if (!agents || !agents.length) return '<div class="empty">No agent tabs in this session.</div>';
  return agents.map(a => `
    <article data-chat="${esc(a.id)}" class="tab${a.focused?' focused':''}">
      <div class="status${a.live?' live':''}" title="${a.live?'active recently':'idle'}"></div>
      <div>
        <h3 class="tab-title">${highlight(a.name)}<span class="mode">${esc(a.mode)}${a.focused?' · focused':''}</span></h3>
        ${prompts(a)}
      </div>
      <div class="when" title="${esc(timestamp(a.updated_at))}">${ago(a.updated_at)}</div>
    </article>`).join("");
}

function timestamp(seconds) {
  return seconds ? new Date(seconds * 1000).toLocaleString() : "No activity recorded";
}
function text(node, value) {
  if (node.textContent !== String(value)) node.textContent = value;
}
function filterRows() {
  $("#all").setAttribute("aria-pressed", !recentOnly);
  $("#recent").setAttribute("aria-pressed", recentOnly);
  if (!loaded) return;
  let shown = 0, tabs = 0, matches = 0;
  for (const s of sessions) {
    const row = rows.get(s.workspace_id);
    const hidden = recentOnly && !s.live_count;
    const revealed = row.hidden && !hidden;
    row.hidden = hidden;
    if (hidden) continue;
    if (revealed) refreshDetail(row);
    shown++;
    tabs += s.agent_count;
    matches += s.match_count || 0;
  }
  const total = recentOnly ? `${shown} of ${sessions.length}` : shown;
  text($("#counts"), query
    ? `Global search · ${total} session${sessions.length === 1 ? "" : "s"} · ${tabs} chat${tabs === 1 ? "" : "s"} · ${matches} matching prompt${matches === 1 ? "" : "s"}`
    : `${total} ${showHistory ? "saved" : "open"} session${sessions.length === 1 ? "" : "s"} · ${tabs} agent tab${tabs === 1 ? "" : "s"}`);
  $("#empty").hidden = shown !== 0;
  $("#reset").hidden = !query && !recentOnly;
  if (!shown) text($("#empty span"), sessions.length ? "No sessions updated in the last 15 minutes." :
    query ? "No matching sessions, chat titles or prompts." : "No sessions with agent tabs found.");
}

function renderIndex(data) {
  sessions = data.sessions;
  loaded = true;
  root.hidden = false;
  root.classList.toggle("searching", !!query);
  text($("#unit"), query ? "Chats" : "Tabs");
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
      row.dataset.path = s.path;
      row.querySelector("h2").textContent = s.session;
      row.querySelector(".tabs").id = `tabs-${id}`;
      const toggle = row.querySelector(".btn-toggle");
      toggle.setAttribute("aria-controls", `tabs-${id}`);
      toggle.setAttribute("aria-label", `Details for ${s.session}`);
      row.querySelector(".btn-open").setAttribute("aria-label", `Open in Grok Build: ${s.session}`);
      row.querySelector(".path").title = s.path;
      rows.set(id, row);
    }
    if (root.children[index] !== row) root.insertBefore(row, root.children[index] || null);
    row.classList.toggle("current", s.current);
    row.classList.toggle("saved", !!s.saved);
    const info = row.querySelector(".match-info");
    info.hidden = !query;
    if (query) text(info, s.match_count
      ? `${s.match_count} matching prompt${s.match_count === 1 ? "" : "s"}`
      : "Session, path or chat title match");
    const number = row.querySelector(".number");
    text(number, s.agent_count);
    number.classList.toggle("single", s.agent_count === 1);
    number.title = `${s.live_count} of ${s.agent_count} ${query ? "chats" : "tabs"} updated in the last 15 minutes`;
    const activity = row.querySelector(".activity");
    text(activity, ago(s.updated_at));
    activity.title = timestamp(s.updated_at);
    activity.classList.toggle("recent", s.live_count > 0);
    updatePath(row);
  });
  text($("#all span"), sessions.length);
  text($("#recent span"), sessions.filter(s => s.live_count).length);
  filterRows();
  for (const row of rows.values()) refreshDetail(row);
}

function updatePath(row) {
  const path = row.dataset.path;
  const parent = path.slice(0, path.lastIndexOf("/") + 1);
  text(row.querySelector(".path"), row.classList.contains("expanded") ? path : parent);
}

async function getJSON(url, timeout=8000) {
  const response = await fetch(url, {cache: "no-store", signal: AbortSignal.timeout(timeout)});
  if (!response.ok) throw new Error("Request failed");
  return response.json();
}

async function refreshDetail(row) {
  const panel = row.querySelector(".tabs");
  if (row.hidden || panel.hidden || panel.hasAttribute("aria-busy")) return;
  const requested = query;
  panel.setAttribute("aria-busy", "true");
  if (!panel.childElementCount) panel.innerHTML = '<div class="loading">Loading agent tabs…</div>';
  try {
    const data = await getJSON("/api/session?" + new URLSearchParams({id: row.dataset.id, q: requested}));
    if (requested !== query || !row.isConnected) return;
    const html = renderAgents(data.agents);
    if (!panel.hidden && html !== panel.lastHTML) {
      const open = new Set([...panel.querySelectorAll("details[open]")].map(d => d.closest("article").dataset.chat));
      panel.innerHTML = html;
      for (const d of panel.querySelectorAll("details")) d.open = open.has(d.closest("article").dataset.chat);
      panel.lastHTML = html;
    }
  } catch {
    if (!panel.hidden && requested === query) {
      panel.lastHTML = null;
      panel.innerHTML = '<div class="empty error">Could not refresh agent tabs. Retrying…</div>';
    }
  } finally {
    panel.removeAttribute("aria-busy");
  }
}

root.addEventListener("click", async event => {
  const button = event.target.closest("button");
  if (!button) return;
  const row = button.closest(".session");
  if (button.dataset.action === "toggle") {
    const expanded = row.classList.toggle("expanded");
    button.setAttribute("aria-expanded", expanded);
    row.querySelector(".tabs").hidden = !expanded;
    updatePath(row);
    if (expanded) refreshDetail(row);
    return;
  }
  if (button.dataset.action !== "open") return;
  button.disabled = true;
  try {
    const result = await getJSON("/api/open?path=" + encodeURIComponent(row.dataset.path));
    toast(result.ok ? `Opening ${row.querySelector("h2").textContent}…` : result.error);
  } catch {
    toast("Could not open Grok Build. Check the local board server.");
  } finally {
    button.disabled = false;
  }
});
function changeQuery() {
  const next = search.value.trim();
  if (next === query) return;
  query = next;
  requestId++;
  clearTimeout(timer);
  // Never show stale prompts under a new search. Keep expanded sessions mounted.
  loaded = false;
  root.hidden = true;
  for (const row of rows.values()) {
    const panel = row.querySelector(".tabs");
    panel.replaceChildren();
    panel.lastHTML = null;
  }
  text($("#counts"), query ? "Searching all local sessions…" : "Loading sessions…");
  $("#empty").hidden = true;
  timer = setTimeout(tick, query ? 250 : 0);
}
search.addEventListener("input", changeQuery);
$("#all").onclick = () => { recentOnly = false; filterRows(); };
$("#recent").onclick = () => { recentOnly = true; filterRows(); };
$("#reset").onclick = () => {
  search.value = "";
  recentOnly = false;
  changeQuery();
  filterRows();
  search.focus();
};
document.addEventListener("keydown", event => {
  if (event.key === "/" && event.target !== search && !event.metaKey && !event.ctrlKey && !event.altKey) {
    event.preventDefault();
    search.select();
  }
});

async function tick() {
  const id = ++requestId;
  const revision = alertRevision;
  try {
    const params = new URLSearchParams({all: showHistory ? "1" : "0", q: query});
    const data = await getJSON("/api/sessions?" + params, query ? 30000 : 8000);
    if (id !== requestId) return;
    renderIndex(data);
    if (revision === alertRevision && !$("#alert-test").disabled) {
      renderAlerts(data.notifications);
      if (data.notification_error) alertMessage("Could not check or deliver alerts. Try a test notification.", true);
    }
    $("#sync").className = "sync ok";
    text($("#connection"), "Live");
    text($("#stamp"), "· Updated " + new Date(data.generated_at * 1000).toLocaleTimeString());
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


class Handler(BaseHTTPRequestHandler):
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
        port = self.server.server_port
        if (host not in (f"127.0.0.1:{port}", f"localhost:{port}") or
                self.headers.get("Origin") != f"http://{host}" or
                self.headers.get_content_type() != "application/json"):
            self.send_error(403)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 128:
                raise ValueError
            action = json.loads(self.rfile.read(length)).get("action")
            if action == "test":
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

        if path == "/api/sessions":
            include_all = (qs.get("all") or [""])[0] == "1"
            self._json(200, session_index(include_all=include_all, query=qs.get("q", [""])[0].strip()))
            return

        if path == "/api/session":
            wid = (qs.get("id") or [""])[0]
            if not wid:
                self._json(400, {"error": "id required"})
                return
            detail = session_detail(wid, query=qs.get("q", [""])[0].strip())
            if not detail:
                self._json(404, {"error": "session not found"})
                return
            self._json(200, detail)
            return

        if path == "/api/open":
            folder = unquote((qs.get("path") or [""])[0])
            if not folder:
                self._json(400, {"error": "path required"})
                return
            # only allow absolute paths under home (safety)
            p = Path(folder).expanduser().resolve()
            home = HOME.resolve()
            if not str(p).startswith(str(home)):
                self._json(403, {"error": "path outside home"})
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
    CURRENT_PATH = Path(args.current).expanduser().resolve() if args.current else None
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    threading.Thread(target=alerts.run, daemon=True, name="agent-alerts").start()
    print(f"Grok Build board → http://{args.host}:{args.port}")
    print(f"Current session path → {CURRENT_PATH}")
    print("Use Details to view agent tabs or Open in Grok Build to switch sessions.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
