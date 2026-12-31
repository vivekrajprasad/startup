"""Shared types, configuration and the ffmpeg wrapper."""

from __future__ import annotations

import os
import subprocess
import tomllib
from dataclasses import dataclass, fields
from pathlib import Path

from pydantic import BaseModel, Field


class PipelineError(Exception):
    """A problem the user can act on; the CLI prints it without a traceback."""


# ---------------------------------------------------------------- script model
class Scene(BaseModel):
    heading: str = Field(description="On-screen chapter heading, at most 6 words")
    narration: str = Field(
        description="Exactly what the narrator says. Plain spoken prose: no stage "
        "directions, markdown, emoji or URLs."
    )
    visual_queries: list[str] = Field(
        description="2-4 stock-footage searches shown in order during this scene. 1-4 "
        "generic English words each (e.g. 'person playing video game'); never brand, "
        "game or character names, which stock libraries do not have."
    )


class Script(BaseModel):
    title: str = Field(description="YouTube title, at most 70 characters, accurate")
    description: str = Field(description="2-4 sentence video description, no links")
    tags: list[str] = Field(description="8-15 search tags")
    thumbnail_text: str = Field(description="2-5 punchy words for the thumbnail")
    scenes: list[Scene]
    sources: list[str] = Field(
        description="URLs from the research notes that back the claims; empty if none"
    )


# --------------------------------------------------------------- configuration
@dataclass
class Channel:
    niche: str = "gaming"
    audience: str = "general audience"
    tone: str = "clear and engaging"
    language: str = "English"


@dataclass
class ScriptCfg:
    model: str = "claude-opus-5-6"
    effort: str = "medium"
    research: bool = True
    minutes: float = 5
    short_seconds: float = 45


@dataclass
class VoiceCfg:
    provider: str = "edge"
    name: str = "en-US-AndrewMultilingualNeural"
    rate: str = "+0%"


@dataclass
class VideoCfg:
    format: str = "long"
    fps: int = 30
    captions: bool = True
    font_file: str = ""
    music: str = ""
    music_volume: float = 0.15

    @property
    def size(self) -> tuple[int, int]:
        return (1080, 1920) if self.format == "short" else (1920, 1080)


@dataclass
class UploadCfg:
    privacy: str = "private"
    category_id: str = "20"
    made_for_kids: bool = False
    contains_synthetic_media: bool = True
    caption_language: str = "en"


@dataclass
class Config:
    channel: Channel
    script: ScriptCfg
    voice: VoiceCfg
    video: VideoCfg
    upload: UploadCfg


SECTIONS = {
    "channel": Channel,
    "script": ScriptCfg,
    "voice": VoiceCfg,
    "video": VideoCfg,
    "upload": UploadCfg,
}
CHOICES = {
    ("voice", "provider"): ("edge", "piper", "flite"),
    ("video", "format"): ("long", "short"),
    ("upload", "privacy"): ("private", "unlisted", "public"),
}


def load_config(path: Path) -> Config:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise PipelineError(f"Config file not found: {path}") from None
    except tomllib.TOMLDecodeError as e:
        raise PipelineError(f"{path} is not valid TOML: {e}") from None

    # Reject typos: a silently ignored "privcy" could publish something by mistake.
    if unknown := set(data) - set(SECTIONS):
        raise PipelineError(f"Unknown section(s) in {path}: {', '.join(sorted(unknown))}")
    built = {}
    for name, cls in SECTIONS.items():
        values = data.get(name, {})
        if unknown := set(values) - {f.name for f in fields(cls)}:
            raise PipelineError(f"Unknown key(s) in [{name}]: {', '.join(sorted(unknown))}")
        built[name] = cls(**values)
    cfg = Config(**built)
    for (section, key), allowed in CHOICES.items():
        if (value := getattr(getattr(cfg, section), key)) not in allowed:
            raise PipelineError(f"[{section}] {key} = {value!r}; use one of {', '.join(allowed)}")
    if cfg.video.fps not in (24, 25, 30, 50, 60):  # 48 kHz divides evenly by all of these
        raise PipelineError("[video] fps must be 24, 25, 30, 50 or 60")
    return cfg


# ---------------------------------------------------------------------- ffmpeg
def run_tool(args: list[str], cwd: Path | None = None) -> str:
    try:
        done = subprocess.run(args, cwd=cwd, capture_output=True, text=True, errors="replace")
    except FileNotFoundError:
        raise PipelineError(f"{args[0]} is not installed or not on PATH") from None
    if done.returncode:
        raise PipelineError(f"{args[0]} failed:\n{done.stderr.strip()[-2000:]}")
    return done.stdout


def ffmpeg(*args: object, out: Path, cwd: Path | None = None) -> Path:
    """Run ffmpeg, renaming into place only on success so a crash leaves no half file."""
    out = out.resolve()
    tmp = out.with_name(f"{out.stem}.part{out.suffix}")
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
    run_tool([*cmd, *map(str, args), str(tmp)], cwd=cwd)
    os.replace(tmp, out)
    return out


def duration(path: Path) -> float:
    out = run_tool(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)]
    )
    return float(out.strip())


FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
)


def find_font(cfg: Config) -> Path:
    if cfg.video.font_file:
        path = Path(cfg.video.font_file)
        if not path.is_file():
            raise PipelineError(f"[video] font_file not found: {path}")
        return path
    for candidate in FONT_CANDIDATES:
        if Path(candidate).is_file():
            return Path(candidate)
    raise PipelineError("No default font found; set [video] font_file to a .ttf file")
