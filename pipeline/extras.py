"""The data the `stars`, `demo` and `screen` devices draw, fetched by the pipeline.

Neither comes from the model, which is the point of both. A star curve the
scriptwriter wrote would be an invented number on a chart, and a demo it
described would be a picture of something that does not exist. So the script
only asks for the device, and this module either finds the real thing or
returns nothing, in which case `spec.build_spec` degrades the scene to today's
star count or to the README hero.

Best effort, like the README hero and the README blocks: every failure here is
logged and returns None, because a missing curve must never cost a night.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import subprocess
import threading
from collections import Counter
from datetime import date
from pathlib import Path

import httpx

log = logging.getLogger(__name__)

# The largest download worth converting. A README GIF past this is usually a
# screen recording of minutes, and the frame only holds a few seconds of it.
MAX_DEMO_BYTES = 40 * 1024 * 1024
# How much of the demo is kept. It opens the video for about four seconds and a
# demo cue later carries on from there, so this holds both without staging a
# file the render has to seek through.
DEMO_SECONDS = 12
# What the opening needs left of the clip, and how much of the frame has to hold
# something for the video to open there. See `_opening_start`.
OPENING_SECONDS = 4
MIN_OPENING_BUSY = 0.12
# Narrower than this is an icon or a badge, not a demo.
MIN_DEMO_WIDTH = 400

# A markdown image, an HTML img or video, or a bare user-attachments link,
# which is how GitHub embeds an uploaded video in a README.
_MEDIA = re.compile(
    r"""(?:!\[(?P<alt>[^\]]*)\]\(\s*<?(?P<md>[^)\s>]+)"""
    r"""|<(?P<tag>img|video|source)\b[^>]*?\ssrc\s*=\s*["'](?P<html>[^"']+)["'](?P<rest>[^>]*)"""
    r"""|(?P<bare>https://github\.com/user-attachments/assets/[0-9a-f-]{36}))""",
    re.IGNORECASE,
)
_MOTION = re.compile(r"\.(gif|mp4|webm|mov)(\?|#|$)", re.IGNORECASE)
_WEBP = re.compile(r"\.webp(\?|#|$)", re.IGNORECASE)
# What a README shows that is not the product. The clip opens the video, so a
# spinning logo here would be the first thing a viewer sees.
_DECOR_HOST = re.compile(
    r"shields\.io|badge\.|badgen|/badges?/|trendshift\.io|star-history|contrib\.rocks|opencollective\.com"
    r"|buymeacoffee|ko-fi\.com|producthunt\.com|hellogithub|komarev|readme-typing",
    re.IGNORECASE,
)
_DECOR_NAME = re.compile(
    r"(?<![a-z])(logos?|icons?|favicon|badges?|banners?|avatars?|sponsors?|wordmark|divider"
    r"|qr ?code|wechat|alipay|donate|star ?history)(?![a-z])",
    re.IGNORECASE,
)
# An alt text longer than this describes the picture rather than naming it.
MAX_LABEL_WORDS = 5
# How many pictures the script is offered. A gallery README has forty.
MAX_PICTURES = 8
# Smaller than this is a thumbnail, and scaled up it is mush.
MIN_PICTURE_WIDTH, MIN_PICTURE_HEIGHT = 600, 300
# A phone screenshot is about 2.2 times as tall as wide. A whole page is more,
# and fitted to the frame it is a strip nobody can read.
MAX_PICTURE_TALL = 2.4
# More than this is not a README picture, it is a way to fill the memory.
MAX_PIXELS = 40_000_000
CONVERT_TIMEOUT_SECONDS = 180


def star_series(history_path: Path, full_name: str, stars: int, run_dir: Path) -> list[dict]:
    """The repo's star count from this account's own nightly snapshots.

    GitHub stopped listing stargazers in 2026: the REST list answers 404 with
    any token and GraphQL reports a total of zero, so the star-history.com
    sampling trick is gone. The snapshot job has recorded every candidate's
    count each night since August, which is a shorter window and a real one.
    Cached as `stars.json` so a resume draws the curve it drew the first time.
    """
    path = run_dir / "stars.json"
    if path.exists():
        try:
            return json.loads(path.read_text())
        except ValueError:
            pass
    from sources.github import StarHistory

    series = [{"t": t, "v": v} for t, v in StarHistory(history_path).series(full_name)]
    today = date.today().isoformat()
    if stars and series and series[-1]["t"] < today:
        series.append({"t": today, "v": stars})
    path.write_text(json.dumps(series))
    return series


def _absolute(url: str, full_name: str) -> str:
    """A README link as the address of the file itself."""
    if url.startswith("//"):
        url = "https:" + url
    elif not url.startswith("http"):
        # Whole "./", "../" and "/" steps only: the dot of ".github/" is part of the name.
        path = re.sub(r"^(?:\.{0,2}/)+", "", url)
        url = f"https://raw.githubusercontent.com/{full_name}/HEAD/{path}"
    # A blob link is the HTML page about the file; raw is the file.
    return re.sub(r"https://github\.com/([^/]+/[^/]+)/blob/", r"https://github.com/\1/raw/", url)


def _alt(m: re.Match[str]) -> str:
    """The text beside a README picture, in either markup."""
    hit = re.search(r"""\balt\s*=\s*["']([^"']*)["']""", m.group(0)) if m.group("tag") else None
    return " ".join((hit.group(1) if hit else m.group("alt") or "").split())


def _decor(url: str, alt: str = "") -> bool:
    """A badge, a logo or a chart: a picture of nothing the tool does.

    Only a short alt text names the picture. A long one describes what happens
    in it, and "it ends on the logo" cost universal-modder its clip.
    """
    name = url.split("?")[0].split("#")[0].rsplit("/", 1)[-1]
    label = alt if len(alt.split()) <= MAX_LABEL_WORDS else ""
    return bool(_DECOR_HOST.search(url) or _DECOR_NAME.search(name) or _DECOR_NAME.search(label))


def demo_urls(readme: str, full_name: str) -> list[str]:
    """The README's moving images as absolute URLs, the ones to try first first.

    A `.webp` is a still picture or a clip and only its bytes say which, so
    those come after everything whose name already says it moves. PixelPerch
    and Filee both had one, and both went out without it on 2026-12-25.
    """
    sure: list[str] = []
    maybe: list[str] = []
    for m in _MEDIA.finditer(readme or ""):
        url = m.group("md") or m.group("html") or m.group("bare")
        if not url or _decor(url, _alt(m)):
            continue
        # A video tag is a demo whatever its URL ends in: an uploaded video is a
        # user-attachments link with no extension at all.
        tag = (m.group("tag") or "").lower()
        if m.group("bare") or tag in ("video", "source") or _MOTION.search(url):
            sure.append(_absolute(url, full_name))
        elif _WEBP.search(url):
            maybe.append(_absolute(url, full_name))
    return list(dict.fromkeys(sure))[:2] + list(dict.fromkeys(maybe))[:3]


def clip_words(readme: str, name: str) -> str:
    """What the README says its clip shows, by the clip's file name. "" if nothing."""
    for m in _MEDIA.finditer(readme):
        url = m.group("md") or m.group("html") or m.group("bare") or ""
        if name and url.split("?")[0].rsplit("/", 1)[-1] == name:
            return _alt(m)[:400]
    return ""


def pictures(readme: str, full_name: str) -> list[dict[str, str]]:
    """The README's still pictures that may show the product, for a screen cue.

    `name` is what the script picks one by, and the pipeline fetches that one
    only. Whether it is large enough to show is known after the download.
    """
    found: dict[str, dict[str, str]] = {}
    for m in _MEDIA.finditer(readme or ""):
        tag = (m.group("tag") or "").lower()
        url = m.group("md") or m.group("html")
        if not url or tag in ("video", "source") or _MOTION.search(url):
            continue
        alt = _alt(m)
        if _decor(url, alt) or re.search(r"\.svg(\?|#|$)", url, re.IGNORECASE):
            continue
        name = url.split("?")[0].split("#")[0].rsplit("/", 1)[-1]
        found.setdefault(name, {"name": name, "alt": alt[:80], "url": _absolute(url, full_name)})
    return list(found.values())[:MAX_PICTURES]


def _ffmpeg(video_dir: Path) -> tuple[str, str, dict[str, str] | None] | None:
    """ffmpeg, ffprobe and the environment to run them in.

    The system's pair if there is one, else the pair Remotion ships with. Those
    load their codecs from the directory they sit in and abort without it on
    the loader path, which is a SIGABRT rather than an error message.
    """
    sys_ff, sys_fp = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if sys_ff and sys_fp:
        return sys_ff, sys_fp, None
    for d in sorted((video_dir / "node_modules" / "@remotion").glob("compositor-*")):
        ff, fp = d / "ffmpeg", d / "ffprobe"
        if ff.exists() and fp.exists():
            env = {**os.environ, "DYLD_LIBRARY_PATH": str(d), "LD_LIBRARY_PATH": str(d)}
            return str(ff), str(fp), env
    return None


def signed_attachment(url: str, full_name: str, token: str) -> str:
    """The signed address GitHub serves an uploaded README video from.

    A `user-attachments/assets/<id>` link answers 404 to anything but a browser
    session; the README rendered through the API carries the same asset as a
    `private-user-images` URL with a short-lived token, which downloads. The
    original is returned when the render does not hold it.
    """
    m = re.search(r"user-attachments/assets/([0-9a-f-]{36})", url)
    if not m:
        return url
    headers = {"Accept": "application/vnd.github.html+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        html = httpx.get(
            f"https://api.github.com/repos/{full_name}/readme", headers=headers, timeout=30
        ).text
    except httpx.HTTPError:
        return url
    signed = re.search(
        rf'https://private-user-images\.githubusercontent\.com/[^"\s]*{m.group(1)}[^"\s]*', html
    )
    return signed.group(0).replace("&amp;", "&") if signed else url


def fetch_demo(
    readme: str, full_name: str, run_dir: Path, video_dir: Path, token: str = ""
) -> dict | None:
    """Download the README's demo and convert it to a short silent mp4.

    Cached as `demo.mp4` with `demo.json` beside it. Returns the json, or None
    when there is no demo, it is too big, too small, or will not convert.
    """
    meta_path, out = run_dir / "demo.json", run_dir / "demo.mp4"
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text())
            return meta if meta and out.exists() else None
        except ValueError:
            pass
    meta = _fetch_demo(readme, full_name, run_dir, video_dir, out, token)
    # Recorded either way, so a resume does not download it again.
    meta_path.write_text(json.dumps(meta))
    return meta


def _download(url: str, raw: Path) -> bool:
    """Stream one file to disk. False when it is over the size worth having."""
    with httpx.stream("GET", url, follow_redirects=True, timeout=60) as resp:
        resp.raise_for_status()
        size = 0
        with raw.open("wb") as f:
            for chunk in resp.iter_bytes():
                size += len(chunk)
                if size > MAX_DEMO_BYTES:
                    log.info("%s is over %d MB", url, MAX_DEMO_BYTES >> 20)
                    return False
                f.write(chunk)
    return True


def is_webp(head: bytes) -> bool:
    return head[:4] == b"RIFF" and head[8:12] == b"WEBP"


def is_animated_webp(head: bytes) -> bool:
    """The animation flag of the extended header, which every moving WebP has."""
    return is_webp(head) and head[12:16] == b"VP8X" and len(head) > 20 and bool(head[20] & 0x02)


_ENCODE = [
    "-an", "-vf", "scale='trunc(min(1080,iw)/2)*2':-2", "-r", "30", "-c:v", "libx264",
    "-pix_fmt", "yuv420p", "-crf", "20", "-movflags", "+faststart",
]


def _webp_to_mp4(raw: Path, out: Path, ffmpeg: str, env: dict[str, str] | None) -> None:
    """ffmpeg cannot read an animated WebP, so Pillow reads it and ffmpeg encodes.

    The frames go over as PNG because Remotion's build has no raw video input.
    The timer is what keeps this from costing a night: a write to a pipe nobody
    reads blocks for ever, and this runs before the script on every video.
    """
    from PIL import Image

    fps = 30
    cmd = [
        ffmpeg, "-y", "-loglevel", "error", "-f", "image2pipe", "-c:v", "png",
        "-framerate", str(fps), "-i", "-", *_ENCODE, str(out),
    ]
    with Image.open(raw) as im:
        if im.width * im.height > MAX_PIXELS:
            raise ValueError(f"{im.width}x{im.height} is too large to decode")
        size = (min(1080, im.width), round(im.height * min(1080, im.width) / im.width))
        proc = subprocess.Popen(  # noqa: S603 - argv list, no shell
            cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=env,
        )
        assert proc.stdin is not None
        timer = threading.Timer(CONVERT_TIMEOUT_SECONDS, proc.kill)
        timer.start()
        try:
            written, until = 0, 0.0
            for n in range(im.n_frames):
                im.seek(n)
                frame = im.convert("RGBA").resize(size)
                ground = Image.new("RGBA", size, (13, 17, 23, 255))
                buf = io.BytesIO()
                Image.alpha_composite(ground, frame).convert("RGB").save(
                    buf, "PNG", compress_level=1
                )
                # Browsers hold a frame with no duration for a tenth of a second.
                until += (im.info.get("duration") or 100) / 1000
                while written < min(until, DEMO_SECONDS) * fps:
                    proc.stdin.write(buf.getvalue())
                    written += 1
                if until >= DEMO_SECONDS:
                    break
            proc.stdin.close()
            code = proc.wait()
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        finally:
            timer.cancel()
    if code:
        raise RuntimeError(f"ffmpeg exited {code} on an animated WebP")


def _opening_start(
    clip: Path, seconds: float, ffmpeg: str, env: dict[str, str] | None
) -> float | None:
    """Where in the clip the video can open, or None when nowhere is good enough.

    The clip holds the second that decides, and many start on a title card or an
    empty terminal. Four times a second, this counts how much of the middle of
    the frame differs from its commonest shade: a title on a page is under a
    tenth, an app window a fifth or more. The first moment that stays full for a
    second is the start. None leaves the project page as the opening, which is
    also the answer when it cannot be measured.
    """
    w, h, rate = 64, 36, 4
    try:
        raw = subprocess.run(  # noqa: S603 - argv list, no shell
            [
                ffmpeg, "-loglevel", "error", "-i", str(clip), "-r", str(rate), "-vf",
                f"crop=iw*0.84:ih*0.84,scale={w}:{h},format=gray",
                # Raw frames through the image pipe: Remotion's build has no rawvideo output.
                "-c:v", "rawvideo", "-f", "image2pipe", "-",
            ],
            check=True, capture_output=True, timeout=60, env=env,
        ).stdout
    except Exception as exc:  # noqa: BLE001 - the page opens instead
        log.info("Could not look for an opening in %s: %s", clip, exc)
        return None
    size = w * h
    full: list[bool] = []
    for i in range(0, len(raw) - size + 1, size):
        shades = Counter(v // 8 for v in raw[i : i + size])
        common = shades.most_common(1)[0][0]
        busy = sum(n for shade, n in shades.items() if abs(shade - common) > 1) / size
        full.append(busy >= MIN_OPENING_BUSY)
    last = max(0, int((seconds - OPENING_SECONDS) * rate))
    for i in range(min(last + 1, len(full))):
        if all(full[i : i + rate]):
            return i / rate
    return None


def _fetch_demo(
    readme: str, full_name: str, run_dir: Path, video_dir: Path, out: Path, token: str
) -> dict | None:
    urls = demo_urls(readme, full_name)
    tools = _ffmpeg(video_dir)
    if not urls or not tools:
        log.info("No demo for %s (%s)", full_name, "none in README" if not urls else "no ffmpeg")
        return None
    for url in urls:
        signed = signed_attachment(url, full_name, token)
        meta = _convert_demo(signed, full_name, run_dir, out, tools)
        if meta:
            return meta
        out.unlink(missing_ok=True)
    return None


def _convert_demo(
    url: str,
    full_name: str,
    run_dir: Path,
    out: Path,
    tools: tuple[str, str, dict[str, str] | None],
) -> dict | None:
    ffmpeg, ffprobe, env = tools
    raw = run_dir / "demo-source"
    try:
        if not _download(url, raw):
            return None
        with raw.open("rb") as f:
            head = f.read(32)
        if is_animated_webp(head):
            _webp_to_mp4(raw, out, ffmpeg, env)
        elif is_webp(head):
            return None  # a still picture
        else:
            subprocess.run(  # noqa: S603 - argv list, no shell
                [
                    ffmpeg, "-y", "-loglevel", "error", "-i", str(raw), "-t", str(DEMO_SECONDS),
                    *_ENCODE, str(out),
                ],
                check=True, capture_output=True, timeout=180, env=env,
            )
        probe = json.loads(
            subprocess.run(  # noqa: S603 - argv list, no shell
                [
                    ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
                    "stream=width,height:format=duration", "-of", "json", str(out),
                ],
                check=True, capture_output=True, text=True, timeout=30, env=env,
            ).stdout
        )
        w, h = probe["streams"][0]["width"], probe["streams"][0]["height"]
        seconds = float(probe["format"]["duration"])
    except Exception as exc:  # noqa: BLE001 - a demo is optional
        log.warning("Demo for %s could not be fetched or converted: %s", full_name, exc)
        return None
    finally:
        raw.unlink(missing_ok=True)
    if w < MIN_DEMO_WIDTH or seconds < 1:
        log.info("Demo for %s is %dx%d, %.1fs; too small to show", full_name, w, h, seconds)
        return None
    start = _opening_start(out, seconds, ffmpeg, env)
    log.info("Demo for %s: %dx%d, %.1fs, opening at %s, %s", full_name, w, h, seconds, start, url)
    return {
        "file": out.name, "w": w, "h": h, "seconds": round(seconds, 2), "start": start,
        "name": url.split("?")[0].rsplit("/", 1)[-1],
    }


def fetch_picture(
    readme: str, full_name: str, name: str, run_dir: Path, token: str = ""
) -> dict | None:
    """One README picture by name, as a png beside the run. None shows the hero.

    Cached as `screen.png` with `screen.json`. A name the README does not hold
    is None: the script picks from a list, and an invented name gets nothing.
    """
    meta_path, out = run_dir / "screen.json", run_dir / "screen.png"
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text())
            if meta.get("name") == name:
                return meta if meta.get("file") and out.exists() else None
        except (ValueError, AttributeError):
            pass
    meta = _fetch_picture(readme, full_name, name, run_dir, out, token)
    meta_path.write_text(json.dumps({"name": name, **(meta or {})}))
    return meta


def _fetch_picture(
    readme: str, full_name: str, name: str, run_dir: Path, out: Path, token: str
) -> dict | None:
    hit = next((p for p in pictures(readme, full_name) if p["name"] == name), None)
    if not hit:
        log.info("No picture %r for %s", name, full_name)
        return None
    raw = run_dir / "screen-source"
    try:
        from PIL import Image

        if not _download(signed_attachment(hit["url"], full_name, token), raw):
            return None
        with Image.open(raw) as im:
            w, h = im.size
            if w < MIN_PICTURE_WIDTH or h < MIN_PICTURE_HEIGHT or h > w * MAX_PICTURE_TALL:
                log.info("Picture %s is %dx%d; it would not read on a phone", name, w, h)
                return None
            if w * h > MAX_PIXELS:
                log.info("Picture %s is %dx%d; too large to decode", name, w, h)
                return None
            shown = im.convert("RGBA")
            shown.thumbnail((1840, 1840))
            shown.save(out)
            w, h = shown.size
    except Exception as exc:  # noqa: BLE001 - a picture is optional
        log.warning("Picture %s of %s could not be fetched: %s", name, full_name, exc)
        out.unlink(missing_ok=True)
        return None
    finally:
        raw.unlink(missing_ok=True)
    return {"name": name, "file": out.name, "w": w, "h": h}
