"""Only verified, newly recorded Creative Commons GTA streams may auto-publish."""
import hashlib
import os
import re
from pathlib import Path

from youtube_queue import CHANNEL_ID

VIDEOS = "https://www.googleapis.com/youtube/v3/videos"


def enabled():
    return os.getenv("AUTO_PUBLIC_CC") == "1"


def sources(session, ids, game, live=True):
    ids = {v for v in ids if isinstance(v,str) and re.fullmatch(r"[\w-]{11}", v)}
    if not ids or game not in ("GTA 5", "GTA 6"):
        return {}
    response = session.get(VIDEOS, params={"part":"snippet,status", "id":",".join(sorted(ids))},
                           timeout=20, allow_redirects=False)
    response.raise_for_status()
    entries = {}
    edition = "5|v" if game == "GTA 5" else "6|vi"
    for item in response.json().get("items", []):
        vid = item.get("id")
        s, status = item.get("snippet", {}), item.get("status", {})
        if (vid not in ids or not s.get("channelTitle") or not s.get("channelId") or
                s["channelId"] == CHANNEL_ID or status.get("license") != "creativeCommon" or
                status.get("privacyStatus") != "public" or s.get("categoryId") != "20" or
                (live and s.get("liveBroadcastContent") != "live") or
                not re.search(rf"(?:gta|grand\s+theft\s+auto)[\s_-]*(?:{edition})\b", s.get("title",""),re.I)):
            continue
        entries[vid] = dict(id=vid, title=s["title"], channel=s["channelTitle"], channel_id=s["channelId"],
                            game=game, license="creativeCommon", url="https://www.youtube.com/watch?v="+vid)
    return entries


def clean(text):
    return " ".join(re.sub(r"https?://\S+|www\.\S+|[<>]|[\u202a-\u202e]", "", text, flags=re.I).split())


def metadata(origin, hook):
    game = origin["game"]
    credit = clean(origin["channel"])
    headline = clean(hook)[:70].strip() or f"Live moment with {credit[:45]}"
    title = f"{headline} | {game} #Shorts"
    desc = (f"{game} gameplay from {credit}’s livestream.\n\n"
            f"Original stream: {clean(origin['title'])}\nCreator: {credit}\n"
            f"https://www.youtube.com/watch?v={origin['id']}\n"
            "License: Creative Commons Attribution (CC BY)\nhttps://creativecommons.org/licenses/by/4.0/\n"
            "ViceClips selected this excerpt, reframed it vertically and added on-screen captions.\n\n"
            f"#{game.replace(' ', '')} #Gaming #Shorts")
    return title, desc


def cover(video, game):
    from PIL import Image, ImageDraw, ImageFont
    with Image.open(video.with_suffix(".jpg")) as frame:
        im = frame.convert("RGB").resize((1080,1920),Image.Resampling.LANCZOS)
    draw = ImageDraw.Draw(im)
    font = ImageFont.truetype("C:/Windows/Fonts/impact.ttf", 65)
    draw.rounded_rectangle((54,93,538,200), radius=18, fill="#101222")
    draw.text((80,102), "VICE", font=font, fill="#ff5786")
    draw.text((204,102), "CLIPS", font=font, fill="#63f8ed")
    draw.text((54,1630), game, font=ImageFont.truetype("C:/Windows/Fonts/impact.ttf",160),
              stroke_width=7, stroke_fill="#111322", fill="white")
    out = video.with_suffix(".thumb.jpg")
    im.save(out, quality=92, optimize=True)
    return hashlib.sha256(out.read_bytes()).hexdigest()

def headline(text, origin):
    caption = clean(text or "")
    caption = re.sub(r"(?i)\b(?:fucking|fuckin|motherfucking)\b\s*", "", caption)
    if not caption or re.search(r"(?i)\b(?:fuck|shit|bitch|cunt)\w*\b",caption):
        caption = origin["game"] + " • " + clean(origin["channel"])[:24]
    return caption[:70].strip()
