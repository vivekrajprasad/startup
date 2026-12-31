"""Step 2: text to speech, with a start/end time for every word (used by captions)."""

from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path
from urllib.request import getproxies

from .common import Config, PipelineError, duration, ffmpeg, run_tool

log = logging.getLogger(__name__)
Word = tuple[str, float, float]  # text, start seconds, end seconds


def synthesize(cfg: Config, text: str, out: Path) -> tuple[Path, list[Word]]:
    """Write `out` (48 kHz stereo wav) and return it with its word timings."""
    timing = out.with_suffix(".json")
    if out.exists() and timing.exists():
        return out, [tuple(w) for w in json.loads(timing.read_text(encoding="utf-8"))]

    text = " ".join(text.split())
    raw = out.with_name(f"{out.stem}.raw.{'mp3' if cfg.voice.provider == 'edge' else 'wav'}")
    marks: list[Word] = []
    if cfg.voice.provider == "edge":
        for wait in (5, 20, None):  # the service drops a connection now and then
            try:
                marks = _edge(cfg, text, raw)
                break
            except PipelineError:
                if wait is None:
                    raise
                log.warning("  voice service hiccup; retrying in %ds", wait)
                time.sleep(wait)
    elif cfg.voice.provider == "piper":
        _piper(cfg, text, raw)
    else:
        textfile = out.with_suffix(".txt")
        textfile.write_text(text, encoding="utf-8")
        ffmpeg("-f", "lavfi", "-i", f"flite=textfile={textfile.name}:voice=slt",
               out=raw, cwd=out.parent)
        textfile.unlink()

    ffmpeg("-i", raw, "-ar", 48000, "-ac", 2, "-c:a", "pcm_s16le", out=out)
    raw.unlink()
    words = align(text, marks) if marks else estimate(text, duration(out))
    timing.write_text(json.dumps(words, ensure_ascii=False), encoding="utf-8")
    return out, words


def _edge(cfg: Config, text: str, out: Path) -> list[Word]:
    import aiohttp
    import edge_tts

    marks: list[Word] = []
    try:
        speech = edge_tts.Communicate(
            text, cfg.voice.name, rate=cfg.voice.rate, boundary="WordBoundary",
            proxy=getproxies().get("https"),  # edge-tts does not look at HTTPS_PROXY itself
        )
        with out.open("wb") as f:
            for chunk in speech.stream_sync():
                if chunk["type"] == "audio":
                    f.write(chunk["data"])
                elif chunk["type"] == "WordBoundary":
                    start = chunk["offset"] / 1e7  # 100 ns ticks
                    marks.append((chunk["text"], start, start + chunk["duration"] / 1e7))
    except (edge_tts.exceptions.EdgeTTSException, aiohttp.ClientError, OSError, ValueError) as e:
        raise PipelineError(
            f"Edge text-to-speech failed: {e}\nCheck [voice] name and your connection, "
            "or switch [voice] provider to piper."
        ) from e
    return marks


def _piper(cfg: Config, text: str, out: Path) -> None:
    try:
        import piper  # noqa: F401
    except ImportError:
        raise PipelineError("Piper is not installed: pip install piper-tts") from None
    voices = Path("voices")
    if not (voices / f"{cfg.voice.name}.onnx").exists():
        voices.mkdir(exist_ok=True)
        run_tool([sys.executable, "-m", "piper.download_voices",
                  "--download-dir", str(voices), cfg.voice.name])
    textfile = out.with_suffix(".txt")
    textfile.write_text(text, encoding="utf-8")
    run_tool([sys.executable, "-m", "piper", "-m", cfg.voice.name, "--data-dir", str(voices),
              "-i", str(textfile), "-f", str(out)])
    textfile.unlink()


def align(text: str, marks: list[Word]) -> list[Word]:
    """Engine marks drop punctuation; recover it by locating each mark in the text."""
    starts, pos = [], 0
    for word, _, _ in marks:
        found = text.find(word, pos)
        starts.append(found)
        if found >= 0:
            pos = found + len(word)
    result = []
    for i, (word, start, end) in enumerate(marks):
        if starts[i] >= 0:
            following = next((s for s in starts[i + 1:] if s >= 0), len(text))
            # An unlocated neighbour would be swallowed by the slice, so use the bare word.
            if i + 1 == len(marks) or starts[i + 1] >= 0:
                word = text[starts[i]:following].strip()
        result.append((word, start, end))
    return result


def estimate(text: str, seconds: float) -> list[Word]:
    """Approximate timings for engines that report none: share time out by word length."""
    tokens = text.split()
    weights = [len(t) + 2 + (5 if t[-1] in ".!?" else 2 if t[-1] in ",;:" else 0) for t in tokens]
    scale, clock, words = seconds / sum(weights), 0.0, []
    for token, weight in zip(tokens, weights):
        words.append((token, clock, clock + weight * scale))
        clock += weight * scale
    return words
