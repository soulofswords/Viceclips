"""YouTube Data API v3 for ViceClips. OAuth credentials stay on this Windows account."""
import hashlib
import json
import re
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import requests
import win32crypt
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

import cc_publish
from youtube_queue import CHANNEL_ID, Queue, digest, write_json

API = "https://www.googleapis.com/youtube/v3"
UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos"
SCOPES = ["https://www.googleapis.com/auth/youtube." + x for x in ("upload", "readonly")]


def protect(data):
    return win32crypt.CryptProtectData(data.encode(), "AutoShorts", None, None, None, 0).hex()


def reveal(data):
    return win32crypt.CryptUnprotectData(bytes.fromhex(data), None, None, None, 0)[1].decode()


def check_channel(session):
    response = session.get(API + "/channels", params={"part": "id", "mine": "true"},
                           timeout=20, allow_redirects=False)
    if response.status_code != 200:
        err = response.json().get("error", {})
        reason = [x.get("reason") for x in err.get("errors", []) + err.get("details", []) if x.get("reason")]
        raise ValueError(f"Google returned HTTP {response.status_code}. {reason}")
    if [item.get("id") for item in response.json().get("items", [])] != [CHANNEL_ID]:
        raise ValueError("Select the ViceClips channel @ViceClips-b1h in Google sign-in.")


def credentials(path):
    info = json.loads(reveal(json.loads(path.read_bytes())["encrypted"]))
    return Credentials.from_authorized_user_info(info, SCOPES)


def connect(state):
    pending = state / "google-pending.json"
    target = state / "google-token.json"
    if pending.exists():
        try:
            with AuthorizedSession(credentials(pending)) as session:
                check_channel(session)
        except ValueError as exc:
            if "SERVICE_DISABLED" in str(exc) or "accessNotConfigured" in str(exc):
                raise
            pending.unlink()
        else:
            pending.replace(target)
            print("Connected to ViceClips", CHANNEL_ID)
            return
    config = json.loads((state / "google-client.json").read_bytes())
    app = config["installed"]
    if (app["auth_uri"] != "https://accounts.google.com/o/oauth2/auth" or
            app["token_uri"] != "https://oauth2.googleapis.com/token"):
        raise ValueError("Unexpected Google OAuth endpoints")
    flow = InstalledAppFlow.from_client_config(config, SCOPES, autogenerate_code_verifier=True)
    creds = flow.run_local_server(host="127.0.0.1", port=0, timeout_seconds=600,
        authorization_prompt_message=None, prompt="select_account consent", access_type="offline",
        success_message="Return to AutoShorts to check the selected channel. You can close this tab.")
    if not creds.refresh_token:
        raise ValueError("Missing offline access")
    write_json(pending, {"encrypted": protect(creds.to_json())})
    try:
        with AuthorizedSession(creds) as session:
            check_channel(session)
    except ValueError as exc:
        if "SERVICE_DISABLED" not in str(exc) and "accessNotConfigured" not in str(exc):
            pending.unlink()
        raise
    pending.replace(target)
    print("Connected to ViceClips", CHANNEL_ID)


def captioned(path):
    """True when the rendered caption file carries at least one on-screen caption line."""
    return any(line.startswith("Dialogue:") and ",Cap," in line
               for line in path.read_text(encoding="utf8").splitlines())


class DirectQueue(Queue):
    missing_message = "Run direct_youtube.py to connect ViceClips."

    def __init__(self, state):
        super().__init__(state, API)
        self.token = state / "google-token.json"
        self.key = self.token.exists()
        self.profile = CHANNEL_ID
        self._session = None

    @property
    def session(self):
        if self._session is None:
            self._session = AuthorizedSession(credentials(self.token))
        return self._session

    def verify_channel(self):
        try:
            check_channel(self.session)
        except GoogleAuthError:
            raise ValueError(self.missing_message) from None

    def register_public(self, video, source, origin, clip):
        if (not cc_publish.enabled() or origin.get("license") != "creativeCommon" or
                origin.get("recording_sha") != source or not origin.get("auto_cc") or
                not self.ready()):
            raise ValueError("Missing source verification or private upload test")
        if not captioned(video.with_suffix(".ass")):
            raise ValueError("Missing captions")
        sha = digest(video)
        title, description = cc_publish.metadata(origin, clip["hook_text"])
        with self.lock:
            path = self.root / (sha + ".json")
            if path.exists() or any(j.get("automatic") and j["origin"]["id"] == origin["id"]
                                    for _, j in self.items()):
                return
            thumb = cc_publish.cover(video, origin["game"])
            write_json(path, dict(video=str(video.resolve()), sha=sha, source=source, automatic=True,
                       origin=origin, title=title, description=description, thumbnail_sha=thumb,
                       features=clip.get("features", {}),
                       channel_id=CHANNEL_ID, privacy="public", status="approved", profile=self.profile,
                       base=self.base, request_id=str(uuid.uuid4()), created=time.time()))

    def apply_thumbnail(self, path, j):
        image = Path(j["video"]).with_suffix(".thumb.jpg").read_bytes()
        if hashlib.sha256(image).hexdigest() != j["thumbnail_sha"]:
            j.update(error="Thumbnail changed", retry_at=time.time()+3600)
            write_json(path, j)
            return False
        response = self.session.post("https://youtube.googleapis.com/upload/youtube/v3/thumbnails/set",
            params={"videoId":j["receipt"], "uploadType":"media"}, data=image,
            headers={"Content-Type":"image/jpeg"}, timeout=45, allow_redirects=False)
        if response.status_code == 200 and response.json().get("items"):
            j.update(thumbnail_set=True)
            j.pop("retry_at", None)
            j.pop("error", None)
        else:
            j.update(error=f"Thumbnail HTTP {response.status_code}",
                     retry_at=time.time() + (3600 if response.status_code == 403 else 600))
            print(j["error"], j["receipt"], flush=True)
        write_json(path, j)
        return bool(j.get("thumbnail_set"))

    def request_thumbnail(self):
        # One rate-limited request per cycle reaches past a 403, so one refusal cannot freeze the rest.
        with self.lock:
            for path, j in self.items():
                if (j.get("automatic") and j["status"] == "confirmed" and j.get("receipt")
                        and j.get("channel_id") == CHANNEL_ID and not j.get("thumbnail_set")
                        and j.get("retry_at", 0) <= time.time()):
                    try:
                        self.verify_channel()
                        self.apply_thumbnail(path, j)
                    except (OSError, ValueError, requests.RequestException):
                        j.update(error="Thumbnail check deferred", retry_at=time.time()+600)
                        write_json(path, j)
                    print("Thumbnail", j["receipt"], "set" if j.get("thumbnail_set") else j.get("error"), flush=True)
                    return

    def flush(self):
        if self.key:
            super().flush()
            self.request_thumbnail()

    def send(self, path, j):
        if j.get("retry_at", 0) > time.time():
            return
        if j.get("automatic") and not cc_publish.enabled() and not j.get("receipt"):
            return
        if j.get("channel_id") != CHANNEL_ID or j["privacy"] not in ("private", "public"):
            raise ValueError("Invalid upload destination")
        if j["privacy"] == "public" and not self.ready():
            return
        self.verify_channel()
        if j.get("receipt"):
            return self.confirm(path, j)
        video = Path(j["video"])
        if j.get("automatic"):
            origin = j["origin"]
            eligible = cc_publish.sources(self.session, [origin["id"]], origin["game"], live=False)
            current = eligible.get(origin["id"])
            if (not current or current["channel_id"] != origin["channel_id"] or
                    j["source"] != origin["recording_sha"]):
                j.update(status="blocked", error="Source no longer verified as Creative Commons")
                write_json(path, j)
                return
            # The licence can stay valid while the rendered file comes out silent.
            if not captioned(video.with_suffix(".ass")):
                j.update(status="blocked", error="Recording has no captions")
                write_json(path, j)
                return
            if digest(video.with_suffix(".thumb.jpg")) != j["thumbnail_sha"]:
                raise ValueError("Thumbnail changed")
        content = video.read_bytes()
        if hashlib.sha256(content).hexdigest() != j["sha"]:
            j.update(status="changed")
            write_json(path, j)
            return
        if j["status"] == "approved":
            response = self.session.post(UPLOAD, params={"uploadType": "resumable",
                "part": "snippet,status", "notifySubscribers": "false"},
                json={"snippet": {"title": j["title"], "description": j.get("description", ""),
                                  "categoryId":"20"}, "status": {"privacyStatus": j["privacy"]}},
                headers={"X-Upload-Content-Type": "video/mp4",
                         "X-Upload-Content-Length": str(len(content))},
                timeout=30, allow_redirects=False)
            if response.status_code not in (200, 201) or not response.headers.get("Location"):
                j.update(error=f"Upload initialization HTTP {response.status_code}",retry_at=time.time()+900)
                write_json(path,j)
                raise ValueError(f"Upload initialization failed ({response.status_code})")
            url = response.headers["Location"]
            j.update(status="pending", session=protect(url))
            write_json(path, j)
            resume = False
        else:
            url = reveal(j["session"])
            resume = True
        if urlsplit(url).scheme != "https" or urlsplit(url).netloc != "www.googleapis.com":
            raise ValueError("Unexpected upload server")
        size, offset = len(content), 0
        if resume:
            response = self.session.put(url, data=b"", headers={"Content-Range": f"bytes */{size}"},
                                        timeout=30, allow_redirects=False)
            if response.status_code == 308:
                if "Range" in response.headers:
                    match = re.fullmatch(r"bytes=0-(\d+)", response.headers["Range"])
                    if not match:
                        raise ValueError("Invalid upload range")
                    offset = int(match.group(1)) + 1
                if not 0 <= offset < size:
                    raise ValueError("Invalid upload offset")
            else:
                return self.result(path, j, response)
        response = self.session.put(url, data=content[offset:], timeout=(15, 240),
            headers={"Content-Type": "video/mp4", "Content-Range": f"bytes {offset}-{size-1}/{size}"},
            allow_redirects=False)
        self.result(path, j, response)

    def result(self, path, j, response):
        if response.status_code in (200, 201) and response.json().get("id"):
            j["receipt"] = response.json()["id"]
            j.pop("session", None)
            write_json(path, j)
            return self.confirm(path, j)
        if response.status_code in (404, 410):
            j.update(status="unverified", error="Session expired. Check YouTube Studio before retrying.")
            write_json(path, j)
        if response.status_code != 308:
            raise ValueError(f"Upload returned HTTP {response.status_code}")

    def confirm(self, path, j):
        response = self.session.get(API + "/videos", params={"part":"snippet,status", "id":j["receipt"]},
                                    timeout=20, allow_redirects=False)
        response.raise_for_status()
        videos = response.json().get("items", [])
        if len(videos) != 1:
            return
        video = videos[0]
        status = video.get("status", {})
        if (video.get("id") != j["receipt"] or video.get("snippet", {}).get("channelId") != CHANNEL_ID or
                status.get("privacyStatus") != j["privacy"]):
            j.update(status="unverified", error="Check channel and visibility in YouTube Studio")
        elif status.get("uploadStatus") == "processed":
            j.update(status="confirmed")
            write_json(path, j)
            if (j.get("automatic") and not j.get("thumbnail_set")
                    and j.get("retry_at", 0) <= time.time()):
                self.apply_thumbnail(path, j)
                return
        elif status.get("uploadStatus") in ("failed", "rejected", "deleted"):
            j.update(status="failed", error=status.get("uploadStatus"))
        write_json(path, j)
        print(j["status"], j["privacy"], "https://youtu.be/" + j["receipt"])


if __name__ == "__main__":
    try:
        connect(Path(__file__).resolve().parent / "state")
    except Exception as exc:
        print(str(exc) if type(exc) is ValueError else type(exc).__name__)
        raise SystemExit(1)
