from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import discover
from fleet import FleetError, local_base

ROOT = Path(__file__).resolve().parents[1]


class LocalServer:
    def __init__(self):
        self.lock = threading.Lock()
        self.started = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.active = self.peak = self.calls = 0
        self.delay = 0
        self.replies = []
        self.redirect = None
        state = self

        class Handler(BaseHTTPRequestHandler):
            def reply(self, data):
                raw = json.dumps(data).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if state.redirect:
                    self.send_response(302)
                    self.send_header("Location", state.redirect)
                    self.end_headers()
                elif self.path == "/v1/models":
                    self.reply({"data": [{"id": "fixture"}]})
                else:
                    self.send_error(404)

            def do_POST(self):
                if self.path != "/v1/chat/completions":
                    return self.send_error(404)
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with state.lock:
                    state.active += 1
                    state.peak = max(state.active, state.peak)
                    state.calls += 1
                    answer = state.replies.pop(0) if state.replies else ("done", "stop")
                    state.started.set()
                try:
                    state.release.wait(15)
                    time.sleep(state.delay)
                    self.reply({"model": body["model"], "choices": [
                        {"message": {"content": answer[0]}, "finish_reason": answer[1]}]})
                finally:
                    with state.lock:
                        state.active -= 1

            def log_message(self, *args):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.http.server_port}/v1"

    def close(self):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join()


class FleetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.server = LocalServer()
        self.addCleanup(self.server.close)
        self.env = {**os.environ, "TEST_BASE": self.server.base, "TEST_MODEL": "fixture"}
        self.profile = self.directory / "fleet.local.json"
        self.packet = self.directory / "task.txt"
        self.packet.write_text("Return a status.", encoding="utf-8")
        self.worker = {"transport": "chat", "model_env": "TEST_MODEL", "endpoint_env": "TEST_BASE",
                       "roles": ["review"], "slots": 1}
        self.configure({"one": self.worker})

    def configure(self, workers):
        self.profile.write_text(json.dumps({"workers": workers}), encoding="utf-8")

    def start(self, *args, script="fleet.py"):
        return subprocess.Popen([sys.executable, str(ROOT / script), "--profile", str(self.profile), *args],
                                cwd=self.directory, env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

    def finish(self, process, expected=0):
        out, err = process.communicate(timeout=30)
        self.assertEqual(process.returncode, expected, err)
        return err if expected else json.loads(out)

    def dispatch(self, worker="one", *extras):
        return self.start("run", worker, "--packet", str(self.packet), *extras)

    def test_private_addresses_only(self):
        for url in ("https://example.org/v1", "http://8.8.8.8/v1", "file:///v1",
                    "http://user@127.0.0.1/v1", "http://127.0.0.1/v1?key=something"):
            with self.subTest(url=url), self.assertRaises(FleetError):
                local_base(url)
        self.assertEqual(local_base("http://[::1]/v1/"), "http://[::1]/v1")

    def test_probe_and_reject_redirect(self):
        self.assertTrue(self.finish(self.start("probe", "one"))["ok"])
        self.env["TEST_MODEL"] = "absent"
        self.assertIn("did not advertise", self.finish(self.start("probe", "one"), 1))
        self.server.redirect = self.server.base + "/models"
        self.assertIn("HTTP 302", self.finish(self.start("probe", "one"), 1))

    def test_two_chats_share_one_slot(self):
        self.server.release.clear()
        first = self.dispatch()
        try:
            self.assertTrue(self.server.started.wait(8))
            blocked = self.dispatch("one", "--wait", "0")
            self.assertIn("busy", self.finish(blocked, 1))
            second = self.dispatch()
        finally:
            self.server.release.set()
        self.finish(first)
        self.finish(second)
        self.assertEqual(self.server.peak, 1)

    def test_independent_workers_overlap(self):
        self.configure({"one": self.worker, "two": self.worker})
        self.server.delay = 1.2
        a, b = self.dispatch(), self.dispatch("two")
        self.finish(a)
        self.finish(b)
        self.assertEqual(self.server.peak, 2)

    def test_incomplete_answer_releases_lease(self):
        self.server.replies = [("partial", "length")]
        self.assertIn("incomplete", self.finish(self.dispatch(), 1))
        self.assertEqual(self.finish(self.dispatch())["result"], "done")

    def test_agent_probe_and_packet(self):
        adapter = self.directory / "adapter.py"
        adapter.write_text('import json,sys\np=json.load(sys.stdin)\nprint(json.dumps({"ok":True,**p}))\n')
        self.configure({"agent": {"transport": "agent", "adapter_env": "TEST_ADAPTER", "roles": ["test"]}})
        self.env["TEST_ADAPTER"] = str(adapter)
        self.assertEqual(self.finish(self.start("probe", "agent"))["action"], "probe")
        self.assertEqual(self.finish(self.dispatch("agent"))["task"], "Return a status.")

    def source_repo(self):
        repo = self.directory / "source"
        repo.mkdir()
        def git(*args):
            subprocess.run(["git", *args], cwd=repo, capture_output=True, check=True)
        git("init", "-q")
        target = repo / "value.py"
        target.write_bytes(b"value = 0\n")
        git("add", "value.py")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
        return repo, target

    def test_coding_worker_repairs_and_returns_applicable_patch(self):
        repo, target = self.source_repo()
        self.server.replies = [(json.dumps({"content": f"value = {n}\n"}), "stop") for n in (1, 2)]
        output = self.directory / "change.patch"
        args = ("--worker", "one", "--repo", str(repo), "--file", "value.py", "--task", "Use two",
                "--patch", str(output), "--check", sys.executable, "-B", "-c",
                "from value import value; assert value == 2")
        result = self.finish(self.start(*args, script="coding.py"))
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(target.read_bytes(), b"value = 0\n")
        subprocess.run(["git", "apply", "--check", str(output)], cwd=repo, check=True)
        self.assertEqual(self.server.calls, 2)

    def test_check_rewriting_target_rejects_patch(self):
        repo, target = self.source_repo()
        self.server.replies = [(json.dumps({"content": "value = 2\n"}), "stop")]
        output = self.directory / "change.patch"
        process = self.start("--worker", "one", "--repo", str(repo), "--file", "value.py",
                             "--task", "Use two", "--patch", str(output), "--check",
                             sys.executable, "-c", "open('value.py','w').write('value = 3')",
                             script="coding.py")
        self.assertIn("check changed the candidate", self.finish(process, 1))
        self.assertFalse(output.exists())
        self.assertEqual(target.read_bytes(), b"value = 0\n")

    def test_multiple_identical_gpus(self):
        with patch.object(discover, "output", return_value="Test GPU, 120, 100\nTest GPU, 120, 90"):
            self.assertEqual(len(discover.nvidia()), 2)


if __name__ == "__main__":
    unittest.main()
