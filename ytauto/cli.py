"""Command line: python -m ytauto {auth,run,upload}"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from . import pipeline, youtube
from .common import PipelineError, load_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ytauto", description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("auth", help="sign in to YouTube (once)")

    publishing = argparse.ArgumentParser(add_help=False)
    publishing.add_argument("--privacy", choices=["private", "unlisted", "public"])
    publishing.add_argument("--publish-at", metavar="TIME", help="schedule, e.g. 2027-01-15T18:00+05:30")
    publishing.add_argument("--force", action="store_true", help="upload even if it may be a repeat")

    run = commands.add_parser("run", parents=[publishing], help="create a video and upload it")
    source = run.add_mutually_exclusive_group()
    source.add_argument("--topic", help="omit to let Claude pick one for your niche")
    source.add_argument("--script", type=Path, help="use your own script.json instead of Claude")
    source.add_argument("--resume", type=Path, metavar="RUN", help="continue an interrupted run")
    run.add_argument("--format", choices=["long", "short"])
    run.add_argument("--no-upload", action="store_true", help="stop once the video is rendered")

    upload = commands.add_parser("upload", parents=[publishing], help="upload a finished run")
    upload.add_argument("folder", type=Path)

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        if args.command == "auth":
            youtube.sign_in()
            print("Signed in to YouTube.")
            return 0
        cfg = load_config(args.config)
        if args.privacy:
            cfg.upload.privacy = args.privacy
        publish_at = youtube.parse_publish_at(args.publish_at) if args.publish_at else None
        if args.command == "upload":
            pipeline.publish(cfg, args.folder, publish_at, args.force)
            return 0
        if args.format:
            cfg.video.format = args.format
        pipeline.preflight(cfg, will_upload=not args.no_upload)
        folder = pipeline.produce(cfg, args.topic, args.script, args.resume)
        if not args.no_upload:
            pipeline.publish(cfg, folder, publish_at, args.force)
        return 0
    except PipelineError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Stopped. Continue later with: python -m ytauto run --resume <run folder>", file=sys.stderr)
        return 130
