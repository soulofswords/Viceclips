"""Render one previously analyzed highlight, or all highlights for a new input."""
import argparse
import json
from pathlib import Path

import autoshorts as app


def main(transform=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video", type=Path)
    parser.add_argument("--clip-id", type=int)
    parser.add_argument("--hook")
    parser.add_argument("--analysis", type=Path, help="Directory containing clips.json and transcript.json")
    args = parser.parse_args()
    src = args.video.resolve(strict=True)
    sha = app.sha256_of(src)
    folder = args.analysis or app.OUTPUT_FOLDER / ("auto-" + sha[:20])
    if not (folder / "clips.json").exists():
        if args.analysis:
            parser.error("Missing clips.json in the selected directory")
        app.process_video(src, sha)
        if not transform and args.clip_id is None and not args.hook:
            return
    data = json.loads((folder / "transcript.json").read_bytes())
    if data.get("video") and data["video"] != src.name:
        parser.error("The transcript belongs to another video")
    choices = json.loads((folder / "clips.json").read_bytes())["clips"]
    selected = [c for c in choices if args.clip_id is None or c["id"] == args.clip_id]
    if not selected:
        parser.error("No matching clip")
    out = folder / ("hindi" if transform else "manual")
    out.mkdir(parents=True, exist_ok=True)
    for clip in selected:
        if args.hook:
            clip["hook_text"] = args.hook
        if transform:
            transform(data, clip)
        final = app.render_highlight(src, out, clip, data)
        app.queue().register(final, clip.get("hook_text") or src.stem, sha)
        print(final)


if __name__ == "__main__":
    main()
