"""
Testimony-bot image compositing service.

Endpoint:
    POST /compose
    Headers:
        X-API-Key: <API_KEY env var>
    Body (JSON):
    {
      "image_url": "https://.../photo.jpg",     # required - the submitted testimony image
      "frame": {                                 # optional
         "url": "https://.../frame.png",          # frame PNG with a transparent window, served as RGBA
         "window": [x, y, w, h]                   # pixel box inside the frame where the photo goes
      },
      "watermark": {                              # optional
         "type": "text",                          # "text" or "image"
         "text": "@mychannel",                    # for type "text"
         "position": "tile",                      # "tile" | "bottom-right" | "bottom-left" | "top-right" | "top-left" | "center"
         "opacity": 0.35,
         "font_size": 34,
         "color": "#FFFFFF",
         "file_url": "https://.../logo.png",      # for type "image"
         "scale": 0.18,                           # logo width as a fraction of final image width
         "margin": 24
      }
    }

Response:
    { "url": "https://<this-service>/files/<id>.png" }

Deploy notes: see README.md in this folder.
"""
import io
import os
import time
import uuid
import math
import threading

import requests
from fastapi import FastAPI, Request, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse
from PIL import Image, ImageDraw, ImageFont

API_KEY = os.environ.get("API_KEY", "")           # set this in your host's env vars
FILES_DIR = os.environ.get("FILES_DIR", "/tmp/testimony_files")
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "")  # e.g. https://your-service.onrender.com
FILE_TTL_SECONDS = 60 * 60  # delete generated files after 1 hour

os.makedirs(FILES_DIR, exist_ok=True)

app = FastAPI()
app.mount("/files", StaticFiles(directory=FILES_DIR), name="files")


def _cleanup_loop():
    while True:
        now = time.time()
        try:
            for fn in os.listdir(FILES_DIR):
                fp = os.path.join(FILES_DIR, fn)
                if os.path.isfile(fp) and now - os.path.getmtime(fp) > FILE_TTL_SECONDS:
                    os.remove(fp)
        except Exception:
            pass
        time.sleep(600)


threading.Thread(target=_cleanup_loop, daemon=True).start()


def _download_image(url: str) -> Image.Image:
    r = requests.get(url, timeout=20)
    r.raise_for_status()
    return Image.open(io.BytesIO(r.content)).convert("RGBA")


def _cover_resize_crop(img: Image.Image, target_w: int, target_h: int) -> Image.Image:
    """Resize+crop img to exactly fill target_w x target_h (like CSS background-size: cover)."""
    src_w, src_h = img.size
    src_ratio = src_w / src_h
    tgt_ratio = target_w / target_h
    if src_ratio > tgt_ratio:
        # source is wider -> scale by height, crop width
        new_h = target_h
        new_w = int(math.ceil(new_h * src_ratio))
    else:
        new_w = target_w
        new_h = int(math.ceil(new_w / src_ratio))
    resized = img.resize((new_w, new_h), Image.LANCZOS)
    left = (new_w - target_w) // 2
    top = (new_h - target_h) // 2
    return resized.crop((left, top, left + target_w, top + target_h))


def _load_font(size: int) -> ImageFont.FreeTypeFont:
    # DejaVuSans-Bold ships with Pillow's default font cache on most platforms.
    try:
        return ImageFont.truetype("DejaVuSans-Bold.ttf", size)
    except Exception:
        return ImageFont.load_default()


def _hex_to_rgba(color: str, opacity: float) -> tuple:
    color = color.lstrip("#")
    r = int(color[0:2], 16)
    g = int(color[2:4], 16)
    b = int(color[4:6], 16)
    a = int(max(0, min(1, opacity)) * 255)
    return (r, g, b, a)


def _apply_text_watermark(base: Image.Image, wm: dict) -> Image.Image:
    text = wm.get("text", "")
    if not text:
        return base
    opacity = float(wm.get("opacity", 0.35))
    font_size = int(wm.get("font_size", 34))
    color = _hex_to_rgba(wm.get("color", "#FFFFFF"), opacity)
    position = wm.get("position", "tile")
    font = _load_font(font_size)

    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    margin = int(wm.get("margin", 24))

    if position == "tile":
        # Repeated diagonal watermark across the whole image (classic testimony-screenshot style)
        tile = Image.new("RGBA", (400, 220), (0, 0, 0, 0))
        tdraw = ImageDraw.Draw(tile)
        tdraw.text((10, 90), text, font=font, fill=color)
        tile = tile.rotate(-28, expand=True)
        tw, th = tile.size
        for y in range(-th, base.size[1] + th, th):
            for x in range(-tw, base.size[0] + tw, tw):
                overlay.alpha_composite(tile, (x, y))
    else:
        bbox = draw.textbbox((0, 0), text, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        w, h = base.size
        anchor = {
            "bottom-right": (w - tw - margin, h - th - margin),
            "bottom-left": (margin, h - th - margin),
            "top-right": (w - tw - margin, margin),
            "top-left": (margin, margin),
            "center": ((w - tw) // 2, (h - th) // 2),
        }.get(position, (w - tw - margin, h - th - margin))
        draw.text(anchor, text, font=font, fill=color)

    return Image.alpha_composite(base, overlay)


def _apply_image_watermark(base: Image.Image, wm: dict) -> Image.Image:
    file_url = wm.get("file_url")
    if not file_url:
        return base
    logo = _download_image(file_url)
    scale = float(wm.get("scale", 0.18))
    opacity = float(wm.get("opacity", 0.85))
    margin = int(wm.get("margin", 24))
    position = wm.get("position", "bottom-right")

    w, h = base.size
    target_w = max(1, int(w * scale))
    target_h = max(1, int(logo.size[1] * (target_w / logo.size[0])))
    logo = logo.resize((target_w, target_h), Image.LANCZOS)

    if opacity < 1.0:
        alpha = logo.split()[3].point(lambda p: int(p * opacity))
        logo.putalpha(alpha)

    anchor = {
        "bottom-right": (w - target_w - margin, h - target_h - margin),
        "bottom-left": (margin, h - target_h - margin),
        "top-right": (w - target_w - margin, margin),
        "top-left": (margin, margin),
        "center": ((w - target_w) // 2, (h - target_h) // 2),
    }.get(position, (w - target_w - margin, h - target_h - margin))

    base.alpha_composite(logo, anchor)
    return base


@app.post("/compose")
async def compose(request: Request):
    if API_KEY:
        if request.headers.get("X-API-Key") != API_KEY:
            raise HTTPException(status_code=401, detail="bad api key")

    payload = await request.json()
    image_url = payload.get("image_url")
    if not image_url:
        raise HTTPException(status_code=400, detail="image_url required")

    photo = _download_image(image_url)

    frame_cfg = payload.get("frame")
    if frame_cfg and frame_cfg.get("url") and frame_cfg.get("window"):
        frame = _download_image(frame_cfg["url"])
        x, y, win_w, win_h = [int(v) for v in frame_cfg["window"]]

        # Auto-rotate: if the photo's orientation doesn't match the window's orientation,
        # rotate the photo 90 degrees so it fits the window's shape instead of being
        # aggressively cropped down to fit a mismatched aspect ratio.
        photo_is_landscape = photo.size[0] >= photo.size[1]
        window_is_landscape = win_w >= win_h
        if photo_is_landscape != window_is_landscape:
            photo = photo.rotate(-90, expand=True)

        fitted = _cover_resize_crop(photo, win_w, win_h)
        canvas = Image.new("RGBA", frame.size, (0, 0, 0, 0))
        canvas.paste(fitted, (x, y))
        canvas.alpha_composite(frame)
        result = canvas
    else:
        result = photo

    wm_cfg = payload.get("watermark")
    if wm_cfg:
        if wm_cfg.get("type") == "image":
            result = _apply_image_watermark(result, wm_cfg)
        else:
            result = _apply_text_watermark(result, wm_cfg)

    filename = f"{uuid.uuid4().hex}.png"
    filepath = os.path.join(FILES_DIR, filename)
    result.convert("RGB").save(filepath, "PNG")

    base_url = PUBLIC_BASE_URL or str(request.base_url).rstrip("/")
    return JSONResponse({"url": f"{base_url}/files/{filename}"})


@app.get("/health")
async def health():
    return {"ok": True}
