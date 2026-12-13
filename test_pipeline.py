"""Offline tests. The receiver listens only on loopback and uses synthetic credentials."""
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from youtube_queue import Queue


class Receiver(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_POST(self):
        data = self.rfile.read(int(self.headers["Content-Length"]))
        msg = BytesParser(policy=default).parsebytes(
            ("Content-Type: " + self.headers["Content-Type"] + "\r\n\r\n").encode() + data)
        fields = {p.get_param("name", header="content-disposition"): p.get_payload(decode=True)
                  for p in msg.iter_parts()}
        self.server.sent.append((self.path, self.headers["Idempotency-Key"], fields))
        self.reply({"success": True, "request_id": fields["request_id"].decode(), "status": "queued"})

    def do_GET(self):
        if self.path == "/api/uploadposts/users/test":
            self.reply({"success": True, "profile": {"username": "test",
                        "social_accounts": {"youtube": self.server.youtube}}})
            return
        self.server.polls.append(self.path)
        self.reply({"status": "completed", "results": {"youtube": self.server.result}})


class UploadTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        self.server.sent = []
        self.server.polls = []
        self.server.youtube = {"username": "UCBeHuXfDGtOYHPRNytB5WBw"}
        self.server.result = {"success": True, "video_id": "test-receipt"}
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = "http://127.0.0.1:%d/api" % self.server.server_port
        self.env = patch.dict(os.environ, UPLOAD_POST_API_KEY="fake", UPLOAD_POST_PROFILE="test",
                              NO_PROXY="127.0.0.1")
        self.env.start()
        self.addCleanup(self.env.stop)
        self.q = Queue(self.root, self.base)
        self.file = self.root / "test.mp4"
        self.file.write_bytes(b"fixture")
        self.q.register(self.file, "Title", "source")

    def test_wrong_or_unlinked_channel(self):
        for account in (None, "", {"username": "other", "handle": "@ViceClips-b1h"}):
            self.server.youtube = account
            with self.assertRaisesRegex(ValueError, "ViceClips"):
                self.q.approve(self.file, "private")
        self.assertFalse(self.server.sent)

    def test_channel_changed_after_approval(self):
        self.q.approve(self.file, "private")
        self.server.youtube = {"username": "other"}
        self.q.flush()
        self.assertFalse(self.server.sent)
        self.assertFalse(self.q.ready())

    def test_approval(self):
        self.q.flush()
        self.assertFalse(self.server.sent)
        with self.assertRaises(ValueError):
            self.q.approve(self.file, "public")
        self.q.approve(self.file, "private")
        self.q.flush()
        self.assertFalse(self.q.ready())
        q = Queue(self.root, self.base)
        q.flush()
        self.assertTrue(q.ready())
        q.flush()
        self.assertEqual(len(self.server.sent), 1)
        with self.assertRaises(ValueError):
            q.approve(self.file, "public")
        path, key, fields = self.server.sent[0]
        self.assertEqual(path, "/api/upload")
        self.assertEqual(fields["request_id"].decode(), key)
        self.assertEqual(fields["privacyStatus"], b"private")
        self.assertEqual(fields["platform[]"], b"youtube")
        self.assertEqual(fields["video"], self.file.read_bytes())
        self.assertEqual(self.server.polls, ["/api/uploadposts/status?request_id=" + key])
        self.file.write_bytes(b"second")
        q.register(self.file, "Next", "other")
        q.approve(self.file, "public")
        q.flush()
        self.assertEqual(self.server.sent[-1][2]["privacyStatus"], b"public")

    def test_changed(self):
        self.q.approve(self.file, "private")
        self.file.write_bytes(b"changed")
        self.q.flush()
        self.assertFalse(self.server.sent)

    def test_provider_failure(self):
        self.server.result = {"success": False, "status": "failed"}
        self.q.approve(self.file, "private")
        for _ in range(3):
            self.q.flush()
        self.assertFalse(self.q.ready())
        self.assertEqual(len(self.server.sent), 1)

    def test_lost_response(self):
        import requests
        self.q.approve(self.file, "private")
        with patch("youtube_queue.requests.post", side_effect=requests.Timeout):
            self.q.flush()
        self.assertFalse(self.q.ready())
        self.q.flush()
        self.assertTrue(self.q.ready())
        self.assertEqual(len(self.server.polls), 1)
        self.assertFalse(self.server.sent)

    def test_cli_with_receiver(self):
        import autoshorts as a
        self.q = Queue(self.root, self.base)
        with patch.multiple(a, STATE_FOLDER=self.root, STATE_FILE=self.root/"processed.json",
                            INPUT_FOLDER=self.root/"empty", queue=lambda: self.q):
            def run(*args):
                ns = a.build_parser().parse_args(args)
                ns.func(ns)
            run("monitor", "--once")
            self.assertFalse(self.server.sent)
            run("approve", str(self.file), "--privacy", "private")
            run("monitor", "--once")
            self.assertTrue(self.q.ready())
            self.assertEqual(len(self.server.sent), 1)

    def test_rendered(self):
        folder = os.getenv("AUDIT_RENDER_DIR")
        if not folder:
            self.skipTest("Set AUDIT_RENDER_DIR to exercise real rendered files")
        files = list(Path(folder).glob("auto-*/clip_*_final.mp4"))
        self.assertGreaterEqual(len(files), 2)
        for file, privacy in zip(files, ("private", "public")):
            self.q.register(file, "GTA", "generated")
            self.q.approve(file, privacy)
            self.q.flush()
            self.q.flush()
            self.assertEqual(self.server.sent[-1][2]["video"], file.read_bytes())
            self.assertEqual(self.server.sent[-1][2]["privacyStatus"].decode(), privacy)
        self.assertEqual(len(self.server.sent), 2)




class PipelineTests(unittest.TestCase):
    def setUp(self):
        import autoshorts
        self.a = autoshorts
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        mapping = dict(INPUT_FOLDER=self.root/"input", OUTPUT_FOLDER=self.root/"output",
                       STATE_FOLDER=self.root/"state", STATE_FILE=self.root/"state/processed.json",
                       FETCHED_FILE=self.root/"state/fetched.json", CANDIDATE_HISTORY=self.root/"history.jsonl")
        patches = patch.multiple(self.a, **mapping)
        patches.start()
        self.addCleanup(patches.stop)
        self.a.INPUT_FOLDER.mkdir()

    def test_retry_live(self):
        from concurrent.futures import Future
        job = Future()
        job.set_exception(RuntimeError("no recording"))
        with patch.object(self.a, "LIVE_JOBS", {"abcdefghijk": job}):
            self.a.finish_live()
            self.assertIn("retry_at", self.a.load_fetched()["abcdefghijk"])
            job = Future()
            job.set_result(None)
            self.a.LIVE_JOBS["abcdefghijk"] = job
            self.a.finish_live()
            self.assertTrue(self.a.load_fetched()["abcdefghijk"]["complete"])

    def test_record_cap(self):
        import yt_dlp
        if not os.getenv("AUDIT_RENDER_DIR"):
            self.skipTest("Rendered fixture required")
        src = max(Path(os.getenv("AUDIT_RENDER_DIR")).glob("auto-*/clip_*_final.mp4"), key=lambda x:x.stat().st_size)
        with patch.object(yt_dlp.YoutubeDL, "extract_info", return_value={"url": str(src), "is_live": True}):
            self.a.record_live({"url":"fixture", "id":"abcdefghijk"}, 4)
        video = self.a.INPUT_FOLDER / "live-abcdefghijk.mp4"
        self.assertAlmostEqual(self.a.ffprobe_duration(video), 4, delta=.2)
        self.assertTrue(self.a.has_audio(video))

    def test_monitor_content_tracking(self):
        a = self.a
        v = a.INPUT_FOLDER / "video.mp4"
        v.write_bytes(b"foo")
        with patch.object(a, "process_video", side_effect=[RuntimeError("test"), 1, 1]) as process, patch.object(a.time, "sleep"):
            with self.assertRaises(RuntimeError):
                a.monitor_once()
            a.monitor_once()
            a.monitor_once()
            self.assertEqual(process.call_count, 2)
            v.write_bytes(b"bar")
            a.monitor_once()
            self.assertEqual(process.call_count, 3)

    def test_segments_fallback(self):
        a = self.a
        data = {"segments":[{"text":"demo", "start":1, "end":25}],"duration":30}
        path = self.root / "transcript.json"
        path.write_text(json.dumps(data))
        result = self.root / "clips.json"
        with patch.dict(os.environ, USE_CUDA="0", GEMINI_API_KEY="dummy"), patch.object(a, "_analyze_with_gemini", side_effect=ValueError("401")), patch.object(a, "_ollama_generate", return_value="junk"), patch.object(a, "ollama_model", return_value="mock"):
            a.cmd_analyze(a.argparse.Namespace(video="demo.mp4", transcript=path, output=result))
        self.assertEqual(json.loads(result.read_bytes())["analyzer"], "segments")

    def test_startup_gate(self):
        a = self.a
        with patch.dict(os.environ, AUTOSHORTS_STARTUP_DIR=str(self.root), UPLOAD_POST_API_KEY="", UPLOAD_POST_PROFILE=""):
            args = a.argparse.Namespace(uninstall=False)
            with self.assertRaises(SystemExit):
                a.cmd_install(args)
            launcher = self.root / "autoshorts-serve.vbs"
            self.assertFalse(launcher.exists())
            with patch.object(Queue, "ready", return_value=True):
                a.cmd_install(args)
            self.assertIn("pythonw.exe", launcher.read_text())
            args.uninstall = True
            a.cmd_install(args)
            self.assertFalse(launcher.exists())


if __name__ == "__main__":
    unittest.main()
