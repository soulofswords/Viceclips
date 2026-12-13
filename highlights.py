"""Rank highlights by transcript score, screen motion and audio peaks."""
import subprocess
import numpy as np


def activity(video):
    def decode(options):
        return subprocess.check_output(["ffmpeg", "-v", "error", "-nostdin", "-i", str(video),
                                        *options, "-"], timeout=120)
    pixels = decode(["-an","-vf","fps=2,scale=96:54,format=gray","-f","rawvideo"])
    frames = np.frombuffer(pixels, np.uint8).reshape(-1, 96*54)
    if len(frames) < 2:
        return np.zeros(1)
    motion = np.abs(np.diff(frames.astype(np.int16), axis=0)).mean(axis=1)
    audio = np.frombuffer(decode(["-vn","-ac","1","-ar","8000","-f","s16le"]), "<i2")
    levels = np.zeros(len(motion))
    n = min(len(audio)//4000, len(motion))
    if n:
        levels[:n] = np.sqrt((audio[:n*4000].astype(float).reshape(n,-1)**2).mean(axis=1))
    def scale(x):
        return np.clip((x-np.median(x))/max(1,np.std(x)),0,3)
    return .6*scale(motion) + .4*scale(levels)


def alternatives(clips, duration, transcript):
    """Keep each suggested moment and try different lead-ins and endings around it."""
    starts = [s["start"] for s in transcript.get("segments",[]) if s.get("words")]
    seen = set()
    for c in clips:
        center = (c["start"] + c["end"])/2
        windows = [(c["start"], c["end"])]
        for length, offset in ((20, 6), (20, 13), (26, 10), (32, 14)):
            target = center - offset
            nearby = [t for t in starts if abs(t-target) <= 2]
            start = min(nearby, key=lambda t:abs(t-target), default=target)
            start = round(max(0,min(duration-length,start)),3)
            windows.append((start,round(min(duration,start+length),3)))
        for start,end in windows:
            key = (c["id"],start,end)
            if key not in seen and start < end:
                seen.add(key)
                yield dict(c, start=start, end=end)


def rank(video, clips, analyzer, duration, *, transcript=None, weights=None):
    energy = activity(video)
    if analyzer == "timed":
        # Center a 30-second window near the strongest sustained action.
        width = min(12, len(energy))
        peak = (np.argmax(np.convolve(energy, np.ones(width), "valid")) + width/2)/2
        start = float(max(0,min(duration-30,peak-12)))
        return [dict(clips[0],start=start,end=min(start+30,duration))]
    if transcript is not None and transcript.get("segments"):
        from shorts_feedback import traits, bonus
        picks = []
        for c in alternatives(clips, duration, transcript):
            sample = energy[int(c["start"]*2):int(c["end"]*2)]
            features = traits(energy,c)
            action = float(np.percentile(sample,90)) if len(sample) else 0
            opening = float(sample[:6].mean()) if len(sample) else 0
            adjustment = bonus(features, weights or {})
            score = float(c.get("viral_score",5)) + action + .25*opening + adjustment
            picks.append(dict(c, features=features, feedback_bonus=adjustment, rank_score=round(score,4)))
        return sorted(picks, key=lambda c:c["rank_score"], reverse=True)
    def score(c):
        sample = energy[int(c["start"]*2):int(c["end"]*2)]
        return float(c.get("viral_score",5)) + (float(np.percentile(sample,90)) if len(sample) else 0)
    return sorted([dict(c, rank_score=round(score(c),2)) for c in clips],
                  key=lambda c:c["rank_score"], reverse=True)[:2]
