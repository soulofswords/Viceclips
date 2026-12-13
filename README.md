# Viceclips

A Windows pipeline that turns GTA 5 and GTA 6 livestream highlights into vertical YouTube Shorts for [ViceClips](https://www.youtube.com/@ViceClips-b1h).

## How it works

1. Discover live streams and check YouTube Creative Commons metadata. Local footage can also enter the review queue.
2. Transcribe with faster-whisper and propose highlights using local analysis. Compare alternate cuts using motion, audio and prior channel performance.
3. Transcribe the selected automatic cut again, then render 1080 × 1920 video with timed captions and a headline using PeakCut.
4. Publish directly through the YouTube Data API with attribution, a description and a thumbnail request. The uploader checks the destination channel, video identity and visibility.
5. Track public views, likes and comments hourly. The [Windows guide](WINDOWS.md) explains how the monitor uses these signals and how to read the local performance report.

## Windows setup

Use Python 3.12, FFmpeg and FFprobe on PATH, Ollama with a local text model, and a separate PeakCut installation containing `studio/render.py`. PeakCut, model weights, media, OAuth credentials and upload history are excluded from this repository.

~~~powershell
py -3.12 -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
New-Item -ItemType Directory -Force input, output, state
.\venv\Scripts\python.exe autoshorts.py --help
~~~

Set PEAKCUT_HOME in .env. Automatic public posting defaults to off. The uploader is pinned to the ViceClips channel ID. Follow [Windows setup and verification](WINDOWS.md) to authorize YouTube and verify a private test upload before enabling background publishing. Check reuse rights for each source, including music and third-party content.

## Tests

~~~powershell
.\venv\Scripts\python.exe -B -m unittest test_shorts_feedback test_quiet_service test_caption_cut test_pipeline test_direct_youtube test_live_review test_cc_publish test_regressions
~~~

Some tests require local rendered fixtures. See [Checks](WINDOWS.md#checks).

## Credits

Adapted from [Upload-Post/skill-autoshorts](https://github.com/Upload-Post/skill-autoshorts). The [original README](UPSTREAM.md) and [skill instructions](SKILL.md) describe the earlier workflow. The Windows monitor uses direct YouTube authorization. Upload-Post is optional for the legacy commands.
