"""The project's own clip opens the video, and its page follows where it is named.

The demo clip was the best device measured on 2026-12-25 and the least used:
the script asked for it blind, a `.webp` clip was never recognised, and the
opening was always a still page.
"""

from __future__ import annotations

import subprocess
import time

import pytest
from conftest import candidate, captions_from
from pydantic import ValidationError
from test_ad_format import ad_script, cfg

import main
from pipeline import extras
from pipeline.models import CueKind, DemoClip, Picture
from pipeline.scriptwriter import _build_prompt, _media_block
from pipeline.spec import build_spec, to_classic

CLIP = {"src": "d.mp4", "w": 900, "h": 506, "seconds": 12.0, "start": 0.5}
RAW = "https://raw.githubusercontent.com/o/r/HEAD"
HUD = {"kind": "hud", "items": [{"label": "x"}, {"label": "y"}]}


def spec_of(*cues, words, demo=CLIP, picture=None, opens=True):
    script = ad_script({"kind": "repo_card", "spoken_excerpt": "z y"}, *cues)
    return build_spec(
        candidate("acme/pixel-perch"), script, captions_from(words), 14.0, "v.wav", cfg(),
        screenshot_src="hero.png",
        demo=DemoClip(**demo) if demo else None,
        picture=Picture(**picture) if picture else None,
        open_on_clip=opens,
    )


def test_the_clip_opens_the_video_and_the_cover_keeps_the_page():
    spec = spec_of({"kind": "stat", "stat_value": "3 MB", "spoken_excerpt": "a b"}, words="z y a b")
    opening = spec.scenes[0]
    assert opening.demo.start == 0.5
    assert (opening.kind, opening.imageSrc) == (CueKind.SCREENSHOT, "hero.png")


def test_without_a_clip_the_page_opens_as_before():
    cue = {**HUD, "spoken_excerpt": "Pixel Perch is"}
    spec = spec_of(cue, words="z y Pixel Perch is", demo=None)
    assert spec.scenes[0].demo is None
    assert spec.scenes[1].kind is CueKind.HUD


def test_a_clip_that_cannot_open_still_shows_where_the_script_put_it():
    spec = spec_of({"kind": "demo", "spoken_excerpt": "a b"}, words="z y a b", opens=False)
    assert spec.scenes[0].demo is None
    assert spec.scenes[1].kind is CueKind.DEMO and spec.scenes[1].demo.start == 0.5


def test_the_page_comes_where_the_voice_names_the_tool():
    spec = spec_of(
        {"kind": "statement", "title": "No switch", "spoken_excerpt": "a b c"},
        {**HUD, "spoken_excerpt": "PixelPerch puts a"},
        {"kind": "demo", "spoken_excerpt": "e f g"},
        words="z y a b c PixelPerch puts a e f g",
    )
    kinds = [s.kind for s in spec.scenes[:4]]
    assert kinds == [CueKind.SCREENSHOT, CueKind.STATEMENT, CueKind.SCREENSHOT, CueKind.DEMO]
    assert spec.scenes[2].imageSrc == "hero.png" and spec.scenes[2].demo is None
    # The later clip carries on from where the opening left it.
    opened = spec.scenes[0].durationInFrames / spec.fps
    assert spec.scenes[3].demo.start == pytest.approx(0.5 + opened)


def test_a_long_page_beat_goes_back_to_the_clip():
    long = " ".join("abcdefghijklm")
    spec = spec_of(
        {**HUD, "spoken_excerpt": f"pixel perch {long}"},
        {"kind": "stat", "stat_value": "3", "spoken_excerpt": "n o p"},
        words=f"z y pixel perch {long} n o p",
    )
    opening, page, clip, stat = spec.scenes[:4]
    assert [s.kind for s in (page, clip, stat)] == [
        CueKind.SCREENSHOT, CueKind.DEMO, CueKind.STAT,
    ]
    assert page.durationInFrames == int(2.6 * spec.fps)
    assert clip.fromFrame == page.fromFrame + page.durationInFrames
    assert stat.fromFrame == clip.fromFrame + clip.durationInFrames
    assert clip.demo.start > opening.demo.start


def test_a_clip_that_is_used_up_starts_over():
    spec = spec_of(
        {"kind": "stat", "stat_value": "3", "spoken_excerpt": "a b"},
        {"kind": "demo", "spoken_excerpt": "e f"},
        words="z y a b e f", demo={**CLIP, "seconds": 3.5},
    )
    assert spec.scenes[2].demo.start == 0.5


def test_a_clip_right_after_the_opening_becomes_the_page():
    spec = spec_of({"kind": "demo", "spoken_excerpt": "a b"}, words="z y a b")
    assert spec.scenes[1].kind is CueKind.SCREENSHOT


@pytest.mark.parametrize(
    "cues",
    [
        # The beat argues, so it keeps its device.
        [{"kind": "bars", "spoken_excerpt": "pixel perch a",
          "items": [{"label": "a", "value": 1}, {"label": "b", "value": 2}]}],
        # The script already placed the page.
        [{**HUD, "spoken_excerpt": "pixel perch a"},
         {"kind": "screenshot", "spoken_excerpt": "b c"}],
        # Never named early.
        [{**HUD, "spoken_excerpt": "it does a"}],
    ],
)
def test_the_page_replaces_nothing_it_should_not(cues):
    words = "z y " + " ".join(c["spoken_excerpt"] for c in cues)
    spec = spec_of(*cues, words=words)
    assert [s.kind.value for s in spec.scenes[1 : 1 + len(cues)]] == [c["kind"] for c in cues]


def test_a_screen_cue_shows_its_picture_or_the_page():
    cue = {"kind": "screen", "picture": "app.png", "spoken_excerpt": "a b"}
    shown = spec_of(cue, words="z y a b", picture={"src": "s.png", "w": 1200, "h": 800})
    assert shown.scenes[1].picture.src == "s.png"
    assert spec_of(cue, words="z y a b").scenes[1].kind is CueKind.SCREENSHOT
    with pytest.raises(ValidationError, match="needs picture"):
        ad_script({"kind": "screen"})


def test_the_classic_fallback_drops_the_clip_and_the_picture():
    cue = {"kind": "screen", "picture": "app.png", "spoken_excerpt": "a b"}
    classic = to_classic(spec_of(cue, words="z y a b", picture={"src": "s", "w": 900, "h": 600}))
    assert all(s.demo is None and s.picture is None for s in classic.scenes)
    assert classic.scenes[1].kind is CueKind.SCREENSHOT


def test_webp_is_tried_after_what_surely_moves_and_decor_never():
    readme = (
        '<img src="docs/logo.gif"> ![](docs/film.webp) ![b](https://img.shields.io/x.gif)'
        ' ![build badge](https://x.io/a.gif) <img alt="d" src="docs/demo.gif">'
    )
    assert extras.demo_urls(readme, "o/r") == [f"{RAW}/docs/demo.gif", f"{RAW}/docs/film.webp"]
    assert extras.demo_urls('<img alt="Acme logo" src="a/hero.gif">', "o/r") == []
    told = '<img src="t.gif" alt="Six mods made by agents. It ends on the project logo.">'
    assert extras.demo_urls(told, "o/r") == [f"{RAW}/t.gif"]
    assert extras.demo_urls('<img data-src="l.gif" src="b.gif">', "o/r") == [f"{RAW}/b.gif"]
    # Part of a longer word is not decor.
    assert extras.demo_urls("![](silicons.gif)", "o/r") == [f"{RAW}/silicons.gif"]


def test_pictures_are_named_stills_with_their_text():
    readme = (
        '![Main  window](docs/app.png) <img alt="Settings" width="9" src="docs/set.webp">'
        ' <img src="docs/late.jpg" alt="After"> ![](docs/logo.png) ![](x.svg) ![](d.gif)'
        ' <video src="v.mp4"></video>'
    )
    assert [(p["name"], p["alt"]) for p in extras.pictures(readme, "o/r")] == [
        ("app.png", "Main window"), ("set.webp", "Settings"), ("late.jpg", "After"),
    ]


def test_the_writer_is_told_what_the_clip_shows():
    """A hook about Portal 2 was set over a clip of GTA V."""
    readme = '![x](a.png) <img src="docs/t.gif?raw=1" alt="Steve over\n Los Santos">'
    assert extras.clip_words(readme, "t.gif") == "Steve over Los Santos"
    assert extras.clip_words(readme, "") == "" == extras.clip_words(readme, "no.gif")
    prompt = _build_prompt(candidate("a/b"), cfg("ad"), clip="opens", clip_words="Steve over LS")
    assert "describes the clip as: Steve over LS" in prompt and "must not name" in prompt


def test_the_prompt_says_what_can_be_shown():
    with_clip = _media_block("opens", [{"name": "app.png", "alt": "Main", "url": "u"}])
    assert "opens the video" in with_clip and "- app.png (Main)" in with_clip
    without = _media_block("", [])
    assert "do not use a `demo`" in without and "no pictures" in without
    repo = candidate("a/b")
    assert "What can be shown\n" in _build_prompt(repo, cfg("ad"), clip="opens")
    assert "What can be shown\n" not in _build_prompt(repo, cfg("classic"), clip="opens")


def _webp(path, frames, size=(480, 270)):
    from PIL import Image, ImageDraw

    made = []
    for n in range(frames):
        im = Image.new("RGB", size, "white")
        if n >= frames // 3:
            draw = ImageDraw.Draw(im)
            for x in range(0, size[0], 40):
                draw.rectangle([x, 0, x + 20, 50 + n * 5], fill="black")
        made.append(im)
    more = {"save_all": True, "append_images": made[1:], "duration": 250} if frames > 1 else {}
    made[0].save(path, **more)


def _served(monkeypatch, files):
    def fake(url, raw):
        raw.write_bytes(files[url.rsplit("/", 1)[-1]].read_bytes())
        return True

    monkeypatch.setattr(extras, "_download", fake)


@pytest.fixture
def tools(tmp_path):
    found = extras._ffmpeg(tmp_path)
    if not found:
        pytest.skip("no system ffmpeg")
    return found


def test_a_moving_webp_becomes_the_clip_and_a_blank_start_is_skipped(tmp_path, monkeypatch, tools):
    _webp(tmp_path / "still.webp", 1)
    _webp(tmp_path / "film.webp", 30)
    _served(monkeypatch, {p.name: p for p in tmp_path.glob("*.webp")})
    readme = "![](still.webp) ![](film.webp)"
    meta = extras.fetch_demo(readme, "o/r", tmp_path, tmp_path)
    assert (meta["w"], meta["h"]) == (480, 270)
    assert meta["seconds"] == pytest.approx(7.5, abs=0.2)
    assert 2.0 <= meta["start"] <= 3.5
    subprocess.run([tools[1], str(tmp_path / "demo.mp4")], check=True, capture_output=True)
    assert not (tmp_path / "demo-source").exists()


def test_a_clip_of_title_cards_does_not_open_the_video(tmp_path, monkeypatch, tools):
    from PIL import Image, ImageDraw

    frames = []
    for n in range(24):
        im = Image.new("RGB", (480, 270), "white")
        ImageDraw.Draw(im).rectangle([200, 125, 280, 135 + n % 3], fill="black")
        frames.append(im)
    frames[0].save(tmp_path / "t.webp", save_all=True, append_images=frames[1:], duration=250)
    _served(monkeypatch, {"t.webp": tmp_path / "t.webp"})
    meta = extras.fetch_demo("![](t.webp)", "o/r", tmp_path, tmp_path)
    assert meta["start"] is None and main._clip_use(meta) == "later"
    assert main._clip_use({"file": "demo.mp4"}) == "later" and main._clip_use(None) == ""


def test_a_picture_is_fetched_by_name_and_one_that_would_not_read_is_not(tmp_path, monkeypatch):
    _webp(tmp_path / "app.webp", 1, (1200, 800))
    _webp(tmp_path / "tiny.webp", 1, (200, 100))
    _webp(tmp_path / "page.webp", 1, (700, 4000))
    _served(monkeypatch, {p.name: p for p in tmp_path.glob("*.webp")})
    readme = "![](app.webp) ![](tiny.webp) ![](page.webp)"
    get = lambda name: extras.fetch_picture(readme, "o/r", name, tmp_path)  # noqa: E731
    assert (get("app.webp")["w"], get("app.webp")["h"]) == (1200, 800)
    assert get("tiny.webp") is None
    assert get("page.webp") is None
    assert get("invented.png") is None


def test_a_converter_that_never_reads_is_stopped(tmp_path, monkeypatch):
    stub = tmp_path / "ffmpeg"
    stub.write_text("#!/bin/sh\nexec sleep 60\n")
    stub.chmod(0o755)
    _webp(tmp_path / "film.webp", 30)
    monkeypatch.setattr(extras, "CONVERT_TIMEOUT_SECONDS", 0.5)
    began = time.monotonic()
    with pytest.raises((RuntimeError, OSError)):
        extras._webp_to_mp4(tmp_path / "film.webp", tmp_path / "o.mp4", str(stub), None)
    assert time.monotonic() - began < 20


def test_the_page_beat_needs_the_whole_name():
    from pipeline.spec import _page_beat

    hud = {**HUD, "spoken_excerpt": "the exact cost"}
    assert _page_beat(ad_script(hud).visual_cues, "act") is None
    assert _page_beat(ad_script({**hud, "spoken_excerpt": "act runs it"}).visual_cues, "act") == 0
    twice = ad_script({"kind": "demo"}, {"kind": "screenshot"})
    assert _page_beat(twice.visual_cues, "act") == 0
