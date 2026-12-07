"""Synthesize Kannada with Piper and encode the resulting audio as MP3."""

import json
import os
import re
import subprocess
import sys
import unicodedata
from pathlib import Path

import numpy as np
from onnxruntime import InferenceSession, SessionOptions
from imageio_ffmpeg import get_ffmpeg_exe
from piper import PiperConfig, PiperVoice, SynthesisConfig

SENTENCE_END = re.compile(r"""[.!?।॥…]+["'”’»)]*$""")
CLAUSE_END = re.compile(r"""[,;:–—]+["'”’»)]*$""")


def shape_pauses(samples: np.ndarray, sample_rate: int) -> np.ndarray:
    """Shorten long low-energy gaps while leaving speech and short pauses intact."""
    frame = sample_rate // 100
    count = len(samples) // frame
    if not count:
        return samples
    frames = samples[: count * frame].reshape(count, frame)
    quiet = np.max(np.abs(frames), axis=1) < 0.003
    voiced = np.flatnonzero(~quiet)
    if not len(voiced):
        return samples[:0]

    first = max(0, int(voiced[0]) - 3)
    last = min(count, int(voiced[-1]) + 5)
    edges = np.flatnonzero(np.diff(np.r_[False, quiet, False]))
    parts = []
    start = first * frame
    for left, right in edges.reshape(-1, 2):
        if left <= first or right >= last or right - left < 32:
            continue
        parts.append(samples[start : (left + 10) * frame])
        start = (right - 10) * frame
    parts.append(samples[start : last * frame])
    return np.concatenate(parts)


def main():
    request = json.load(sys.stdin.buffer)
    model = Path(__file__).resolve().parents[1] / "models" / "kn_IN-syspin_male-medium.onnx"
    options = SessionOptions()
    options.intra_op_num_threads = 1 if os.environ.get("RENDER") == "true" else 2
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    with model.with_suffix(".onnx.json").open(encoding="utf-8") as config:
        voice = PiperVoice(
            config=PiperConfig.from_dict(json.load(config)),
            session=InferenceSession(str(model), sess_options=options, providers=["CPUExecutionProvider"]),
        )
    sample_rate = voice.config.sample_rate
    settings = SynthesisConfig(length_scale=voice.config.length_scale / (1 + request["rate"] / 100))
    segments = []
    previous_pause = 0.0

    for index, text in enumerate(request["chunks"], start=1):
        text = unicodedata.normalize("NFC", " ".join(text.split()))
        for chunk in voice.synthesize(text, syn_config=settings):
            samples = shape_pauses(chunk.audio_float_array, sample_rate)
            if not samples.size:
                continue
            if segments:
                segments.append(bytes(round(sample_rate * previous_pause) * 2))
            segments.append(np.rint(np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())
            previous_pause = 0.16
        previous_pause = 0.18 if SENTENCE_END.search(text) else 0.10 if CLAUSE_END.search(text) else 0.045
        print(f"progress:{index}", file=sys.stderr, flush=True)

    if not segments:
        raise ValueError("No speech was generated")

    pitch_rate = round(sample_rate * 2 ** (request["pitch"] / 12))
    filters = "alimiter=limit=0.89:level=0:latency=1"
    if pitch_rate != sample_rate:
        filters = f"asetrate={pitch_rate},aresample={sample_rate},atempo={sample_rate / pitch_rate:.8f},{filters}"
    subprocess.run(
        [
            get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-filter_threads", "1",
            "-f", "s16le", "-ar", str(sample_rate), "-ac", "1", "-i", "pipe:0",
            "-af", filters, "-ar", "24000", "-codec:a", "libmp3lame", "-b:a", "96k",
            "-write_xing", "0", "-f", "mp3", "pipe:1",
        ],
        input=b"".join(segments),
        check=True,
    )


if __name__ == "__main__":
    main()
