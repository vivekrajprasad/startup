"""Step 4: assemble scenes, captions and music into the final mp4."""

from __future__ import annotations

import math
import shutil
from dataclasses import dataclass
from pathlib import Path

from PIL import ImageFont

from .common import Config, PipelineError, duration, ffmpeg, find_font
from .visuals import Asset
from .voice import Word

SCENE_GAP = 0.4  # seconds of silence after each scene
RATE = 48000


@dataclass
class SceneMedia:
    heading: str
    audio: Path
    words: list[Word]
    assets: list[Asset]


def scene_frames(scene: SceneMedia, fps: int) -> int:
    return math.ceil((duration(scene.audio) + SCENE_GAP) * fps)


def render(cfg: Config, scenes: list[SceneMedia], work: Path, out: Path) -> list[float]:
    """Render `out` plus captions.srt beside it. Returns each scene's start time."""
    fps, (width, height) = cfg.video.fps, cfg.video.size
    clips: list[Path] = []
    audio: list[Path] = []
    starts: list[float] = []
    total = 0  # everything is counted in whole frames so sound and picture cannot drift

    for i, scene in enumerate(scenes):
        frames = scene_frames(scene, fps)
        starts.append(total / fps)
        total += frames
        # Pad with silence to exactly the length of the picture.
        samples = frames * RATE // fps
        audio.append(ffmpeg(
            "-i", scene.audio, "-af", f"apad=whole_len={samples},atrim=end_sample={samples}",
            "-ar", RATE, "-ac", 2, "-c:a", "pcm_s16le", out=work / f"a{i:02d}.wav",
        ))
        count = len(scene.assets)
        for j, asset in enumerate(scene.assets):
            n = frames * (j + 1) // count - frames * j // count
            clips.append(_clip(asset, n, width, height, fps, work / f"v{i:02d}_{j}.mp4"))

    captions = caption_lines(scenes, starts, max_chars=24 if height > width else 42)
    (out.parent / "captions.srt").write_text(to_srt(captions), encoding="utf-8")
    font = find_font(cfg)
    fonts = work / "fonts"
    fonts.mkdir(exist_ok=True)
    shutil.copy(font, fonts / font.name)
    family = ImageFont.truetype(str(font), 20).getname()[0]
    ass = to_ass(captions if cfg.video.captions else [], scenes, starts, (width, height), family)
    (work / "overlay.ass").write_text(ass, encoding="utf-8")
    for name, files in (("video.txt", clips), ("audio.txt", audio)):
        (work / name).write_text("".join(f"file '{f.name}'\n" for f in files), encoding="utf-8")

    seconds = total / fps
    # Relative names + cwd avoid ffmpeg's filter-path escaping rules on every OS.
    inputs = ["-f", "concat", "-i", "video.txt", "-f", "concat", "-i", "audio.txt"]
    graph = "[0:v]ass=overlay.ass:fontsdir=fonts,format=yuv420p[v];"
    if cfg.video.music:
        music = Path(cfg.video.music).resolve()
        if not music.is_file():
            raise PipelineError(f"[video] music not found: {music}")
        inputs += ["-stream_loop", "-1", "-i", str(music)]
        graph += (
            "[1:a]asplit[voice][key];"
            f"[2:a]aresample={RATE},aformat=channel_layouts=stereo,"
            f"volume={cfg.video.music_volume},atrim=duration={seconds},"
            f"afade=t=out:st={max(0, seconds - 2)}:d=2[bed];"
            "[bed][key]sidechaincompress=threshold=0.03:ratio=6:attack=20:release=400[duck];"
            "[voice][duck]amix=inputs=2:duration=first:normalize=0[mix];"
        )
    else:
        graph += "[1:a]anull[mix];"
    graph += f"[mix]loudnorm=I=-14:TP=-1.5:LRA=11,aresample={RATE}[a]"
    ffmpeg(
        *inputs, "-filter_complex", graph, "-map", "[v]", "-map", "[a]",
        "-c:v", "libx264", "-preset", "medium", "-crf", 19, "-r", fps,
        "-c:a", "aac", "-b:a", "192k", "-t", seconds, "-movflags", "+faststart",
        out=out, cwd=work,
    )
    return starts


def _clip(asset: Asset, frames: int, width: int, height: int, fps: int, out: Path) -> Path:
    if asset.kind == "video":
        source = ["-stream_loop", "-1", "-i", asset.path]
        chain = (
            f"fps={fps},scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},setsar=1,format=yuv420p"
        )
    else:
        # Slow zoom; the 2x upscale hides zoompan's whole-pixel jitter.
        source = ["-i", asset.path]
        chain = (
            f"scale={width * 2}:{height * 2}:force_original_aspect_ratio=increase,"
            f"crop={width * 2}:{height * 2},"
            f"zoompan=z='1+0.08*on/{frames}':x='(iw-iw/zoom)/2':y='(ih-ih/zoom)/2'"
            f":d={frames}:s={width}x{height}:fps={fps},setsar=1,format=yuv420p"
        )
    return ffmpeg(
        *source, "-an", "-vf", chain, "-frames:v", frames, "-r", fps,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", 16, "-video_track_timescale", 90000,
        out=out,
    )


# -------------------------------------------------------------------- captions
def caption_lines(scenes: list[SceneMedia], starts: list[float], max_chars: int) -> list[Word]:
    lines: list[Word] = []
    for scene, offset in zip(scenes, starts):
        current: list[Word] = []

        def flush():
            if current:
                text = " ".join(w[0] for w in current)
                lines.append((text, offset + current[0][1], offset + current[-1][2]))
                current.clear()

        for word in scene.words:
            if current and len(" ".join(w[0] for w in current)) + 1 + len(word[0]) > max_chars:
                flush()
            current.append(word)
            if word[0][-1:] in ".!?":
                flush()
        flush()
    # Hold each line until the next one when the gap is short, so captions do not flicker.
    held = []
    for i, (text, start, end) in enumerate(lines):
        following = lines[i + 1][1] if i + 1 < len(lines) else end
        held.append((text, start, following if 0 <= following - end < 0.6 else end))
    return held


def _clock(seconds: float, unit: int) -> tuple[int, int, int, int]:
    ticks = round(seconds * unit)
    return ticks // (3600 * unit), ticks // (60 * unit) % 60, ticks // unit % 60, ticks % unit


def to_srt(lines: list[Word]) -> str:
    def stamp(s: float) -> str:
        return "%02d:%02d:%02d,%03d" % _clock(s, 1000)

    return "\n".join(f"{i}\n{stamp(a)} --> {stamp(b)}\n{t}\n" for i, (t, a, b) in enumerate(lines, 1))


def to_ass(lines, scenes, starts, size, family) -> str:
    width, height = size
    portrait = height > width
    small = round(min(size) * (0.066 if portrait else 0.052))
    margin = round(height * (0.24 if portrait else 0.07))  # clear of the Shorts buttons

    def stamp(s: float) -> str:
        return "%d:%02d:%02d.%02d" % _clock(s, 100)

    def clean(text: str) -> str:
        return text.replace("\\", "/").replace("{", "(").replace("}", ")").replace("\n", " ")

    # Colours are &HAABBGGRR.
    common = "&H000000FF,&H00101010,&H96000000,-1,0,0,0,100,100,0,0"
    rows = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {width}", f"PlayResY: {height}",
        "WrapStyle: 0", "ScaledBorderAndShadow: yes", "", "[V4+ Styles]",
        "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,"
        "Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,"
        "Alignment,MarginL,MarginR,MarginV,Encoding",
        f"Style: Caption,{family},{small},&H00FFFFFF,{common},1,{small // 12},1,2,80,80,{margin},1",
        f"Style: Heading,{family},{round(small * 1.25)},&H0000D7FF,{common},1,{small // 10},1,8,"
        f"80,80,{round(height * 0.1)},1",
        "", "[Events]", "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text",
    ]
    for scene, start in zip(scenes, starts):
        if scene.assets[0].kind != "card":  # cards already show their heading
            rows.append(f"Dialogue: 1,{stamp(start + 0.2)},{stamp(start + 3.2)},Heading,,0,0,0,,"
                        f"{{\\fad(250,250)}}{clean(scene.heading)}")
    for text, start, end in lines:
        rows.append(f"Dialogue: 0,{stamp(start)},{stamp(end)},Caption,,0,0,0,,{clean(text)}")
    return "\n".join(rows) + "\n"
