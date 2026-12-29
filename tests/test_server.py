"""End-to-end tests against demo data in a throwaway HOME. Standard library only.

  python3 -m unittest discover -s tests -v
"""
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
FAKE_HOME = Path(tempfile.mkdtemp(prefix="board-test-"))
os.environ["HOME"] = str(FAKE_HOME)  # Before importing server: it reads Path.home() at import.
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]

import demo_data  # noqa: E402

demo_data.build(FAKE_HOME, live_pid=os.getpid())

import server  # noqa: E402

API = {"X-Board-Request": "1"}


class BoardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.port = cls.httpd.server_port
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def request(self, path, headers=None, method="GET", body=None, host=None):
        con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = {"Host": host or f"127.0.0.1:{self.port}", **(headers or {})}
        con.request(method, path, body=body, headers=hdrs)
        res = con.getresponse()
        data = res.read()
        con.close()
        return res, data

    def api(self, path):
        res, data = self.request(path, API)
        self.assertEqual(res.status, 200, data[:200])
        return json.loads(data)

    # --- security -------------------------------------------------------------------------

    def test_page_has_security_headers(self):
        res, body = self.request("/")
        self.assertEqual(res.status, 200)
        self.assertIn(b"Local agent board", body)
        self.assertEqual(res.getheader("X-Frame-Options"), "DENY")
        self.assertEqual(res.getheader("X-Content-Type-Options"), "nosniff")

    def test_foreign_host_is_rejected(self):
        # What a DNS-rebinding page would send after pointing its own name at 127.0.0.1.
        for path in ("/", "/api/sessions?all=1", "/api/session?id=ws-infra"):
            res, _ = self.request(path, API, host=f"attacker.example:{self.port}")
            self.assertEqual(res.status, 403, path)

    def test_localhost_name_is_allowed(self):
        res, _ = self.request("/api/sessions", API, host=f"localhost:{self.port}")
        self.assertEqual(res.status, 200)

    def test_api_requires_custom_header(self):
        for path in ("/api/sessions", "/api/usage", f"/api/open?path={FAKE_HOME}"):
            res, _ = self.request(path)
            self.assertEqual(res.status, 403, path)

    def test_open_refuses_paths_outside_home(self):
        res, _ = self.request("/api/open?path=/etc", API)
        self.assertEqual(res.status, 403)

    def test_post_requires_matching_origin(self):
        body = json.dumps({"action": "off"})
        base = {"Content-Type": "application/json", **API}
        res, _ = self.request("/api/notifications", base, "POST", body)
        self.assertEqual(res.status, 403)
        res, _ = self.request("/api/notifications", {**base, "Origin": "https://attacker.example"}, "POST", body)
        self.assertEqual(res.status, 403)
        res, data = self.request("/api/notifications", {**base, "Origin": f"http://127.0.0.1:{self.port}"},
                                 "POST", body)
        self.assertEqual(res.status, 200)
        self.assertEqual(json.loads(data), {"notifications": False})

    def test_refuses_to_bind_beyond_localhost(self):
        run = subprocess.run([sys.executable, "-I", str(ROOT / "server.py"), "--host", "0.0.0.0", "--port", "0"],
                             capture_output=True, text=True, timeout=20)
        self.assertEqual(run.returncode, 2)
        self.assertIn("private chat history", run.stderr)

    # --- features -------------------------------------------------------------------------

    def test_lists_all_three_apps(self):
        data = self.api("/api/sessions?all=1")
        apps = {s["app"] for s in data["sessions"]}
        self.assertEqual(apps, {"Grok Build", "Claude Code", "VS Code"})
        names = {s["session"] for s in data["sessions"]}
        self.assertTrue({"infra-terraform", "vllm-serving", "feature-store", "drift-monitor",
                         "Regex for k8s event reasons"} <= names, names)

    def test_search_ignores_separators(self):
        for query in ("privatelink", "Private Link", "private-link"):
            data = self.api("/api/sessions?" + urlencode({"q": query}))
            hits = {s["session"]: s["match_count"] for s in data["sessions"]}
            self.assertEqual(hits.get("infra-terraform"), 1, (query, hits))

    def test_search_reaches_every_source(self):
        for query, session in (("watermark", "feature-store"), ("PSI", "drift-monitor"),
                               ("nvidia.com/gpu", "Regex for k8s event reasons")):
            data = self.api("/api/sessions?" + urlencode({"q": query}))
            self.assertIn(session, {s["session"] for s in data["sessions"]}, query)

    def test_grok_detail_shows_agents_and_last_prompt(self):
        detail = self.api("/api/session?id=ws-infra")
        agents = {a["name"]: a for a in detail["agents"]}
        self.assertEqual(len(agents), 3)
        karpenter = agents["Move EKS GPU node groups to Karpenter"]
        self.assertTrue(karpenter["focused"])
        self.assertTrue(karpenter["prompt"].startswith("Also cap the pool"))

    def test_claude_resume_command_is_shell_quoted(self):
        data = self.api("/api/sessions?source=claude")
        row = next(s for s in data["sessions"] if s["session"] == "feature-store")
        self.assertEqual(row["resume"], "cd -- /Users/alex/work/feature-store && claude --resume "
                                        "3f1c2a9e-7b4d-4e8a-9c1f-2d6b8e0a4c11")
        self.assertEqual(server.shlex.split(row["resume"])[2], "/Users/alex/work/feature-store")

    def test_folderless_copilot_chat_has_no_path(self):
        data = self.api("/api/sessions?source=vscode&all=1")
        row = next(s for s in data["sessions"] if s["label"] == "VS Code · Copilot")
        self.assertEqual(row["path"], "")

    def test_alerts_are_edge_triggered(self):
        sent = []
        original = server.notify
        server.notify = lambda title, message: sent.append((title, message)) or True
        try:
            server.alerts.configure(True)  # Baseline: the agent already waiting must not alert.
            server.alerts.poll()
            self.assertEqual(sent, [])
            demo_data.set_agent_state(FAKE_HOME, "c-karpenter", "idle")  # running -> idle
            demo_data.set_agent_state(FAKE_HOME, "c-alerts", "waiting")  # idle -> waiting
            server.alerts.poll()
            server.alerts.poll()  # No change: no second alert.
            self.assertEqual(sorted(t for t, _ in sent),
                             ["Agent finished · infra-terraform", "Needs your input · vllm-serving"])
            data = self.api("/api/sessions")
            alerts = {s["session"]: s["alert_count"] for s in data["sessions"] if s["alert_count"]}
            self.assertEqual(alerts, {"infra-terraform": 1, "vllm-serving": 1})
        finally:
            server.notify = original
            server.alerts.configure(False)
            demo_data.set_agent_state(FAKE_HOME, "c-karpenter", "running")
            demo_data.set_agent_state(FAKE_HOME, "c-alerts", "idle")

    def test_resource_totals_groups_processes(self):
        ps = "\n".join([
            "12.5 204800 /Applications/Cursor.app/Contents/MacOS/Cursor",
            " 3.0 102400 Cursor Helper (Renderer)",
            " 1.5  51200 grok-agents",
            "40.0 409600 claude",
            " 2.0 307200 /Applications/Visual Studio Code.app/Contents/MacOS/Code",
            " 9.9 999999 /usr/bin/python3",
        ])
        totals = server.resource_totals(ps)
        self.assertEqual(totals["apps"]["Grok Build"]["process_count"], 3)
        self.assertEqual(totals["apps"]["Claude Code"]["cpu_percent"], 40.0)
        self.assertEqual(totals["apps"]["VS Code"]["ram_bytes"], 307200 * 1024)
        self.assertEqual(totals["process_count"], 5)

    def test_usage_endpoint_returns_aggregates_only(self):
        data = self.api("/api/usage")
        self.assertEqual(set(data), {"apps", "cpu_percent", "ram_bytes", "process_count"})


if __name__ == "__main__":
    unittest.main()
