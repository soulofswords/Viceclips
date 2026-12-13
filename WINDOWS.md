# AutoShorts on Windows

The YouTube destination is [ViceClips](https://www.youtube.com/@ViceClips-b1h) (`UCBeHuXfDGtOYHPRNytB5WBw`). YouTube uses the Google Data API directly. No Upload-Post subscription or credentials are needed. The uploader checks the linked channel ID at approval and again before sending.

Run commands from the repository root in PowerShell. Python 3.11+ is required. Keep the existing virtual environment, FFmpeg, FFprobe, Ollama and PeakCut available. The monitor uses local analysis by default and leaves the original videos untouched. A configured Gemini key is used by standalone analyze. Set MONITOR_USE_GEMINI=1 only if you want the monitor to send source videos to Gemini.

## Creative Commons automatic publishing

AUTO_PUBLIC_CC=1 enables public posting for newly discovered GTA 5 and GTA 6 streams. The monitor checks YouTube's Creative Commons metadata when discovering each live source and before uploading. It binds the recording to its source by SHA-256, ranks moments, and publishes one highlight per eligible stream. It keeps speech captions in the source language. Automatic publication requires speech captions. The first pass uses WHISPER_MODEL for selection. For automatic posts, CAPTION_MODEL (default medium) transcribes the selected audio again with the same cut and loudness settings as the renderer. Times in clip_1_captions.json are relative to the original recording. Uncertain segments may be omitted. A cut without retained speech stays local. A hook alone does not qualify. Each description includes the source, credit, license and edits.

The monitor checks YouTube processing, visibility and channel. If YouTube denies custom thumbnails, it waits an hour before trying again. It reuses the video ID. Review state/serve.log or run the review command for status.

If you verify the channel, confirm and retry thumbnails on every confirmed upload:

```powershell
& $python thumb_status.py --status   # local receipts only, no requests
& $python thumb_status.py            # retry now, skipping the hourly gate
```

The retry command checks each video on ViceClips and submits only its saved thumbnail. Use --video VIDEO_ID to target one video. Check the channel’s intermediate features in Studio after a permission error. To pause automatic public uploads set AUTO_PUBLIC_CC=0 in .env and restart the service. Set LIVE_SLOTS=0 to also pause discovery.

## Manual review for local files and older clips

Place videos in input, then run these commands for one pass.

```powershell
$python = '.\venv\Scripts\python.exe'
& $python autoshorts.py monitor --once
& $python autoshorts.py review
```

Watch each final MP4 and check its hook, language, timing and captions. The monitor renders at most three highlights per input. If there is no speech, it prepares up to 30 seconds from the start for manual review. The output folder uses a source fingerprint. Replacing a source with new content creates a new set of candidates.

Enable YouTube Data API v3 in your Google project. Keep the desktop OAuth client in state/google-client.json and run .\venv\Scripts\python.exe direct_youtube.py to authorize ViceClips. The saved token is encrypted for the current Windows user. Restart the monitor after configuration changes. Use one approved file per command. The first upload must be private. Each approval authorizes an immediate upload of that exact file to ViceClips. Use a different approved file for later public uploads.

```powershell
& $python autoshorts.py approve 'PATH_FROM_REVIEW' --privacy private
& $python autoshorts.py uploads
```

The uploads command polls pending requests. The running monitor also does this every cycle. Check the returned video in YouTube Studio and verify visibility before installing autostart. A queued request is not proof of publication. For a failed, unverified or persistently pending request, check YouTube Studio for the video before considering another upload. The queue never blindly resends a pending request.

For another approved clip, use its path from review. Supply the title you want viewers to see.

```powershell
& $python autoshorts.py approve 'PATH_FROM_REVIEW' --privacy public --title 'Approved video title'
```

## Background operation

After successful end-to-end verification, install registers a per-user launcher for the next Windows sign-in. It does not start a second monitor immediately. Use install --uninstall to remove the launcher. The log is state\serve.log. The queue is in state\youtube. Preserve it to retain upload history.

The installed background service watches local input and searches YouTube for GTA 5 and GTA 6. It samples one new stream per game for 90 seconds when available, using a five-minute search cooldown. It skips previously captured streams. LIVE_SLOTS=2 enables both searches. Set LIVE_SLOTS=0 and restart serve to pause discovery. LIVE_SECONDS sets sample length. Recording pauses below 5 GiB free. Manual mode also pauses at 12 waiting clips. Existing files are retained. The manual monitor command still defaults to local files only.

Clips awaiting manual review trigger a 25-second desktop pop-up and system sound. Open ViceClips Review from the desktop if you miss it. Play the clip, review the source and your permission to reuse it, and edit the title if needed. Approve & publish asks for a final confirmation before a public upload. Reject removes a clip from the inbox without deleting the file. Closing the window leaves clips waiting. No action on a notification publishes anything.

Recording also has a 512 MiB output cap and a wall-clock timeout. Failed recordings become eligible for retry after five minutes. Previously queued and manually supplied clips still require approval.

Use render_clipper.py VIDEO --clip-id 1 --hook 'Edited hook' to make another review version. The Hindi variant render_hindi_clipper.py attempts Urdu-to-Devanagari transliteration and keeps the original text if word counts disagree.

## Checks

Run .\venv\Scripts\python.exe -B -m unittest test_pipeline test_direct_youtube test_live_review -v. For the two media tests set AUDIT_RENDER_DIR to an output directory containing at least two generated auto-* folders with distinct final files, including a clip longer than four seconds. The network receiver in these tests uses loopback and dummy credentials.

## YouTube feedback for automatic public Shorts

The background service reads public statistics hourly using the existing YouTube connection. Open state/shorts-performance.md for the current ranking. It covers confirmed automatic uploads from the last 28 days, verified against the destination channel. No Upload-Post or Gemini credentials are needed for this step.

The first sample within 90 minutes after 4, 12, 24 and 72 hours is saved per Short. The latest checkpoint with at least five observations is used. Until then, at least four posts aged 4–10 hours can provide a provisional comparison. A breakout needs at least 100 views and three times the median. Each trait needs at least three comparison posts. Likes and comments adjust the strength of each signal. Feedback is capped at 0.6 ranking points and expires after 48 hours without a refresh.

The monitor compares alternate lead-ins and lengths for speech highlights. See ranked.json for candidates and selected.json for the final pick after transcription. The final hook must still match the cut or use the channel fallback. The monitor does not repost winners. Counts alone cannot measure retention, infer causality or guarantee reach.
