# Local agent board v2.3.1

> **Now also at [local-agent-board](https://github.com/dennisahuja/local-agent-board).** The board covers Grok Build, Claude Code and VS Code/Copilot, so new releases (2.4+) ship there under a name that fits. This repo stays up for existing links and users; your settings carry over if you switch.

**Grok Build, Claude Code, and VS Code Chat**: one local page that shows every coding-agent session on your Mac, pings you when an agent finishes or needs approval, and searches your past prompts. One Python file, standard library only, nothing leaves your machine.

[![tests](https://github.com/dennisahuja/grok-build-board/actions/workflows/tests.yml/badge.svg)](https://github.com/dennisahuja/grok-build-board/actions/workflows/tests.yml)

![Agent board: sessions from Grok Build, Claude Code and VS Code, unread alerts, the agent detail panel and live RAM & CPU (demo data)](docs/board.png)

- **All apps** shows open Grok Build sessions, live Claude Code sessions, and VS Code chats updated in the last 15 minutes. Select **VS Code** or use global search to find older chats, including Copilot chats started without a folder.
- Click a session name or its chevron to show the workspace path and agent tabs beside the list. Click again or press **Esc** to close. On phones, use **×** to return to the list.
- Filter by **All sessions**, **Last 15 min**, or **Alerts** (sessions with unread notifications). On small screens, settings are under the sliders button.
- **Open in Grok Build** or **Open in VS Code** opens the workspace folder in that editor. For a folderless Copilot chat, **Show VS Code** brings the app forward without opening a folder or switching chats. **Copy resume** copies a Claude Code resume command for you to run in your terminal; it does not start a new process.
- **ⓘ** marks sessions whose last recorded agent activity was at least seven days ago. Hover or click for the timestamp. Sessions without a known activity time stay unmarked.
- Custom favicon on the browser tab.

Claude Code uses `~/.claude/sessions` for live status and `~/.claude/projects` for local transcripts. Claude Code extension sessions using this store appear under Claude Code.

For VS Code, the board reads `workspaceStorage/*/chatSessions/*.jsonl` and `globalStorage/agent-host.db` under `~/Library/Application Support/Code/User/`. It uses the latter to identify non-archived Copilot SDK chats and reads their original user messages from `~/.copilot/session-state/<id>/events.jsonl`. Standalone Copilot CLI chats not linked to VS Code are excluded. Activity reflects the transcript’s last update, not whether the editor is running.

## Live resource usage

Enable **Settings → RAM & CPU** for per-app readings and a combined total, independent of search and filters. The switch defaults to off and is remembered in this browser. Only visible, opted-in board tabs request readings, every three seconds.

The board uses macOS `ps` to count the user's Grok Build/Cursor and VS Code apps and helpers, `grok-agents`, and native `claude` or `claude-code` processes. VS Code includes the entire editor, not just AI; a separately running Claude Code binary counts only under Claude Code. Claude Desktop, generic Node processes and unrelated terminal commands are excluded. CPU follows Activity Monitor's convention: 100% is one core. RAM sums resident memory (RSS) and can count shared memory more than once. Only aggregated process metrics are sent to the browser.

## Grok Build notifications

Turn on **Notifications** under **Settings** and use **Test notification** to check the sound. If needed, allow notifications and sounds for Script Editor in macOS System Settings and check Focus. The switch is off by default. Its setting is stored in `~/.config/grok-build-board/notifications-enabled`.

The local server checks non-archived, top-level agents every two seconds, even with the browser closed or a search active. A Mac notification with one Glass sound names the session and chat when a running agent becomes idle or an agent starts waiting for approval or a plan review. Existing requests are silent on startup. Clearing a request alone does not trigger a second alert.

Sessions with unread alerts move to the top and show a bell and count. Select the session to see which agent triggered each alert, why, and when. Use **×** to mark it as read across browser tabs. The latest alert per agent stays visible across page refreshes, even for a closed chat, until dismissed or the local server restarts. Test notifications don't mark an agent.

Detection relies on Cursor's local agent metadata, not the green activity dots. A very short run may fall between checks, and a cancelled run can look like a finished run. Keep one board server running; multiple browser tabs are fine.

## Global search

Press `/` and type a topic to search open and saved local workspaces by name, path, chat title and user prompt history. `privatelink`, `Private Link` and `private-link` find the same results. Clear the field to return to the live board.

Select a session to see the latest matching excerpt per chat, then **earlier matching prompts** for older hits. Activity times refer to the chat, not the matching prompt. **Last 15 min** narrows the results to recently updated sessions.

Search uses local chat metadata and available transcripts. It does not search assistant replies, tool output or project files. Parsed user prompts are cached in memory.

## Run on macOS

Requires Python 3.9+ and local data from Grok Build, Claude Code or VS Code. No pip packages are needed. Unzip, open Terminal in the extracted `grok-build-board` folder and run:

```bash
bash start.sh
```

This opens http://127.0.0.1:8787/ in your browser. Run the same command after a reboot. Use `bash start.sh status` to check the board. If the port is occupied, use `GROK_BOARD_PORT=8788 bash start.sh`. Set `GROK_BOARD_CURRENT` to an absolute workspace path before launching to mark that workspace as Current. No machine-specific workspace is pinned by default.

## Try it with demo data

No Grok Build, Claude Code or VS Code history? Run the board against a throwaway demo home instead. It never touches your real data:

```bash
python3 tools/demo_data.py /tmp/board-demo
HOME=/tmp/board-demo python3 server.py --port 8790
```

Then open http://127.0.0.1:8790/. Press `/` and search for `private link` to try separator-insensitive search.

<p><img src="docs/search.png" alt="Global search for 'private link' highlighting PrivateLink in an older prompt (demo data)" width="68%"> <img src="docs/phone.png" alt="Phone layout (demo data)" width="23%"></p>

## Security

The board shows your private prompt history, so it only talks to your own browser on your own Mac:

- It binds to `127.0.0.1` and refuses to start on any other address.
- Every request must carry `Host: 127.0.0.1:<port>` or `localhost:<port>`. This blocks **DNS rebinding**, where a web page points its own hostname at 127.0.0.1 and then reads the board as if it were the same site.
- Every `/api/` request must carry an `X-Board-Request: 1` header. Another site can't add that header without a CORS preflight, and the board never approves one, so a page can't trigger **Open in…** or read data with an `<img>` or `fetch` call.
- The settings endpoint also requires a matching `Origin` and a small JSON body. **Open in…** refuses paths outside your home folder. The page can't be framed.
- Notifications pass chat titles to `osascript` as arguments, never as AppleScript source.

Versions before 2.3.1 didn't check `Host` or the custom header on read requests. Please upgrade.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

The tests build demo data in a temporary HOME, run the real HTTP server and cover the security checks, all three chat sources, search, alerts and resource parsing. CI runs them on Python 3.9 (the macOS system Python) and 3.13.

## Optional zsh shortcut

If you move the extracted folder to your home directory, add this line to `~/.zshrc` and reopen Terminal:

```bash
alias gw-board='bash "$HOME/grok-build-board/start.sh"'
```
