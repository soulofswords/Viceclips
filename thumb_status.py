"""Inspect automatic thumbnail receipts or retry existing videos without re-uploading."""
import argparse
import sys
from pathlib import Path
from direct_youtube import API, CHANNEL_ID, DirectQueue


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--status", action="store_true", help="Read saved results only")
    parser.add_argument("--video", action="append", help="Only this video ID. Repeat for multiple videos.")
    args = parser.parse_args()
    q = DirectQueue(Path(__file__).resolve().parent / "state")
    targets = set(args.video or [])
    with q.lock:
        jobs = [(p, j) for p, j in q.items() if j.get("automatic") and j.get("receipt")
                and j.get("channel_id") == CHANNEL_ID and j.get("status") == "confirmed"
                and (not targets or j["receipt"] in targets)]
        missing = targets - {j["receipt"] for _, j in jobs}
        if missing:
            sys.exit("No confirmed ViceClips receipt for " + ", ".join(sorted(missing)))
        if args.status:
            for _, j in jobs:
                print(j["receipt"], "set" if j.get("thumbnail_set") else j.get("error", "pending"))
            return
        if not q.key:
            sys.exit(DirectQueue.missing_message)
        q.verify_channel()
        failed = False
        for path, j in jobs:
            if j.get("thumbnail_set"):
                print(j["receipt"], "already set")
                continue
            try:
                r = q.session.get(API + "/videos", params={"id":j["receipt"],"part":"snippet"},timeout=20)
                r.raise_for_status()
                if [v["snippet"]["channelId"] for v in r.json()["items"]] != [CHANNEL_ID]:
                    raise ValueError("Wrong channel")
                ok = q.apply_thumbnail(path, j)
                print(j["receipt"], "set" if ok else j.get("error","not set"))
                failed |= not ok
            except Exception as exc:
                print(j["receipt"], type(exc).__name__)
                failed = True
        if failed:
            sys.exit(1)


if __name__ == "__main__":
    main()
