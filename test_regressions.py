"""Regression tests for the audit findings. Each test names the production change it guards."""
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

import autoshorts as app
import cc_publish
import highlights
import review_inbox
from direct_youtube import DirectQueue, CHANNEL_ID
from test_direct_youtube import response
from youtube_queue import Queue, digest


class RecordingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def record(self, seconds):
        info = {"id": "abcdefghijk", "channel_id": "source", "is_live": True,
                "requested_formats": [{"url": "https://x/1"}, {"url": "https://x/2"}]}
        def ffmpeg(command, *args, **kwargs):
            Path(command[-1]).write_bytes(b"recording")
            return Mock(returncode=0)

        with patch("yt_dlp.YoutubeDL") as ydl, patch("autoshorts.subprocess.run", side_effect=ffmpeg) as run, \
                patch.object(app, "ffprobe_duration", return_value=seconds), \
                patch.object(app, "has_audio", return_value=True), \
                patch.object(app, "ffprobe_dimensions", return_value=(640, 360)), \
                patch.object(app, "INPUT_FOLDER", self.folder):
            ydl.return_value.__enter__.return_value.extract_info.return_value = info
            app.record_live({"url": "https://www.youtube.com/watch?v=abcdefghijk", "id": "abcdefghijk",
                             "channel_id": "source"}, seconds)
        return run.call_args.kwargs["timeout"]

    def test_recording_allows_bounded_connection_time(self):
        self.assertEqual(self.record(10), 70)
        self.addCleanup((self.folder / "live-abcdefghijk.mp4").unlink, missing_ok=True)
        self.assertEqual(self.record(1500), 1560)


class AutomaticTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.rendered = []
        self.transcripts = []

        def render(video, out, clip, transcript):
            final = out / f"clip_{int(clip['id'])}_final.mp4"
            final.write_bytes(b"render")
            final.with_suffix(".ass").write_text("Dialogue: 0,Hook,Title")
            self.rendered.append(dict(clip))
            return final

        def transcribe(ns):
            Path(ns.output).write_text(json.dumps(self.transcripts[-1]))

        def analyze(ns):
            Path(ns.output).write_text(json.dumps(self.__dict__.get("analysis")))

        self.patched_transcribe = app.cmd_transcribe
        patches = patch.multiple(app, render_highlight=render, cmd_transcribe=transcribe, cmd_analyze=analyze,
                                 OUTPUT_FOLDER=self.root / "output", INPUT_FOLDER=self.root / "input",
                                 STATE_FOLDER=self.root / "state", LIVE_GAMES=("GTA 5", "GTA 6"))
        patches.start()
        self.addCleanup(patches.stop)
        (self.root / "input").mkdir()
        (self.root / "state" / "streams").mkdir(parents=True)
        self.video = self.root / "input" / "live-abcdefghijk.mp4"
        self.video.write_bytes(b"fixture-recording")
        self.video.with_suffix(".jpg").write_bytes(b"frame")
        self.sha = app.sha256_of(self.video)
        (self.root / "state" / "streams" / "abcdefghijk.json").write_text(json.dumps(
            dict(id="abcdefghijk", title="GTA 6 stream", channel="Creator", channel_id="UCsource",
                 game="GTA 6", license="creativeCommon", auto_cc=True, recording_sha=self.sha)))
        self.words = {"video": self.video.name, "duration": 90, "segments": [
            {"start": 0, "end": 90, "text": "hello there", "words": [
                {"s": 1.0, "e": 1.4, "t": "hello"}, {"s": 2.0, "e": 2.4, "t": "there"}]}]}

    def run_pipeline(self, analysis, transcript=None):
        self.analysis = analysis
        self.transcripts.append(transcript or self.words)
        return app.process_video(self.video, self.sha)

    def test_five_second_silent_clip_is_not_published_as_approved(self):
        with patch.object(app,"ffprobe_duration",return_value=5), patch.object(highlights,"activity",return_value=highlights.np.zeros(10)), patch.object(cc_publish,"enabled",return_value=True):
            self.run_pipeline({"analyzer":"timed","clips":[{"id":1,"start":0,"end":30,"hook_text":""}]},
                              {"duration":5,"segments":[]})
        self.assertEqual(self.rendered[-1]["end"], 5)
        statuses = [j["status"] for _, j in app.queue().items()]
        self.assertNotIn("approved", statuses,
                         "a clip with no captions and no permitted hook must not be queued for public upload")

    def test_empty_captions_are_refused(self):
        queue = DirectQueue(self.root)
        queue.ready = Mock(return_value=True)
        self.video.with_suffix(".ass").write_text("Dialogue: 0,0:00:00.00,0:00:05.00,Hook,,0,0,0,,x\n")
        with patch.object(cc_publish, "enabled", return_value=True), \
                patch.object(cc_publish, "sources", return_value={"abcdefghijk": {
                    "id": "abcdefghijk", "title": "t", "channel": "c", "channel_id": "UCsource",
                    "game": "GTA 6", "license": "creativeCommon", "url": "u"}}), \
                patch.object(cc_publish, "cover", return_value="0" * 64):
            with self.assertRaisesRegex(ValueError, "captions"):
                queue.register_public(self.video, self.sha, dict(id="abcdefghijk", channel_id="UCsource",
                    game="GTA 6", license="creativeCommon", auto_cc=True, recording_sha=self.sha), {"hook_text": "h"})

    def test_cover_writes_the_thumbnail_the_upload_hashes(self):
        other = self.root / "input" / "live-zzzzzzzzzzz.mp4"
        other.write_bytes(b"x")
        from PIL import Image
        Image.new("RGB",(96,160),"blue").save(other.with_suffix(".jpg"))
        written = cc_publish.cover(other, "GTA 6")
        self.assertEqual(Path(str(other.with_suffix(".thumb.jpg"))).exists(), True)
        self.assertEqual(written, digest(other.with_suffix(".thumb.jpg")))

    def test_captions_cover_clips_that_start_during_speech(self):
        words = [{"s": s / 10, "e": s / 10 + .08, "t": "word"} for s in range(10, 900)]
        words.append({"s":44.9,"e":45.1,"t":"overlap"})
        result = app.caption_words({"segments":[{"words":words}]},45,65)
        self.assertTrue(any(w["w"]=="overlap" and w["s"]==45 for w in result))
        self.assertTrue(all(45<=w["s"]<w["e"]<=65 for w in result))

    def test_whisper_transcribes_the_chosen_clip_range(self):
        captured = {}

        class Model:
            def __init__(self, *a, **k):
                pass

            def transcribe(self, video, **kwargs):
                captured.update(kwargs)
                return iter([]), Mock(language="en", language_probability=1, duration=90)

        with patch.object(app, "has_audio", return_value=True), patch("faster_whisper.WhisperModel", Model):
            self.patched_transcribe(app.argparse.Namespace(video=str(self.video), model="tiny", output=None,
                                                     clip_start=45.0, clip_end=65.0))
        self.assertTrue(captured["clip_timestamps"] == [45.0,65.0])


class UploadRegressionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.queue = Queue(self.folder, "http://sync")
        self.video = self.folder / "clip.mp4"
        self.video.write_bytes(b"fixture")
        self.queue.register(self.video, "Title", "source")
        self.path, _ = next(self.queue.items())

    def test_approve_uses_the_title_argument(self):
        self.queue.key = self.queue.profile = "fake"
        self.queue.verify_channel = Mock()
        self.queue.approve(self.video, "private", "Chosen title")
        self.assertEqual(json.loads(self.path.read_bytes())["title"], "Chosen title")

    def test_startup_install_requires_confirmed_private_test(self):
        queue = Mock()
        queue.ready.return_value = False
        with patch.object(app, "queue", return_value=queue), \
                patch.dict(os.environ, AUTOSHORTS_STARTUP_DIR=str(self.folder)):
            with self.assertRaises(SystemExit):
                app.cmd_install(app.argparse.Namespace(uninstall=False))
            queue.ready.return_value = True
            app.cmd_install(app.argparse.Namespace(uninstall=False))
            launcher = self.folder / "autoshorts-serve.vbs"
            self.assertTrue(launcher.exists())
            app.cmd_install(app.argparse.Namespace(uninstall=True))
            self.assertFalse(launcher.exists())


class ActivityTest(unittest.TestCase):
    def test_last_frame_counts_for_motion(self):
        with patch("highlights.subprocess.check_output") as output:
            output.side_effect = [bytes(96*54*10)+bytes([255])*(96*54), bytes(80000)]
            energy = highlights.activity("video.mp4")
        self.assertEqual(len(energy), 10)
        self.assertGreater(energy[-1],0)


class AlertTest(unittest.TestCase):
    def test_second_alert_waits(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        queue = Mock()
        queue.items.side_effect = lambda: iter([(None, {"status":"review","sha":"sample"})])
        launches = []
        for _ in range(2):
            review_inbox.notify(queue, Path(tmp.name), launches.append)
        self.assertEqual(len(launches), 1)


class InboxTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        (self.folder / "youtube").mkdir()
        import tkinter as tk
        from tkinter import ttk
        queue = DirectQueue(self.folder)
        for name in ("a","b"):
            v=self.folder/(name+".mp4")
            v.write_bytes(name.encode())
            queue.register(v,name,"fixture")
        self.root=tk.Tk()
        self.root.attributes("-alpha", 0.0)
        self.addCleanup(self.root.destroy)
        with patch.object(review_inbox,"DirectQueue",return_value=queue):
            review_inbox.show_inbox(self.root)
            self.root.update()
        def children(widget):
            for w in widget.winfo_children():
                yield w
                yield from children(w)
        widgets=list(children(self.root))
        self.listing=next(w for w in widgets if isinstance(w,tk.Listbox))
        self.title=next(w for w in widgets if isinstance(w,ttk.Entry))
        self.buttons={w["text"]:w for w in widgets if isinstance(w,ttk.Button)}

    def switch(self):
        self.listing.selection_clear(0,"end")
        self.listing.selection_set(1)
        self.listing.event_generate("<<ListboxSelect>>")
        self.root.update()

    def test_playing_one_clip_then_swapping_does_not_keep_approve(self):
        approve=next(v for k,v in self.buttons.items() if k.startswith("Approve"))
        with patch.object(os,"startfile"):
            self.buttons["Play clip"].invoke()
        self.assertTrue(approve.instate(["!disabled"]))
        self.switch()
        self.assertTrue(approve.instate(["disabled"]))

    def test_title_box_follows_the_selection(self):
        self.title.insert(0,"edited")
        self.switch()
        self.assertEqual(self.title.get(),self.listing.get(1)[-1])


class ThumbnailTest(unittest.TestCase):
    def test_a_403_does_not_block_other_videos(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        queue = DirectQueue(root)
        for name in ("one", "two"):
            video = root / (name + ".mp4")
            video.write_bytes(name.encode())
            video.with_suffix(".thumb.jpg").write_bytes(b"jpg" + name.encode())
            job = dict(video=str(video), sha=name, title=name, status="confirmed", receipt=name,
                       automatic=True, privacy="public", channel_id=CHANNEL_ID,
                       thumbnail_sha=digest(video.with_suffix(".thumb.jpg")), retry_at=0)
            (root / "youtube" / (name + ".json")).write_text(json.dumps(job))
        queue._session = Mock()
        queue._session.post.return_value = response(200, {"items": [{}]})
        queue._session.get.return_value = response(data={"items": [{"id": CHANNEL_ID}]})
        queue.verify_channel = Mock()
        queue.request_thumbnail()
        self.assertFalse((root / "thumbnail-retry.json").exists())
        self.assertTrue(json.loads((root / "youtube" / "one.json").read_bytes())["thumbnail_set"])
        # A refusal only punishes the job that got it, so the next cycle reaches the next video.
        queue._session.post.return_value = response(403)
        queue.request_thumbnail()
        failed = json.loads((root / "youtube" / "two.json").read_bytes())
        self.assertEqual(failed["error"], "Thumbnail HTTP 403")
        self.assertGreater(failed["retry_at"], time.time())

    def test_a_success_is_saved(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        queue = DirectQueue(root)
        queue.key = True
        queue.profile = CHANNEL_ID
        video = root / "one.mp4"
        video.write_bytes(b"one")
        video.with_suffix(".thumb.jpg").write_bytes(b"jpgone")
        video.with_suffix(".ass").write_text(
            "Dialogue: 0,0:00:00.00,0:00:02.00,Cap,,0,0,0,,hi\n")
        job = dict(video=str(video), sha=digest(video), source="s", title="t", status="approved", automatic=True,
                   privacy="public", channel_id=CHANNEL_ID, profile=CHANNEL_ID, base=queue.base,
                   origin=dict(id="origin", game="GTA 5", channel_id=CHANNEL_ID, recording_sha="s",
                               license="creativeCommon"),
                   thumbnail_sha=digest(video.with_suffix(".thumb.jpg")))
        path = root / "youtube" / "x.json"
        path.write_text(json.dumps(job))
        queue._session = Mock()
        queue._session.get.side_effect = lambda url, **kw: (
            response(data={"items": [{"id": "vid", "snippet": {"channelId": CHANNEL_ID},
                                      "status": {"privacyStatus": "public", "uploadStatus": "processed"}}]})
            if url.endswith("/videos") else response(data={"items": [{"id": CHANNEL_ID}]}))
        queue._session.post.side_effect = [response(headers={"Location": "https://www.googleapis.com/upload?x"}),
                                           response(200, {"items": [{}]})]
        queue._session.put.return_value = response(201, {"id": "vid"})
        queue.verify_channel = Mock()
        queue.ready = Mock(return_value=True)
        with patch.object(cc_publish, "enabled", return_value=True), \
                patch.object(cc_publish, "sources", return_value={"origin": {
                    "channel_id": CHANNEL_ID, "recording_sha": "s"}}):
            queue.flush()
        self.assertTrue(json.loads(path.read_bytes()).get("thumbnail_set"))


class ThumbnailServiceTest(unittest.TestCase):
    """The monitor retries thumbnails without a paid Upload-Post key."""

    def test_monitor_retries_thumbnails_without_upload_post(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        video = root / "one.mp4"
        video.write_bytes(b"one")
        video.with_suffix(".thumb.jpg").write_bytes(b"jpgone")
        routed = []
        (root / "google-token.json").write_text("{}")
        with patch.object(DirectQueue, "request_thumbnail", lambda self: routed.append(self)), \
                patch.object(app, "queue", return_value=DirectQueue(root)), \
                patch.object(app, "INPUT_FOLDER", root / "input"):
            (root / "input").mkdir()
            app.monitor_once()
        self.assertEqual(len(routed), 1)


if __name__ == "__main__":
    unittest.main()
