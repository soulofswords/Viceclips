import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from direct_youtube import DirectQueue, CHANNEL_ID, API, UPLOAD, protect


def response(code=200, data=None, headers=None):
    return Mock(status_code=code, headers=headers or {}, json=Mock(return_value={} if data is None else data))


class DirectTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.v = root / "sample.mp4"
        self.v.write_bytes(b"video")
        self.q = DirectQueue(root)
        self.q.key = True
        self.api = self.q._session = Mock()
        self.q.register(self.v, "test", "fixture")
        self.channel = CHANNEL_ID
        self.visibility = "private"
        self.processing = "processed"
        self.api.get.side_effect = self.get
        self.url = UPLOAD + "?upload_id=fixture"
        self.api.post.return_value = response(headers={"Location":self.url})
        self.api.put.return_value = response(201, {"id":"test"})

    def get(self, url, **kw):
        if url == API + "/channels":
            return response(data={"items":[{"id":self.channel}]})
        self.assertEqual(url, API + "/videos")
        return response(data={"items":[{"id":"test","snippet":{"channelId":self.channel},
            "status":{"privacyStatus":self.visibility,"uploadStatus":self.processing}}]})

    def test_private(self):
        with self.assertRaises(ValueError):
            self.q.approve(self.v,"public")
        self.q.approve(self.v,"private")
        self.processing = "uploaded"
        self.q.flush()
        self.assertFalse(self.q.ready())
        self.processing = "processed"
        self.q.flush()
        self.assertTrue(self.q.ready())
        self.api.put.assert_called_once()
        self.assertEqual(self.api.put.call_args.kwargs["data"],b"video")
        self.assertEqual(self.api.post.call_args.kwargs["json"]["status"]["privacyStatus"],"private")
        self.v.write_bytes(b"second")
        self.q.register(self.v, "approved", "fixture2")
        self.q.approve(self.v,"public")
        self.visibility = "public"
        self.q.flush()
        self.assertEqual(self.api.post.call_args.kwargs["json"]["status"]["privacyStatus"],"public")

    def test_wrong_channel(self):
        self.q.approve(self.v,"private")
        self.channel = "other"
        self.q.flush()
        self.api.post.assert_not_called()

    def test_wrong_visibility(self):
        self.q.approve(self.v,"private")
        self.visibility = "public"
        self.q.flush()
        self.assertFalse(self.q.ready())

    def test_resume(self):
        self.q.approve(self.v,"private")
        self.api.put.side_effect = [response(503), response(308,headers={"Range":"bytes=0-1"}),response(201,{"id":"test"})]
        self.q.flush()
        self.q.flush()
        self.assertTrue(self.q.ready())
        self.api.post.assert_called_once()
        self.assertEqual(self.api.put.call_args.kwargs["data"],b"deo")
        self.assertEqual(self.api.put.call_args.kwargs["headers"]["Content-Range"],"bytes 2-4/5")

    def test_changed_file(self):
        self.q.approve(self.v,"private")
        self.v.write_bytes(b"changed")
        self.q.flush()
        self.api.put.assert_not_called()
