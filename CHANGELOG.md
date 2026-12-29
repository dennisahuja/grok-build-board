# Changelog

## 2.3.1 (2026-12-29)

### Security
- Reject requests whose `Host` header isn't `127.0.0.1:<port>` or `localhost:<port>`. Before this, a web page using DNS rebinding could read the session list and prompt history.
- Require an `X-Board-Request: 1` header on every `/api/` request, so other sites can't trigger **Open in…** or read data with `<img>`, forms or `fetch`.
- Refuse to start on any address other than `127.0.0.1` or `localhost`.
- Add `X-Frame-Options: DENY`, `frame-ancestors 'none'`, `nosniff` and `no-referrer` headers.
- `start.sh stop` only stops a board server on the port, never an unrelated program.

### Added
- `tools/demo_data.py`: a throwaway demo HOME with Grok Build, Claude Code, VS Code and Copilot chats, for trying the board and for screenshots.
- `tests/`: an end-to-end test suite (standard library `unittest`), with CI on Python 3.9 and 3.13.

## 2.3
- Claude Code sessions: live status from `~/.claude/sessions`, history from `~/.claude/projects`, and a **Copy resume** command.
- VS Code Chat and Copilot SDK chats, including folderless Copilot chats.
- App picker (All apps / Grok Build / Claude Code / VS Code).
- Optional live RAM & CPU panel per app.

## 2.1
- Side detail panel, session filters (All / Last 15 min / Alerts), unread alerts per agent, stale-session marker.

## 2.0
- Open Grok Build sessions, agent notifications, global search.
