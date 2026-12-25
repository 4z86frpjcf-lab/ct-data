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


def speak(text, voice, out_mp3):
    model = get_voice(voice)
    wav = out_mp3[:-4] + ".wav"
    os.makedirs(os.path.dirname(out_mp3), exist_ok=True)
    # one sentence per line gives Piper natural pauses between sentences
    lines = text.replace(". ", ".\n").replace("? ", "?\n")
    subprocess.run([sys.executable, "-m", "piper", "-m", model, "-f", wav, "--sentence-silence", "0.35",
                    "--length-scale", os.environ.get("CT_PACE", "1.0")], input=lines.encode(), check=True)
    os.makedirs(os.path.dirname(out_mp3), exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", wav, "-ac", "1", "-ar", "24000", "-b:a", "64k",
                    out_mp3], check=True)
    os.remove(wav)
    secs = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                                 "default=nw=1:nk=1", out_mp3], capture_output=True, text=True).stdout or 0)
    return round(secs)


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
    if rep.get("audio") and rep.get("voice") == VOICE and os.path.exists(mp3) and "--force" not in sys.argv:
        print(f"Already recorded: {rep['title']}")
        return
    secs = speak(rep["script"], VOICE, os.path.join(DATA, "weekly", f"{end}.mp3"))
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
