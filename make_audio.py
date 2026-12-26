"""Crimetracker Live - spoken Weekly Crime Report.

Reads data/weekly.json and records its script as an MP3 with Piper, a free, open-source
text-to-speech engine that runs inside GitHub Actions (no paid service, no account).
Writes data/weekly.mp3 (latest) and data/weekly/<week_end>.mp3 (archive), and adds
"audio" and "audio_seconds" to data/weekly.json so the home page plays the recording.

Usage:
  python make_audio.py                 # record this week's report with the chosen voice
  python make_audio.py --samples       # record a short sample in several voices (data/voice-samples/)
"""

import json
import re
import os
import subprocess
import sys
import urllib.request

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
VOICE_DIR = os.path.expanduser("~/.piper-voices")
HF = "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US"
VOICE = os.environ.get("CT_VOICE", "en_US-ryan-high")
SAMPLE_VOICES = ["en_US-lessac-high", "en_US-ryan-high", "en_US-ljspeech-high", "en_US-libritts_r-medium",
                 "en_US-amy-medium", "en_US-joe-medium"]


def get_voice(name):
    os.makedirs(VOICE_DIR, exist_ok=True)
    base, quality = name.rsplit("-", 1)
    speaker = base.split("_", 1)[1].split("-", 1)[1]
    model = os.path.join(VOICE_DIR, name + ".onnx")
    for ext in (".onnx", ".onnx.json"):
        p = os.path.join(VOICE_DIR, name + ext)
        if not os.path.exists(p):
            url = f"{HF}/{speaker}/{quality}/{name}{ext}"
            print("downloading", url)
            urllib.request.urlretrieve(url, p)
    return model


ABBR = ("U.S", "St", "Mr", "Mrs", "Ms", "Dr", "Inc", "Co", "Corp", "Ltd", "vs", "No", "Jr", "Sr")


def sentences(text):
    """Split a paragraph into sentences without breaking on abbreviations such as U.S. or St."""
    out, cur = [], ""
    for part in re.split(r"(?<=[.?!])\s+", text.strip()):
        cur = (cur + " " + part).strip() if cur else part
        last = cur.rsplit(" ", 1)[-1].rstrip(".")
        if last in ABBR or re.fullmatch(r"[A-Z]", last):
            continue
        out.append(cur)
        cur = ""
    if cur:
        out.append(cur)
    return out


def headline(heading, text):
    """The key figure for the on-screen card: money if stated, otherwise the largest count, and the change."""
    money = re.search(r"(\d+(?:[.,]\d+)?) (million|billion) dollars", text)
    big = ""
    if money:
        big = f"${money.group(1)} {money.group(2)}"
    else:
        nums = []
        for m in re.finditer(r"\b(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\b(?! percent)", text):
            v = float(m.group(1).replace(",", ""))
            if 1900 <= v <= 2100 and "," not in m.group(1):
                continue  # a year
            nums.append((v, m.group(1)))
        if nums:
            big = max(nums)[1]
        else:
            words = {"no": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
                     "seven": "7", "eight": "8", "nine": "9", "ten": "10", "eleven": "11", "twelve": "12"}
            w = re.search(r"\b(" + "|".join(words) + r")\b", text, re.I)
            big = words[w.group(1).lower()] if w else ""
    unit = ""
    if big and not big.startswith("$"):
        words_rev = {"0": "no", "1": "one", "2": "two", "3": "three", "4": "four", "5": "five", "6": "six",
                     "7": "seven", "8": "eight", "9": "nine", "10": "ten", "11": "eleven", "12": "twelve"}
        pat = re.escape(big) + "|" + words_rev.get(big, "@@")
        m = re.search(r"\b(?:" + pat + r")\b\s+((?:[a-z]+\s?){1,3})", text, re.I)
        if m:
            stop = {"in", "to", "from", "this", "of", "the", "that", "last", "during", "across", "and", "were", "was"}
            keep = []
            for w in m.group(1).split():
                if w.lower() in stop:
                    break
                keep.append(w)
            unit = " ".join(keep)
    ch = re.search(r"(\d+(?:\.\d+)?) percent (fewer|more|lower|higher|down|up)", text)
    note = ""
    if ch:
        up = ch.group(2) in ("more", "higher", "up")
        note = ("\u25b2 " if up else "\u25bc ") + ch.group(1) + "% on the week before"
    return {"heading": heading, "big": big, "unit": unit, "note": note}


def speak_parts(parts, voice, out_mp3):
    """Record each sentence separately, join them with short pauses, and return per-sentence timings."""
    import wave
    model = get_voice(voice)
    os.makedirs(os.path.dirname(out_mp3), exist_ok=True)
    tmp = out_mp3[:-4] + "-parts"
    os.makedirs(tmp, exist_ok=True)
    cues, frames, params, t = [], [], None, 0.0
    gap = float(os.environ.get("CT_GAP", "0.35"))
    for n, (sec, text) in enumerate(parts):
        wav = os.path.join(tmp, f"{n:03d}.wav")
        subprocess.run([sys.executable, "-m", "piper", "-m", model, "-f", wav,
                        "--length-scale", os.environ.get("CT_PACE", "1.0")], input=text.encode(), check=True)
        with wave.open(wav) as w:
            params = params or w.getparams()
            data = w.readframes(w.getnframes())
            dur = w.getnframes() / w.getframerate()
        silence = b"\x00" * (int(params.framerate * gap) * params.sampwidth * params.nchannels)
        frames.append(data + silence)
        cues.append({"s": round(t, 2), "e": round(t + dur, 2), "sec": sec, "text": text})
        t += dur + gap
    full = os.path.join(tmp, "full.wav")
    with wave.open(full, "wb") as w:
        w.setparams(params)
        for f in frames:
            w.writeframes(f)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", full, "-ac", "1", "-ar", "24000", "-b:a", "64k",
                    out_mp3], check=True)
    for f in os.listdir(tmp):
        os.remove(os.path.join(tmp, f))
    os.rmdir(tmp)
    return round(t - gap), cues


def speak(text, voice, out_mp3):
    secs, _ = speak_parts([(-1, x) for x in sentences(text)], voice, out_mp3)
    return secs


def main():
    with open(os.path.join(DATA, "weekly.json")) as f:
        rep = json.load(f)
    if "--samples" in sys.argv:
        text = rep["intro"] + " " + rep["sections"][0]["text"]
        for v in SAMPLE_VOICES:
            try:
                s = speak(text, v, os.path.join(DATA, "voice-samples", v + ".mp3"))
                print(v, s, "seconds")
            except Exception as e:  # noqa: BLE001
                print(v, "FAILED", e)
        return
    end = rep["week_end"]
    mp3 = os.path.join(DATA, "weekly", f"{end}.mp3")
    if rep.get("audio") and rep.get("voice") == VOICE and rep.get("cues") and os.path.exists(mp3) and "--force" not in sys.argv:
        print(f"Already recorded: {rep['title']}")
        return
    parts = [(-1, x) for x in sentences(rep["intro"])]
    for i, sec in enumerate(rep["sections"]):
        parts += [(i, x) for x in sentences(sec["text"])]
    parts += [(-1, x) for x in sentences(rep["outro"])]
    secs, cues = speak_parts(parts, VOICE, mp3)
    rep["cues"] = cues
    rep["cards"] = [headline(sec["heading"], sec["text"]) for sec in rep["sections"]]
    with open(os.path.join(DATA, "weekly", f"{end}.mp3"), "rb") as src, open(os.path.join(DATA, "weekly.mp3"), "wb") as dst:
        dst.write(src.read())
    rep["audio"] = f"weekly/{end}.mp3"
    rep["audio_seconds"] = secs
    rep["voice"] = VOICE
    for p in (os.path.join(DATA, "weekly.json"), os.path.join(DATA, "weekly", f"{end}.json")):
        with open(p, "w") as f:
            json.dump(rep, f, indent=1)
    print(f"Recorded {rep['title']}: {secs} seconds, voice {VOICE}")


if __name__ == "__main__":
    main()
