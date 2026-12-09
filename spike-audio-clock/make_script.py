"""Build the scripted audio for the #665 audio-clock spike.

Produces ``script.wav`` (48 kHz mono 16-bit, what Chromium's fake capture
device and the recorder both use) holding ``marker N`` phrases at a fixed
spacing, alternating two macOS voices so the transcript has speaker turns,
and ``script.json`` with each phrase's *true* onset.

The onset is measured from the samples (first 10 ms frame above an energy
threshold), not taken from where the phrase was placed: ``say`` output starts
with a variable stretch of silence, and that is exactly the kind of offset the
spike exists to measure rather than assume.

    python make_script.py --minutes 13 --spacing 4.0
"""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
import wave
from array import array
from pathlib import Path

RATE = 48000
VOICES = ("Samantha", "Daniel")
FRAME = RATE // 100  # 10 ms
THRESHOLD = 500  # int16 RMS; TTS speech sits in the thousands, silence ~0


def _say(text: str, voice: str, out: Path) -> array:
    aiff = out.with_suffix(".aiff")
    subprocess.run(["say", "-v", voice, "-o", str(aiff), text], check=True)
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-i", str(aiff),
         "-ar", str(RATE), "-ac", "1", "-sample_fmt", "s16", str(out)],
        check=True,
    )  # fmt: skip
    with wave.open(str(out)) as w:
        return array("h", w.readframes(w.getnframes()))


def onset(samples: array, start: int = 0) -> int:
    """Index of the first sample of the first 10 ms frame above THRESHOLD."""
    for i in range(start, len(samples) - FRAME, FRAME):
        frame = samples[i : i + FRAME]
        rms = (sum(s * s for s in frame) / FRAME) ** 0.5
        if rms > THRESHOLD:
            return i
    raise ValueError("no speech found")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=13.0)
    ap.add_argument("--spacing", type=float, default=4.0)
    ap.add_argument("--lead", type=float, default=2.0, help="silence first, s")
    ap.add_argument("--out", type=Path, default=Path(__file__).parent / "out")
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    total = int(args.minutes * 60 * RATE)
    track = array("h", bytes(2 * total))
    markers = []
    with tempfile.TemporaryDirectory() as tmp:
        n, at = 1, args.lead
        while True:
            voice = VOICES[n % 2]
            clip = _say(f"marker {n}", voice, Path(tmp) / f"{n}.wav")
            place = int(at * RATE)
            if place + len(clip) >= total:
                break
            track[place : place + len(clip)] = clip
            true = place + onset(clip)
            markers.append(
                {"n": n, "speaker": VOICES.index(voice), "onset_s": true / RATE}
            )
            n += 1
            at += args.spacing

    wav = args.out / "script.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(track.tobytes())
    meta = {"rate": RATE, "duration_s": total / RATE, "markers": markers}
    (args.out / "script.json").write_text(json.dumps(meta, indent=1))
    print(f"{wav}: {total / RATE:.0f} s, {len(markers)} markers")


if __name__ == "__main__":
    main()
