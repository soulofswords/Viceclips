"""Convert Urdu-script captions to Hindi when word alignment is preserved."""
import re
import requests

import autoshorts as app
from render_clipper import main


def transliterate(data, clip):
    words = [w for s in data["segments"] for w in s.get("words", [])
             if clip["start"] <= w["s"] < clip["end"]]
    text = " ".join(w.get("t") or w.get("w") or "" for w in words)
    if not re.search(r"[\u0600-\u06ff]", text):
        return
    app._ensure_ollama()
    prompt = ("Transliterate these words into Devanagari Hindi, preserving the original pronunciation "
              "and number of words. Return only the text. /no_think\n" + text)
    response = requests.post(app.OLLAMA_URL + "/api/chat", timeout=75, json={
        "model": app.ollama_model(), "messages": [{"role":"user", "content":prompt}],
        "think":False, "stream":False, "options":{"temperature":0.1, "num_predict":700}})
    response.raise_for_status()
    result = response.json()["message"]["content"].strip().split()
    if len(result) == len(words) and re.search(r"[\u0900-\u097f]", " ".join(result)):
        for w, converted in zip(words, result):
            w["t"] = converted
    else:
        print("Could not align the transliteration. Keeping original word timings and text.")


if __name__ == "__main__":
    main(transliterate)
