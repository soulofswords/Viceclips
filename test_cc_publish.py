import os
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
from PIL import Image
import cc_publish
from direct_youtube import DirectQueue, CHANNEL_ID, API, UPLOAD
from test_direct_youtube import response


class AutoTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        settings = patch.dict(os.environ, AUTO_PUBLIC_CC="1")
        settings.start()
        self.addCleanup(settings.stop)
        root=Path(folder.name)
        self.q = DirectQueue(root)
        self.q.key=True
        self.q.ready=Mock(return_value=True)
        self.v=root/"clip.mp4"
        self.v.write_bytes(b"fixture")
        self.v.with_suffix(".ass").write_text("Dialogue: 1,Cap,Test")
        Image.new("RGB",(1080,1920),"green").save(self.v.with_suffix(".jpg"))
        Image.new("RGB",(1080,1920),"green").save(self.v.with_suffix(".thumb.jpg"))
        self.item={"id":"abcdefghijk","snippet":{"title":"GTA VI LIVE","categoryId":"20","channelId":"source",
                   "channelTitle":"Creator","liveBroadcastContent":"live"},
                   "status":{"privacyStatus":"public","license":"creativeCommon"}}
        self.session=self.q._session=Mock()
        self.session.get.side_effect=self.get
        self.session.put.return_value=response(201,{"id":"posted"})
        self.session.post.side_effect=[response(headers={"Location":UPLOAD+"?id=fixture"}),response(data={"items":[{}]})]
        self.origin=dict(cc_publish.sources(self.session,["abcdefghijk"],"GTA 6")["abcdefghijk"],auto_cc=True,recording_sha="original")

    def get(self,url,params,**kwargs):
        if url==API+"/channels":
            return response(data={"items":[{"id":CHANNEL_ID}]})
        if params["id"]=="posted":
            return response(data={"items":[{"id":"posted","snippet":{"channelId":CHANNEL_ID},
                           "status":{"privacyStatus":"public","uploadStatus":"processed"}}]})
        return response(data={"items":[self.item]})

    def submit(self):
        self.q.register_public(self.v,"original",self.origin,{"hook_text":"Truck chase"})
        self.q.flush()
        return next(self.q.items())[1]

    def test_auto(self):
        job=self.submit()
        self.assertEqual(job["status"],"confirmed")
        self.assertTrue(job["thumbnail_set"])
        self.assertIn("Creator",job["description"])
        self.assertIn("abcdefghijk",job["description"])
        self.assertEqual(self.session.post.call_args_list[0].kwargs["json"]["status"]["privacyStatus"],"public")
        self.assertEqual(self.session.post.call_args.kwargs["params"]["videoId"],"posted")
        self.submit()
        self.session.put.assert_called_once()

    def test_license_revoked(self):
        self.item["status"]["license"]="youtube"
        self.assertEqual(self.submit()["status"],"blocked")
        self.session.post.assert_not_called()

    def test_missing_captions(self):
        self.v.with_suffix(".ass").write_text("")
        with self.assertRaises(ValueError):
            self.submit()

    def test_thumbnail_failure(self):
        self.session.post.side_effect=[response(headers={"Location":UPLOAD+"?id=fixture"}),response(403)]
        job=self.submit()
        self.assertEqual(job["receipt"],"posted")
        self.assertEqual(job["status"],"confirmed")
        self.assertEqual(job["error"],"Thumbnail HTTP 403")
        self.q.flush()
        self.session.post.side_effect=[response(data={"items":[{}]})]
        with patch("direct_youtube.time.time",return_value=job["retry_at"]+10):
            self.q.flush()
        self.assertTrue(next(self.q.items())[1]["thumbnail_set"])
        self.session.put.assert_called_once()

    def test_not_live(self):
        self.item["snippet"]["liveBroadcastContent"]="none"
        self.assertFalse(cc_publish.sources(self.session,["abcdefghijk"],"GTA 6"))


if __name__=="__main__":
    unittest.main()
