"""Step 3: stock footage from Pexels, generated title cards, and the thumbnail."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

import requests
from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageOps

from .common import Config, PipelineError, find_font

log = logging.getLogger(__name__)
PEXELS = "https://api.pexels.com"
PALETTES = [
    ((22, 26, 64), (110, 44, 160)),
    ((8, 48, 66), (16, 130, 120)),
    ((60, 16, 50), (190, 60, 70)),
    ((20, 30, 50), (50, 90, 170)),
]


@dataclass
class Asset:
    path: Path
    kind: str  # video | image | card
    credit: str = ""


class VisualFinder:
    def __init__(self, cfg: Config, folder: Path):
        self.cfg, self.folder = cfg, folder
        self.used: set[str] = set()
        self.session = requests.Session()
        self.key = os.environ.get("PEXELS_API_KEY", "")
        if self.key:
            self.session.headers["Authorization"] = self.key
        else:
            log.warning("PEXELS_API_KEY is not set: using plain title cards instead of footage")

    def for_scene(self, index: int, heading: str, queries: list[str]) -> list[Asset]:
        found = []
        if self.key:
            for query in queries[:4]:
                if asset := self._search(query, "video") or self._search(query, "image"):
                    found.append(asset)
                else:
                    log.warning("No footage found for %r", query)
        return found or [self._card(index, heading)]

    def _get(self, url: str, **kwargs) -> requests.Response:
        try:
            response = self.session.get(url, timeout=60, **kwargs)
            response.raise_for_status()
            return response
        except requests.HTTPError as e:
            if e.response.status_code in (401, 403):
                raise PipelineError("Pexels rejected PEXELS_API_KEY") from None
            raise PipelineError(f"Pexels error: {e}") from e
        except requests.RequestException as e:
            raise PipelineError(f"Could not reach Pexels: {e}") from e

    def _search(self, query: str, kind: str) -> Asset | None:
        width, height = self.cfg.video.size
        params = {
            "query": query,
            "per_page": 15,
            "orientation": "portrait" if height > width else "landscape",
        }
        path = "/v1/videos/search" if kind == "video" else "/v1/search"
        data = self._get(PEXELS + path, params=params).json()
        for item in data["videos" if kind == "video" else "photos"]:
            key = f"{kind}-{item['id']}"
            if key in self.used:
                continue
            if kind == "video":
                link, author = pick_file(item["video_files"], width, height), item["user"]["name"]
            else:
                link, author = item["src"]["large2x"], item["photographer"]
            if not link:
                continue
            self.used.add(key)
            out = self.folder / f"{key}.{'mp4' if kind == 'video' else 'jpg'}"
            if not out.exists():
                self._download(link, out)
            return Asset(out, kind, author)
        return None

    def _download(self, url: str, out: Path) -> None:
        tmp = out.with_suffix(".part")
        # A bare request: the API key must not be sent to the file host.
        try:
            with requests.get(url, stream=True, timeout=60) as response:
                response.raise_for_status()
                with tmp.open("wb") as f:
                    for chunk in response.iter_content(1 << 20):
                        f.write(chunk)
        except requests.RequestException as e:
            raise PipelineError(f"Footage download failed: {e}") from e
        tmp.replace(out)

    def _card(self, index: int, heading: str) -> Asset:
        out = self.folder / f"card-{index:02d}.png"
        size = self.cfg.video.size
        image = gradient(size, *PALETTES[index % len(PALETTES)])
        box = (size[0] * 0.12, size[1] * 0.2, size[0] * 0.88, size[1] * 0.68)
        draw_fitted(image, heading, box, find_font(self.cfg), max_size=min(size) // 7)
        image.save(out)
        return Asset(out, "card")


def pick_file(files: list[dict], width: int, height: int) -> str | None:
    """Smallest file that covers the frame, else the largest one available."""
    files = [f for f in files if f.get("width") and f.get("height")]
    files.sort(key=lambda f: f["width"] * f["height"])
    for f in files:
        if f["width"] >= width and f["height"] >= height:
            return f["link"]
    return files[-1]["link"] if files else None


# --------------------------------------------------------------------- drawing
def gradient(size: tuple[int, int], top: tuple, bottom: tuple) -> Image.Image:
    mask = Image.linear_gradient("L").resize(size)
    return Image.composite(Image.new("RGB", size, bottom), Image.new("RGB", size, top), mask)


def wrap(text: str, font: ImageFont.FreeTypeFont, width: float) -> list[str]:
    lines: list[str] = []
    for word in text.split():
        if lines and font.getlength(f"{lines[-1]} {word}") <= width:
            lines[-1] += f" {word}"
        else:
            lines.append(word)
    return lines


def draw_fitted(image: Image.Image, text: str, box: tuple, font_file: Path, max_size: int) -> None:
    """Draw centred, outlined text at the largest size that fits the box."""
    draw = ImageDraw.Draw(image)
    left, top, right, bottom = box
    for size in range(max_size, 11, -4):
        font = ImageFont.truetype(str(font_file), size)
        block = "\n".join(wrap(text, font, right - left))
        stroke = max(2, size // 14)
        style = dict(font=font, align="center", spacing=size // 5, stroke_width=stroke)
        x0, y0, x1, y1 = draw.multiline_textbbox((0, 0), block, **style)
        if x1 - x0 <= right - left + 2 * stroke and y1 - y0 <= bottom - top:
            break
    x = (left + right - (x1 - x0)) / 2 - x0
    y = (top + bottom - (y1 - y0)) / 2 - y0
    draw.multiline_text((x, y), block, fill="white", stroke_fill="black", **style)


def make_thumbnail(cfg: Config, text: str, background: Path | None, out: Path) -> Path:
    size = (1280, 720)
    if background:
        image = ImageOps.fit(Image.open(background).convert("RGB"), size)
        image = ImageEnhance.Brightness(ImageEnhance.Color(image).enhance(1.3)).enhance(0.55)
    else:
        image = gradient(size, *PALETTES[0])
    draw_fitted(image, text.upper(), (70, 60, 1210, 660), find_font(cfg), max_size=200)
    image.save(out, quality=90)
    return out
