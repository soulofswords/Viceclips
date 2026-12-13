import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import autoshorts as app


class CaptionTests(unittest.TestCase):
    def refine(self, confidence):
        part = Mock(no_speech_prob=.03, avg_logprob=-.25, compression_ratio=1.1,
                    words=[Mock(start=s, end=e, word=t, probability=confidence)
                           for s,e,t in [(1.5,2,"This"), (2,2.5,"is"), (2.5,3,"off"), (3,3.3,"-limits.")]])
        clip = dict(id=1, start=60, end=80, hook_text="Outside the clip")
        with tempfile.TemporaryDirectory() as folder, patch.object(app, "ffprobe_duration", return_value=90), \
                patch.object(app, "run_ffmpeg") as ff, patch("faster_whisper.WhisperModel") as model:
            model.return_value.transcribe.return_value = (iter([part]), Mock(language="en"))
            result = app.refine_captions(Path("stream.mp4"), clip, {}, dict(game="GTA 5", channel="Test"), Path(folder))
            self.assertEqual(ff.call_args.args[0][:4], ["-ss","60.00","-t","20.00"])
            return result, clip

    def test_clip_relative_times_and_hook(self):
        result, clip = self.refine(.9)
        self.assertEqual(clip["hook_text"], "This is off-limits.")
        words = app.caption_words(result, 60, 80)
        self.assertEqual(words[0]["s"], 61.5)
        self.assertEqual(words[-1], dict(s=62.5, e=63.3, w="off-limits."))

    def test_uncertain_speech_stays_empty(self):
        result, clip = self.refine(.15)
        self.assertEqual(result["segments"], [])
        self.assertNotIn("Outside", clip["hook_text"])
