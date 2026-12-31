"""Runs the steps in order. Each run has its own folder and can be resumed."""

from __future__ import annotations

import itertools
import json
import logging
import re
from datetime import datetime
from pathlib import Path

from . import render, script_writer, visuals, voice, youtube
from .common import Config, PipelineError, Script, duration, ffmpeg, run_tool

log = logging.getLogger(__name__)
RUNS = Path("runs")


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def preflight(cfg: Config, will_upload: bool) -> None:
    """Fail before spending money or time, not after."""
    if " ass " not in run_tool(["ffmpeg", "-hide_banner", "-filters"]):
        raise PipelineError("This ffmpeg build lacks libass; install a full ffmpeg build")
    run_tool(["ffprobe", "-version"])
    visuals.find_font(cfg)
    if cfg.video.music and not Path(cfg.video.music).is_file():
        raise PipelineError(f"[video] music not found: {cfg.video.music}")
    if will_upload:
        youtube.credentials()


def new_folder(name: str) -> Path:
    """Two runs started in the same second must not share a folder."""
    for n in itertools.count(1):
        folder = RUNS / (name if n == 1 else f"{name}-{n}")
        try:
            folder.mkdir(parents=True)
            return folder
        except FileExistsError:
            continue


def past_titles() -> list[str]:
    return [t for p in sorted(RUNS.glob("*/script.json")) if (t := read_json(p).get("title"))]


def load_script(path: Path) -> Script:
    try:
        return script_writer.validate_script(Script.model_validate_json(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as e:
        raise PipelineError(f"Cannot use script {path}: {e}") from e


def produce(cfg: Config, topic: str | None, script_file: Path | None, folder: Path | None) -> Path:
    """Create the video. Pass an existing `folder` to continue an interrupted run."""
    if folder:
        if not (folder / "state.json").exists():
            raise PipelineError(f"{folder} is not a run folder")
        state = read_json(folder / "state.json")
        cfg.video.format = state["format"]
        script = load_script(folder / "script.json")
    else:
        if script_file:
            script = load_script(script_file)
        else:
            log.info("[1/5] Writing script with %s", cfg.script.model)
            script = script_writer.write_script(cfg, topic, past_titles())
        slug = re.sub(r"[^a-z0-9]+", "-", script.title.lower()).strip("-")[:50] or "video"
        folder = new_folder(f"{datetime.now():%Y%m%d-%H%M%S}-{slug}")
        write_json(folder / "script.json", script.model_dump())
        state = {"format": cfg.video.format}
        write_json(folder / "state.json", state)
    log.info("Run folder: %s", folder)

    video = folder / "final.mp4"
    if video.exists():
        log.info("Video already rendered")
        return folder
    log.info("Title: %s (%d scenes)", script.title, len(script.scenes))
    work = folder / "work"
    work.mkdir(exist_ok=True)

    finder = visuals.VisualFinder(cfg, work)
    scenes = []
    for i, scene in enumerate(script.scenes):
        log.info("[2/5] Voice and [3/5] visuals: scene %d/%d", i + 1, len(script.scenes))
        audio, words = voice.synthesize(cfg, scene.narration, work / f"voice{i:02d}.wav")
        assets = finder.for_scene(i, scene.heading, scene.visual_queries)
        scenes.append(render.SceneMedia(scene.heading, audio, words, assets))

    if cfg.video.format == "long":
        background = None
        first = scenes[0].assets[0]
        if first.kind == "image":
            background = first.path
        elif first.kind == "video":
            background = ffmpeg("-ss", min(1, duration(first.path) / 2), "-i", first.path,
                                "-frames:v", 1, "-update", 1, out=work / "still.png")
        visuals.make_thumbnail(cfg, script.thumbnail_text or script.title, background,
                               folder / "thumbnail.jpg")

    log.info("[4/5] Rendering")
    starts = render.render(cfg, scenes, work, video)
    state["starts"] = starts
    state["credits"] = sorted({a.credit for s in scenes for a in s.assets if a.credit})
    write_json(folder / "state.json", state)
    log.info("Rendered %s (%.0fs)", video, duration(video))
    return folder


def publish(cfg: Config, folder: Path, publish_at: str | None, force: bool = False) -> str:
    state_file, video = folder / "state.json", folder / "final.mp4"
    state = read_json(state_file)
    if not video.exists() or "starts" not in state:
        raise PipelineError(f"{folder} has no finished video; run with --resume {folder} first")
    if state.get("video_id") and not force:
        raise PipelineError(f"Already uploaded: https://youtu.be/{state['video_id']} (--force to repeat)")
    if state.get("upload_started") and not force:
        raise PipelineError(
            "An earlier upload was cut off and may have reached YouTube. Check YouTube Studio; "
            "if the video is not there, repeat with --force."
        )
    script = load_script(folder / "script.json")
    long = state["format"] == "long"
    extra = []
    if long:
        extra.append(youtube.chapters([s.heading for s in script.scenes], state["starts"], duration(video)))
    if script.sources:
        extra.append("Sources:\n" + "\n".join(script.sources))
    if state.get("credits"):
        extra.append("Footage from Pexels by " + ", ".join(state["credits"]))
    metadata = youtube.build_metadata(cfg, script, extra, publish_at)

    log.info("[5/5] Uploading as %s", metadata["status"]["privacyStatus"])
    api = youtube.client()
    write_json(state_file, state | {"upload_started": True})
    try:
        video_id = youtube.upload_video(api, video, metadata)
    except youtube.UploadRejected:
        write_json(state_file, state)  # nothing was created, so a plain retry is safe
        raise
    write_json(state_file, state | {"video_id": video_id})
    thumbnail = folder / "thumbnail.jpg"
    youtube.upload_extras(cfg, api, video_id, thumbnail if long else None, folder / "captions.srt")
    url = f"https://youtu.be/{video_id}"
    log.info("Done: %s", url)
    return url
