# Grok Build live board v2.1

**Grok Build → sessions → (on click) agent tabs**

![Grok Build board: sessions with unread alerts and the agent detail panel (demo data)](docs/board.png)

- Lists **currently open** Grok Build windows (from Cursor `windowsState`).
- Click a session name or its chevron to show the workspace path and agent tabs beside the list. Click again or press **Esc** to close. On phones, use **×** to return to the list.
- Filter by **All sessions**, **Last 15 min**, or **Alerts** (sessions with unread notifications). On small screens, settings are under the sliders button.
- **Open in Grok Build**: jump to that folder in the Agent Window.
- **ⓘ** marks sessions whose last recorded agent activity was at least seven days ago. Hover or click for the timestamp. Sessions without a known activity time stay unmarked.
- Custom favicon on the browser tab.

## Agent notifications

Turn on **Notifications** under **Settings** and use **Test notification** to check the sound. If needed, allow notifications and sounds for Script Editor in macOS System Settings and check Focus. The switch is off by default. Its setting is stored in `~/.config/grok-build-board/notifications-enabled`.

The local server checks non-archived, top-level agents every two seconds, even with the browser closed or a search active. A Mac notification with one Glass sound names the session and chat when a running agent becomes idle or an agent starts waiting for approval or a plan review. Existing requests are silent on startup. Clearing a request alone does not trigger a second alert.

Sessions with unread alerts move to the top and show a bell and count. Select the session to see which agent triggered each alert, why, and when. Use **×** to mark it as read across browser tabs. The latest alert per agent stays visible across page refreshes, even for a closed chat, until dismissed or the local server restarts. Test notifications don't mark an agent.

Detection relies on Cursor's local agent metadata, not the green activity dots. A very short run may fall between checks, and a cancelled run can look like a finished run. Keep one board server running; multiple browser tabs are fine.

## Global search

Press `/` and type a topic to search open and saved local workspaces by name, path, chat title and user prompt history. `privatelink`, `Private Link` and `private-link` find the same results. Clear the field to return to the live board.

Select a session to see the latest matching excerpt per chat, then **earlier matching prompts** for older hits. Activity times refer to the chat, not the matching prompt. **Last 15 min** narrows the results to recently updated sessions.

Search uses local chat metadata and available transcripts. It does not search assistant replies, tool output or project files. Parsed user prompts are cached in memory.

## Run on macOS

Requires Python 3.9+ and Cursor/Grok Build with local workspace data. No pip packages are needed. Unzip, open Terminal in the extracted grok-build-board folder and run:

```bash
bash start.sh
```

This opens http://127.0.0.1:8787/ in your browser. Run the same command after a reboot. The board reads this Mac’s local Cursor data. No chat history is bundled.

Use `bash start.sh status` to check the board. Use an unused port, e.g. `GROK_BOARD_PORT=8788 bash start.sh`, if 8787 is taken. To mark a specific workspace as Current, set `GROK_BOARD_CURRENT` to its absolute path when starting the server. Otherwise the launcher uses the local window list without pinning a workspace.

## Optional zsh shortcut

If you move the extracted folder to your home directory, add this line to ~/.zshrc and reopen Terminal:

```bash
alias gw-board='bash "$HOME/grok-build-board/start.sh"'
```
