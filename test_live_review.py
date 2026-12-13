import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

import autoshorts as a
from review_inbox import notify, reject
from youtube_queue import Queue


class LiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.q = Queue(self.root, "test")
        override = patch.multiple(a, STATE_FOLDER=self.root, FETCHED_FILE=self.root/"fetched.json",
                INPUT_FOLDER=self.root/"input", LIVE_JOBS={}, LIVE_POOL=Mock(),queue=lambda:self.q)
        override.start()
        self.addCleanup(override.stop)

    @patch("cc_publish.enabled",return_value=False)
    def test_both_games_and_cooldown(self, _):
        def search(game):
            return [{"title":"Other", "id":"X"*11},
                    {"title":game+" LIVE","id":game[-1]*11}]
        with patch.object(a,"search_live",side_effect=search) as fn:
            a.poll_live(2)
            self.assertEqual(set(a.LIVE_JOBS),{"5"*11,"6"*11})
            a.LIVE_JOBS.clear()
            a.poll_live(2)
            self.assertEqual(fn.call_count,2)

    def test_alert_once_then_reject(self):
        v=self.root/"clip.mp4"
        v.write_bytes(b"sample")
        self.q.register(v,"title","source")
        alerts=[]
        notify(self.q,self.root,alerts.append)
        notify(self.q,self.root,alerts.append)
        path,job=next(self.q.items())
        reject(self.q,path,job["sha"])
        notify(self.q,self.root,alerts.append)
        self.assertEqual(alerts,[1])
        self.assertEqual(json.loads(path.read_bytes())["status"],"rejected")

    def test_preview_binding(self):
        v=self.root/"clip.mp4"
        v.write_bytes(b"sample")
        self.q.register(v,"title","source")
        self.q.key=self.q.profile="fake"
        with self.assertRaisesRegex(ValueError,"changed after preview"):
            self.q.approve(v,"private",expected_sha="different")

    def test_startup_service(self):
        import sys
        with patch.object(a,"SERVE_LOG",self.root/"service.log"), patch.object(a,"run_loop") as loop:
            args=a.build_parser().parse_args(["serve","--max-live","2"])
            old=sys.stdout,sys.stderr
            try:
                args.func(args)
                loop.assert_called_once_with(30,2)
            finally:
                if sys.stdout is not old[0]:
                    sys.stdout.close()
                sys.stdout,sys.stderr=old
