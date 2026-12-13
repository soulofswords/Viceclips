"""Local, read-only YouTube feedback for automatic ViceClips Shorts."""
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean, median

from youtube_queue import CHANNEL_ID, write_json

HOUR = 3600
WINDOWS = (4, 12, 24, 72)
LABELS = {"question":"Question hook", "short_hook":"Hook of 5 words or fewer",
          "fast_open":"High activity in the first 3 seconds", "compact":"Duration up to 23 seconds",
          "active":"Sustained action"}


def hook_traits(text):
    return {"question": int("?" in text or "？" in text),
            "short_hook": int(0 < len(text.split()) <= 5)}


def traits(energy, clip):
    start, end = clip["start"], clip["end"]
    sample = energy[int(start*2):int(end*2)]
    result = {"compact": int(end-start <= 23), **hook_traits(clip.get("hook_text", ""))}
    if len(sample):
        result.update(fast_open=int(sample[:6].mean() >= .5), active=int(sample.mean() >= .4))
    return result


def bonus(features, weights):
    return round(max(-.6, min(.6, sum(weights.get(k, 0)*v for k,v in features.items()))), 4)


def learn(rows):
    # Use the latest common age checkpoint with enough comparable posts.
    # Early estimates are replaced, never counted twice for the same video.
    for h in reversed(WINDOWS):
        group = [(r, r["samples"][str(h)]) for r in rows if str(h) in r["samples"]]
        if len(group) >= 5:
            break
    else:
        h = 0
        group = [(r, r["latest"]) for r in rows if 4 <= r["latest"]["hours"] < 10]
    if len(group) < 4:
        return dict(window="Waiting for comparable Shorts", count=len(group), winners=[], weights={})
    baseline = median(s["views"] for _,s in group)
    winners = [(r,s) for r,s in group if s["views"] >= max(100, 3*baseline)]
    others = [r for r,s in group if s["views"] < max(100, 3*baseline)]
    weights = {}
    evidence = {}
    for k in LABELS:
        positive = [(r["features"][k], s) for r,s in winners if k in r["features"]]
        negative = [r["features"][k] for r in others if k in r["features"]]
        if not positive or len(negative) < 3:
            continue
        # Cap the influence of engagement and single outliers.
        engagement = mean(min(1, (s.get("likes",0)+s.get("comments",0))*50/s["views"])
                          for _,s in positive)
        evidence[k] = [sum(x for x,_ in positive),len(positive),sum(negative),len(negative)]
        diff = mean(x for x,_ in positive) - mean(negative)
        weight = diff * min(.32, .08*len(positive)) * (.8+.2*engagement)
        if abs(weight) >= .01:
            weights[k] = round(weight,4)
    return dict(window=f"{h} hours" if h else "4–10 hours (provisional)", count=len(group),
                baseline=baseline, evidence=evidence, winners=[r["id"] for r,_ in winners], weights=weights)


def load(state):
    try:
        return json.loads((state/"shorts-performance.json").read_bytes())
    except (OSError, ValueError):
        return {}


def current_weights(state):
    data = load(state)
    if time.time()-data.get("updated",0) > 48*HOUR:
        return {}
    return data.get("analysis",{}).get("weights",{})


def describe(data):
    a = data["analysis"]
    lines = ["# ViceClips performance", "", datetime.fromtimestamp(data["updated"], timezone.utc).isoformat(),
             "", "## Comparison", "", f'{a["window"]} · {a["count"]} Shorts',
             "A breakout needs at least 100 views and three times the group median.",
             "Patterns are tentative. Views, likes and comments cannot establish causation or retention.", ""]
    if "baseline" in a:
        lines.append(f'Median views at comparison time — {a["baseline"]:g}')
    if a.get("evidence"):
        lines += ["", "| Trait | Breakouts | Other Shorts | Ranking change |","|---|---:|---:|---:|"]
        for key, (pos,total,neg,rest) in a["evidence"].items():
            val = a["weights"].get(key,0)
            lines.append(f"| {LABELS[key]} | {pos}/{total} | {neg}/{rest} | {val:+.3f} |")
    lines += ["", "## Public Shorts by latest views", "",
              "| Short | Age (h) | Views | Likes | Comments | Breakout | Traits |",
              "|---|---:|---:|---:|---:|---|---|"]
    for r in sorted(data["videos"].values(),key=lambda x:-x["latest"]["views"]):
        s = r["latest"]
        title = r["title"].replace("|","/").replace("[","(").replace("]",")").replace("\n"," ")
        tags = ", ".join(LABELS[k] for k,v in r["features"].items() if v and k in LABELS)
        lines.append(f'| [{title}](https://youtu.be/{r["id"]}) | {s["hours"]:.1f} | {s["views"]} | '
                     f'{s.get("likes","—")} | {s.get("comments","—")} | '
                     f'{"Yes" if r["id"] in a["winners"] else ""} | {tags} |')
    return "\n".join(lines)+"\n"


def refresh(q, state, now=None):
    from direct_youtube import API
    now = time.time() if now is None else now
    old = load(state)
    if now-old.get("updated",0) < HOUR:
        return
    jobs = [j for _,j in q.items() if j.get("automatic") and j.get("status")=="confirmed"
            and j.get("privacy")=="public" and j.get("channel_id")==CHANNEL_ID and j.get("receipt")
            and j["created"] >= now-28*24*HOUR]
    if not jobs:
        return
    lookup = {j["receipt"]:j for j in jobs}
    videos = {}
    ids = list(lookup)
    for i in range(0,len(ids),50):
        response = q.session.get(API+"/videos", params=dict(part="snippet,status,statistics",
            id=",".join(ids[i:i+50]), fields="items(id,snippet(channelId,publishedAt,title),status(privacyStatus),statistics(viewCount,likeCount,commentCount))"),
            timeout=15, allow_redirects=False)
        response.raise_for_status()
        for item in response.json()["items"]:
            vid = item["id"]
            sn = item["snippet"]
            if (vid not in lookup or sn["channelId"] != CHANNEL_ID or
                    item["status"]["privacyStatus"] != "public" or "viewCount" not in item.get("statistics",{})):
                continue
            age = (now-datetime.fromisoformat(sn["publishedAt"]).timestamp())/HOUR
            if age < 0:
                continue
            sample = {"hours":round(age,3)}
            for k in ("view","like","comment"):
                if k+"Count" in item["statistics"]:
                    sample[k+"s"] = int(item["statistics"][k+"Count"])
            prev = old.get("videos",{}).get(vid,{})
            samples = prev.get("samples",{})
            for h in WINDOWS:
                if h <= age < h+1.5:
                    samples.setdefault(str(h),sample)
            features = lookup[vid].get("features") or prev.get("features") or hook_traits(sn["title"].split(" | ")[0])
            videos[vid] = dict(id=vid, title=sn["title"], features=features, latest=sample, samples=samples)
    data = dict(updated=now, videos=videos, analysis=learn(list(videos.values())))
    write_json(state/"shorts-performance.json",data)
    (state/"shorts-performance.md").write_text(describe(data),encoding="utf8")
    return data["analysis"]
