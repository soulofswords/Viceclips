import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import highlights
import shorts_feedback as f


class FeedbackTest(unittest.TestCase):
    def test_early_counts_are_not_compared_with_mature_counts(self):
        rows = []
        for i in range(6):
            rows.append(dict(id=str(i), latest=dict(hours=20,views=10000),
                             samples={"12":dict(views=500 if i==0 else 10)},
                             features=dict(question=int(i==0), compact=1)))
        a=f.learn(rows)
        self.assertEqual(a["winners"],["0"])
        self.assertGreater(a["weights"]["question"],0)
        self.assertNotIn("compact",a["weights"])
        self.assertEqual(f.learn(rows[:2])["weights"],{})
        self.assertEqual(f.bonus({"x":1},{"x":100}),.6)

    def test_only_channel_public_confirmed_and_first_sample(self):
        now=1800000000
        q=Mock()
        job=dict(status="confirmed",privacy="public",channel_id=f.CHANNEL_ID,automatic=True,created=now-15000)
        q.items.return_value=[(None,dict(job,receipt="ok")),(None,dict(job,receipt="wrong")),
                              (None,dict(job,receipt="private",privacy="private"))]
        date=datetime.fromtimestamp(now-4*f.HOUR,timezone.utc).isoformat()
        item=dict(id="ok",snippet=dict(channelId=f.CHANNEL_ID,publishedAt=date,title="Hello?"),
                  statistics=dict(viewCount="30"),status=dict(privacyStatus="public"))
        wrong=dict(item,id="wrong",snippet=dict(item["snippet"],channelId="other"))
        q.session.get.return_value.json.return_value={"items":[item,wrong]}
        with tempfile.TemporaryDirectory() as tmp:
            state=Path(tmp)
            f.refresh(q,state,now)
            f.refresh(q,state,now+100)
            self.assertEqual(q.session.get.call_count,1)
            self.assertNotIn("private",q.session.get.call_args.kwargs["params"]["id"])
            item["statistics"]["viewCount"]="50"
            f.refresh(q,state,now+3601)
            data=f.load(state)["videos"]
            self.assertEqual(list(data),["ok"])
            self.assertEqual(data["ok"]["samples"]["4"]["views"],30)
            self.assertEqual(data["ok"]["latest"]["views"],50)

    def test_learning_changes_the_winning_cut(self):
        c=dict(id=1,start=0,end=20,hook_text="Why?")
        with patch.object(highlights,"activity",return_value=highlights.np.zeros(180)):
            picks=highlights.rank(None,[c],"local",90,transcript={"segments":[{"words":[]}]},
                                  weights={"compact":-.2})
        self.assertGreater(len(picks),1)
        self.assertGreater(picks[0]["end"]-picks[0]["start"],23)
        self.assertTrue(all(0<=r["start"]<r["end"]<=90 for r in picks))
