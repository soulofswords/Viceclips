"""Explicit per-file YouTube consent and durable Upload-Post receipts."""
import hashlib
import json
import os
from pathlib import Path
import uuid
from urllib.parse import quote

import requests
from filelock import FileLock

# Verified destination for @ViceClips-b1h. Handles can change.
CHANNEL_ID = "UCBeHuXfDGtOYHPRNytB5WBw"


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8")
    tmp.replace(path)


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


class Queue:
    missing_message = "Set UPLOAD_POST_API_KEY and UPLOAD_POST_PROFILE first"
    def __init__(self, state, base):
        self.root = state / "youtube"
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = FileLock(str(self.root / "queue.lock"), timeout=10)
        self.base = base
        self.profile = os.getenv("UPLOAD_POST_PROFILE", "").strip()
        self.key = os.getenv("UPLOAD_POST_API_KEY", "").strip()

    def items(self):
        for path in sorted(self.root.glob("*.json")):
            yield path, json.loads(path.read_bytes())

    def ready(self):
        return bool(self.key and self.profile and any(
            j.get("channel_id") == CHANNEL_ID and
            j["status"] == "confirmed" and j["privacy"] == "private" and
            j["profile"] == self.profile and j["base"] == self.base and j.get("receipt")
            for _, j in self.items()))

    def verify_channel(self):
        response = requests.get(self.base + "/uploadposts/users/" + quote(self.profile, safe=""),
                                headers={"Authorization": "Apikey " + self.key},
                                timeout=15, allow_redirects=False)
        response.raise_for_status()
        body = response.json()
        profile = body.get("profile") if isinstance(body, dict) else None
        if not isinstance(profile, dict) or body.get("success") is not True or profile.get("username") != self.profile:
            raise ValueError("Upload-Post profile could not be verified")
        accounts = profile.get("social_accounts")
        youtube = accounts.get("youtube") if isinstance(accounts, dict) else None
        if not isinstance(youtube, dict) or youtube.get("username") != CHANNEL_ID:
            raise ValueError("Upload blocked. Connect @ViceClips-b1h to the selected Upload-Post profile.")

    def register(self, video, title, source, **details):
        sha = digest(video)
        with self.lock:
            path = self.root / (sha + ".json")
            if not path.exists():
                write_json(path, dict(video=str(video.resolve()), sha=sha, source=source,
                                      title=title[:100], status="review", **details))

    def approve(self, video, privacy, title=None, expected_sha=None):
        if not (self.key and self.profile):
            raise ValueError(self.missing_message)
        if privacy not in ("private", "public") or privacy == "public" and not self.ready():
            raise ValueError("A confirmed private YouTube test is required first")
        with self.lock:
            actual = digest(video)
            if expected_sha is not None and actual != expected_sha:
                raise ValueError("The clip changed after preview. Review it again.")
            path = self.root / (actual + ".json")
            if not path.exists():
                raise ValueError("Review the current generated file before approval")
            j = json.loads(path.read_bytes())
            if j["status"] != "review" or Path(j["video"]) != video.resolve():
                raise ValueError("File is not awaiting review")
            name = (title or j["title"]).strip()
            if not name or len(name) > 100 or any(x in name for x in "<>"):
                raise ValueError("Supply a YouTube title of 1–100 characters without angle brackets")
            self.verify_channel()
            j.update(status="approved", title=name, privacy=privacy, profile=self.profile, channel_id=CHANNEL_ID,
                     base=self.base, request_id=str(uuid.uuid4()))
            write_json(path, j)

    def flush(self):
        if not self.profile or not self.key:
            return
        with self.lock:
            for path, j in self.items():
                if j["status"] not in ("approved", "pending") or j["profile"] != self.profile or j["base"] != self.base:
                    continue
                try:
                    self.send(path, j)
                except (requests.RequestException, ValueError, OSError) as exc:
                    print("Upload unresolved", j["request_id"], type(exc).__name__, flush=True)

    def send(self, path, j):
        headers = {"Authorization": "Apikey " + self.key}
        rid = j["request_id"]
        if j["status"] == "approved":
            if j.get("channel_id") != CHANNEL_ID:
                raise ValueError("Approval does not match ViceClips")
            if j["privacy"] == "public" and not self.ready():
                return
            # Snapshot the bytes so an edit between approval and sending cannot replace the clip.
            content = Path(j["video"]).read_bytes()
            if hashlib.sha256(content).hexdigest() != j["sha"]:
                j["status"] = "changed"
                write_json(path, j)
                return
            self.verify_channel()
            j["status"] = "pending"
            write_json(path, j)
            res = requests.post(self.base + "/upload", headers={**headers, "Idempotency-Key": rid},
                data={"user": self.profile, "platform[]": "youtube", "title": j["title"],
                      "privacyStatus": j["privacy"], "async_upload": "true", "request_id": rid},
                files={"video": ("clip.mp4", content, "video/mp4")}, timeout=(10, 180), allow_redirects=False)
        else:
            res = requests.get(self.base + "/uploadposts/status", headers=headers,
                               params={"request_id": rid}, timeout=20, allow_redirects=False)
        if res.status_code in (400, 401, 403, 413, 422):
            j.update(status="failed", error=f"HTTP {res.status_code}")
            write_json(path, j)
            return
        res.raise_for_status()
        body = res.json()
        if not isinstance(body, dict) or body.get("request_id", rid) != rid:
            raise ValueError("Unexpected receipt")
        results = body.get("results") or {}
        yt = results.get("youtube") or {} if isinstance(results, dict) else {}
        receipt = yt.get("video_id") or yt.get("url") or yt.get("post_id")
        if body.get("status") in ("failed", "rejected", "expired", "withdrawn") or yt.get("status") == "failed":
            j["status"] = "failed"
        elif yt.get("success") is True and receipt and body.get("success") is not False:
            j.update(status="confirmed", receipt=receipt)
        elif body.get("status") == "completed" or body.get("success") is False:
            j["status"] = "unverified"
        write_json(path, j)
        print(j["status"], rid, j.get("receipt", ""), flush=True)
