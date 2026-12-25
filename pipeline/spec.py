"""Assemble the renderer-agnostic video.json.

The key idea: scene durations are allocated proportionally to the *spoken
words* each cue accompanies, and the total is pinned to the real measured audio
duration. That is what makes it structurally impossible for the visuals to
drift out of sync with the voiceover, no matter how long Claude's script runs
or how fast the TTS voice reads it.
"""

from __future__ import annotations

import logging
import re
from datetime import date

from config import Settings
from pipeline.models import (
    Caption,
    CueKind,
    DemoClip,
    Picture,
    ReadmeSection,
    RepoCandidate,
    RepoMeta,
    Scene,
    StarPoint,
    VideoScript,
    VideoSpec,
    VisualCue,
)

log = logging.getLogger(__name__)

# Scenes drawn over the README hero, so they carry its image.
_ON_HERO = (CueKind.SCREENSHOT, CueKind.HUD, CueKind.GLASS)

# Every scene gets at least this long, or fast cuts become unreadable.
MIN_SCENE_SECONDS = 1.8


# How long the opening README hero holds. Still the longest scene in the video:
# it is the one shot the maintainer actually designed (logo, title lockup,
# badges), it carries the most information per second, and it needs time to be
# read rather than just glimpsed. Everything after it is ours.
#
# Trimmed from 7.0 because the hook overlay covers the first seconds of it, so
# the back half was a static image with nothing new arriving, at exactly the
# point a viewer decides whether to stay.
#
# Trimmed again from 5.5 on measured retention. Skip rate ran 64 to 80 percent
# across the first seven posts against a 30 to 40 percent average for the
# format, and the first cut was landing at 5.5 seconds, well after every one of
# those viewers had gone. It now lands at 4.0, which leaves the hero 1.6
# seconds alone after the hook clears at 2.4 and still gets the first cut in
# while some of the audience is left.
#
# There is a floor here worth knowing about. `renderer.COVER_FRAME` is 90, and
# the cover is rendered from the opening scene, so below 3.0 seconds the
# renderer clamps to the scene's last frame instead. It handles that, but the
# cover stops being the frame it was tuned on.
#
# A second effect, easy to miss: the audio starts at frame 0 while this holds,
# so every cue whose spoken boundary falls inside the intro gets pushed to the
# MIN_SCENE_SECONDS floor. At 5.5 that was flattening four or five scenes per
# video into 1.8 second slivers. A shorter intro gives them their real timings
# back.
INTRO_SECONDS = 4.0
# The ad format's intro is set by the voice instead, inside these bounds: long
# enough to read the hook, short enough that a slow first sentence does not
# hold the hero for a third of the video.
AD_INTRO_MIN_SECONDS = 2.5
AD_INTRO_MAX_SECONDS = 7.0

# Beats that describe the project, so the project page can stand in for one when
# the voice says the tool's name. A beat that argues (a comparison, a figure, a
# command) keeps its device.
_PAGE_CAN_REPLACE = (CueKind.DEMO, CueKind.HUD, CueKind.GLASS, CueKind.FILES, CueKind.REPO_CARD)
# How many beats after the opening the page may wait for the name.
_PAGE_WITHIN = 3
# How long the page is read for before a longer beat goes back to the clip.
_PAGE_SECONDS = 2.6
# A demo cue with less of the clip than this left starts it over.
_MIN_CLIP_LEFT_SECONDS = 1.5

# No scene should hold longer than this. Nothing enforces it, because a scene's
# length comes from how long its cue is spoken for and there is no second thing
# to cut to. It is the prompt's job: more cues and shorter excerpts. This is
# here so the render says when that failed rather than quietly shipping a ten
# second static hold.
MAX_SCENE_SECONDS = 5.5


def _cta_start_frame(
    captions: list[Caption], spoken_cta: str, fps: int
) -> int | None:
    """Where the appended ask starts being spoken, or None if unsure.

    The voice reads "Comment KEYWORD if you want the link", and that sentence
    is appended to the narration *after* the script is written, so no visual
    cue covers it. Without this, those seconds land on whichever scene happens
    to be last.

    That is what the long hold warning has actually been reporting. On
    `ayghri/i-have-adhd` the final scene held 8.5 seconds while the five before
    it sat on the 1.8 second floor, and roughly four of those seconds were the
    ask plus the tail. More cues would not have helped: no cue was ever going
    to be assigned to audio the model did not write.

    Returns None rather than guessing, because a boundary in the wrong place
    cuts a content scene in half, which is worse than the hold it is fixing.
    """
    wanted = _norm_words(spoken_cta)
    flat = [(w, c.startMs) for c in captions for w in _norm_words(c.text)]
    if len(wanted) < 3 or len(flat) <= len(wanted):
        return None

    # An exact suffix match does not survive the round trip. Whisper hears the
    # keyword as ordinary words -- IHAVEADHD comes back as "I have ADHD" -- so
    # the ask is anchored on its first word instead, and confirmed by how much
    # of the rest of it follows.
    anchor = wanted[0]
    idx = next((i for i in range(len(flat) - 1, -1, -1) if flat[i][0] == anchor), None)
    if idx is None or idx == 0:
        return None

    following = {w for w, _ in flat[idx:]}
    hits = sum(1 for w in wanted[1:] if w in following)
    if hits < max(2, (len(wanted) - 1) // 2):
        return None  # "comment" doing its ordinary job mid-sentence

    # The ask is the last thing said, so it starts near the end of the
    # transcript. Twice its own length is slack for the keyword arriving as
    # several words, and it is scale free where a fraction of the runtime is
    # not.
    if len(flat) - idx > 2 * len(wanted):
        return None

    return int(round(flat[idx][1] / 1000 * fps))


def _norm_words(text: str) -> list[str]:
    """Lowercase alphanumeric-only words, for matching script text against
    what Whisper actually heard. Punctuation and casing never survive the
    round trip through TTS and transcription, so both sides get stripped."""
    out = []
    for raw in text.split():
        w = re.sub(r"[^a-z0-9]", "", raw.lower())
        if w:
            out.append(w)
    return out


def _cue_starts_ms(cues: list, flat: list[tuple[str, float]]) -> list[float] | None:
    """The moment each cue's spoken_excerpt begins in the transcript, in order.

    None when any excerpt cannot be found, since a boundary guessed for one cue
    shifts every cue after it.
    """
    starts: list[float] = []
    cursor = 0
    for cue in cues:
        probe = _norm_words(cue.spoken_excerpt)[:4]
        if len(probe) < 2:
            return None  # too little to match on; not worth guessing
        found = -1
        for i in range(cursor, len(flat) - len(probe) + 1):
            if [w for w, _ in flat[i : i + len(probe)]] == probe:
                found = i
                break
        if found < 0:
            return None  # transcript diverged from the script; fall back
        starts.append(flat[found][1])
        cursor = found + 1
    return starts


def _flat_words(captions: list[Caption]) -> list[tuple[str, float]]:
    return [(w, c.startMs) for c in captions for w in _norm_words(c.text)]


def _align_to_captions(
    script: VideoScript,
    captions: list[Caption],
    total_frames: int,
    fps: int,
    start_frame: int,
) -> list[tuple[int, int]] | None:
    """Place each scene boundary at the moment its cue is actually spoken.

    Proportional allocation by word count is a decent guess, but words are not
    spoken at a uniform rate -- "ArgoCD" takes far longer than "on top" -- so
    scenes drift a few tenths of a second out of step with the narration. We
    already have exact per-word timings from Whisper, so use them: find where
    each cue's spoken_excerpt begins in the transcript and cut there.

    Returns None if the transcript can't be matched, so the caller can fall
    back to proportional allocation.
    """
    cues = script.visual_cues
    if not cues or not captions:
        return None

    cap_words = [(_norm_words(c.text), c.startMs) for c in captions]
    flat: list[tuple[str, float]] = [
        (w, ms) for words, ms in cap_words for w in words
    ]
    if not flat:
        return None

    # Where in the transcript does each cue (after the first) begin?
    boundaries_ms = _cue_starts_ms(cues[1:], flat)
    if boundaries_ms is None:
        return None

    # Convert to frames and enforce the minimum scene length.
    min_frames = int(MIN_SCENE_SECONDS * fps)
    end_frame = start_frame + total_frames
    # Audio starts at frame 0, so a caption timestamp maps straight to a frame.
    # (The screenshot intro overlaps the first seconds of narration by design,
    # which is why the first cue can start later than its excerpt is spoken.)
    starts = [start_frame]
    for ms in boundaries_ms:
        f = int(round(ms / 1000 * fps))
        # Monotonic, and never so tight that a scene is unreadable.
        starts.append(max(f, starts[-1] + min_frames))

    if starts[-1] + min_frames > end_frame:
        return None  # squeezed past the end; proportional handles this better

    return [
        (s, (starts[i + 1] if i + 1 < len(starts) else end_frame) - s)
        for i, s in enumerate(starts)
    ]


def _allocate_frames(
    script: VideoScript, total_frames: int, fps: int, start_frame: int = 0
) -> list[tuple[int, int]]:
    """Split the timeline across cues, weighted by spoken word count.

    Returns [(from_frame, duration_frames)] aligned with script.visual_cues.
    `total_frames` is the span available to the cues, and `start_frame` is
    where that span begins -- the screenshot intro occupies everything before.
    """
    cues = script.visual_cues
    if not cues:
        return []

    # Weight by the words spoken during each cue. Cues with no excerpt still
    # get a floor weight so they don't collapse to zero frames.
    weights = [max(len(c.spoken_excerpt.split()), 1) for c in cues]
    total_weight = sum(weights)

    min_frames = int(MIN_SCENE_SECONDS * fps)
    # If honouring the minimum would overflow the timeline, drop the minimum
    # and let everything scale down -- a too-short scene beats a video that
    # outruns its own audio.
    if min_frames * len(cues) > total_frames:
        min_frames = total_frames // len(cues)

    raw = [total_frames * w / total_weight for w in weights]
    durations = [max(int(r), min_frames) for r in raw]

    # Correct the rounding drift onto the longest scene, so the sum lands
    # exactly on total_frames.
    drift = total_frames - sum(durations)
    if drift:
        longest = max(range(len(durations)), key=lambda i: durations[i])
        durations[longest] = max(durations[longest] + drift, min_frames)

    out: list[tuple[int, int]] = []
    cursor = start_frame
    for d in durations:
        out.append((cursor, d))
        cursor += d
    return out


def _page_beat(cues: list[VisualCue], name: str) -> int | None:
    """Which beat shows the project page when the video opened on the clip.

    The clip says what the tool does and the page says where to get it, so the
    page belongs where the voice first names the tool. None when the script
    already asked for the page, or when that beat has something better to show.
    """
    if cues and cues[0].kind == CueKind.DEMO:
        return 0  # the clip is what just played
    if any(c.kind == CueKind.SCREENSHOT for c in cues):
        return None
    wanted = "".join(_norm_words(name.replace("-", " ").replace("_", " ")))
    for i, cue in enumerate(cues[:_PAGE_WITHIN]):
        words = _norm_words(cue.spoken_excerpt)
        # Whole words, joined: "PixelPerch" is said as one word or as two, and
        # a tool called act is not named by "the exact cost".
        runs = {"".join(words[a:b]) for a in range(len(words)) for b in range(a + 1, a + 6)}
        if wanted and wanted in runs:
            return i if cue.kind in _PAGE_CAN_REPLACE else None
    return None


def _clip_after(demo: DemoClip, seconds: float) -> DemoClip:
    """The same clip, carried on from where the opening left it."""
    at = demo.start + seconds
    return demo.model_copy(
        update={"start": at if demo.seconds - at >= _MIN_CLIP_LEFT_SECONDS else demo.start}
    )


def build_spec(
    repo: RepoCandidate,
    script: VideoScript,
    captions: list[Caption],
    audio_seconds: float,
    audio_src: str,
    cfg: Settings,
    on: date | None = None,
    screenshot_src: str | None = None,
    spoken_cta: str | None = None,
    page_src: str | None = None,
    page_aspect: float | None = None,
    sections: dict[str, ReadmeSection] | None = None,
    star_series: list[StarPoint] | None = None,
    demo: DemoClip | None = None,
    picture: Picture | None = None,
    open_on_clip: bool = False,
) -> VideoSpec:
    fps = cfg.fps
    # A short tail so the last word isn't clipped and the outro can breathe.
    total_frames = int(round((audio_seconds + 0.9) * fps))

    scenes: list[Scene] = []
    intro_frames = 0
    # The repo_card the ad format asks for as its opening beat, once dropped.
    opening_excerpt: str | None = None

    if screenshot_src:
        # The real README hero opens the video, under the hook overlay. Never
        # let it eat more than a third of the timeline on a very short script.
        intro_frames = min(int(INTRO_SECONDS * fps), total_frames // 3)
        scenes.append(
            Scene(
                kind=CueKind.SCREENSHOT,
                fromFrame=0,
                durationInFrames=intro_frames,
                imageSrc=screenshot_src,
            )
        )
        # The README hero already shows the repo name, description, language
        # and license, so a repo_card immediately after it is the same
        # information twice in a row. Drop it and give the time back.
        if script.visual_cues and script.visual_cues[0].kind == CueKind.REPO_CARD:
            opening_excerpt = script.visual_cues[0].spoken_excerpt
            script = script.model_copy(update={"visual_cues": script.visual_cues[1:]})
            log.info("Dropped leading repo_card: the README hero already covers it.")

    # The ad format's opening. The hook sits over the README hero, and the
    # first beat of the script plays under them rather than as a device: the
    # intro ends exactly where the next beat starts to be spoken, so every
    # device after it lands on its own words. A fixed intro that ended mid
    # sentence pushed each later scene back by the minimum scene length in
    # turn, which in the first render put every device a second and a half
    # behind the voice that describes it.
    if cfg.reel_format == "ad" and screenshot_src and script.visual_cues:
        # The opening beat is the repo_card dropped above, or, when the script
        # did not write one, whatever cue came first.
        under = [] if opening_excerpt is not None else script.visual_cues[:1]
        rest = script.visual_cues[len(under):]
        starts = _cue_starts_ms(rest, _flat_words(captions)) if rest else None
        if starts:
            first = int(round(starts[0] / 1000 * fps))
            lo, hi = int(AD_INTRO_MIN_SECONDS * fps), int(AD_INTRO_MAX_SECONDS * fps)
            intro_frames = max(lo, min(first, hi, total_frames // 3))
            scenes[0] = scenes[0].model_copy(update={"durationInFrames": intro_frames})
            script = script.model_copy(update={"visual_cues": rest})
            log.info("Ad intro runs %.1fs, under the first beat.", intro_frames / fps)

    # The project's own clip opens the video when it has one, and the page
    # follows where the voice names the tool. Demo clips were the best device
    # measured on 2026-12-25 (median 830 views against 238) and the still page
    # held the seconds that decide. The scene keeps its kind and its image: the
    # cover, the classic fallback and the hook all read those.
    if cfg.reel_format == "ad" and open_on_clip and scenes and demo:
        scenes[0] = scenes[0].model_copy(update={"demo": demo})
        page = _page_beat(script.visual_cues, repo.name)
        if page is not None:
            cues = list(script.visual_cues)
            cues[page] = cues[page].model_copy(update={"kind": CueKind.SCREENSHOT})
            script = script.model_copy(update={"visual_cues": cues})
        demo = _clip_after(demo, intro_frames / fps)
        log.info("Opening on the project's clip; the page is beat %s.", page)

    # Prefer real spoken timings; fall back to proportional word-count split if
    # the transcript can't be matched to the script (heavy mis-transcription,
    # or cues whose excerpts don't appear verbatim).
    allocations = _align_to_captions(
        script, captions, total_frames - intro_frames, fps, intro_frames
    )
    if allocations is None:
        log.info("Caption alignment unavailable; using proportional scene timing.")
        allocations = _allocate_frames(
            script, total_frames - intro_frames, fps, start_frame=intro_frames
        )
    else:
        log.info("Scenes aligned to spoken word timings.")

    # Give the spoken ask a scene of its own rather than leaving it on the back
    # of the last content beat. The README hero is what it cuts to when there
    # is one: it is the best looking thing in the video, it is on screen while
    # the CTA chip asks for the comment, and the video loops, so landing on the
    # frame it opens with makes the seam invisible.
    min_frames = int(MIN_SCENE_SECONDS * fps)
    outro: tuple[int, int] | None = None
    ask_frame: int | None = None
    if spoken_cta and allocations:
        cta_frame = _cta_start_frame(captions, spoken_cta, fps)
        if cta_frame is not None:
            start, duration = allocations[-1]
            kept, tail = cta_frame - start, start + duration - cta_frame
            # The ad format's end card starts at the ask, so it always splits
            # there: a last beat shorter than the minimum is a better trade
            # than an end card that never appears. The first real render lost
            # its end card to a 1.7 second last beat.
            floor = 1 if cfg.reel_format == "ad" else min_frames
            if kept >= floor and tail >= floor:
                allocations[-1] = (start, kept)
                outro = (cta_frame, tail)
                ask_frame = cta_frame
            else:
                log.info(
                    "The ask starts %.1fs in, too close to a boundary to split.",
                    cta_frame / fps,
                )

    # A static hold is where a viewer scrolls, so say when one got through.
    overlong = [
        round(d / fps, 1)
        for _, d in allocations + ([outro] if outro else [])
        if d > MAX_SCENE_SECONDS * fps
    ]
    if overlong:
        log.warning(
            "Scene(s) holding %s seconds, over the %.1fs guideline. The script "
            "gave too few cues for its length; more cues means more cuts.",
            ", ".join(str(x) for x in overlong), MAX_SCENE_SECONDS,
        )

    for cue, (from_frame, duration) in zip(script.visual_cues, allocations, strict=True):
        # A screenshot cue from the script names no image of its own; the one
        # image there is is the capture. Until 2026-09-26 it was passed nothing
        # either way, so every such cue rendered as an empty frame, and when it
        # opened the video the cover was an empty frame too. With no capture it
        # becomes the card, the same fallback the opening and the outro take.
        kind = cue.kind
        if kind == CueKind.SCREENSHOT and not screenshot_src:
            kind = CueKind.REPO_CARD
        # A readme cue whose block was not found keeps its kind and simply has
        # no section; the ad composition shows the hero in its place.
        section = (sections or {}).get(cue.readme_text or "") if kind == CueKind.README else None
        # The two devices whose data the pipeline fetches degrade rather than
        # draw nothing: a curve that could not be read becomes today's count,
        # and a README with no demo shows its hero.
        stat_value, stat_label = cue.stat_value, cue.stat_label
        if kind == CueKind.STARS and len(star_series or []) < 3:
            kind, stat_value, stat_label = CueKind.STAT, f"{repo.stars:,}", "GitHub stars"
        if kind == CueKind.DEMO and demo is None:
            kind = CueKind.SCREENSHOT if screenshot_src else CueKind.REPO_CARD
        if kind == CueKind.SCREEN and picture is None:
            kind = CueKind.SCREENSHOT if screenshot_src else CueKind.REPO_CARD
        scenes.append(
            Scene(
                kind=kind,
                fromFrame=from_frame,
                durationInFrames=duration,
                imageSrc=screenshot_src if kind in _ON_HERO else None,
                title=cue.title,
                subtitle=cue.subtitle,
                bullets=cue.bullets,
                code=cue.code,
                codeLanguage=cue.code_language,
                statValue=stat_value,
                statLabel=stat_label,
                diagramNodes=cue.diagram_nodes,
                items=cue.items,
                emphasis=cue.emphasis,
                section=section,
                series=(star_series or []) if kind == CueKind.STARS else [],
                demo=demo if kind == CueKind.DEMO else None,
                picture=picture if kind == CueKind.SCREEN else None,
            )
        )

    # A page beat that runs long goes back to the clip, unless a demo cue later
    # already does. The page is an address and two lines, read in under three
    # seconds, and the voice is by then saying what the tool does.
    if scenes and scenes[0].demo and demo and not any(s.demo for s in scenes[1:]):
        read = int(_PAGE_SECONDS * fps)
        at = next((i for i, s in enumerate(scenes) if i and s.kind == CueKind.SCREENSHOT), None)
        if at is not None and scenes[at].durationInFrames >= read + min_frames:
            page_scene = scenes[at]
            scenes[at : at + 1] = [
                page_scene.model_copy(update={"durationInFrames": read}),
                page_scene.model_copy(
                    update={
                        "kind": CueKind.DEMO,
                        "fromFrame": page_scene.fromFrame + read,
                        "durationInFrames": page_scene.durationInFrames - read,
                        "imageSrc": None,
                        "demo": demo,
                    }
                ),
            ]

    if outro:
        scenes.append(
            Scene(
                kind=CueKind.SCREENSHOT if screenshot_src else CueKind.REPO_CARD,
                fromFrame=outro[0],
                durationInFrames=outro[1],
                imageSrc=screenshot_src,
            )
        )

    spec = VideoSpec(
        slug=repo.slug,
        createdOn=on or date.today(),
        width=cfg.width,
        height=cfg.height,
        fps=fps,
        durationInFrames=total_frames,
        hook=script.hook,
        audioSrc=audio_src,
        # Both or neither. The renderer needs the aspect to know how far it may
        # scroll, so a page with no aspect is a page it would have to measure,
        # and it falls back to the framed hero instead of guessing.
        pageSrc=page_src if page_aspect else None,
        pageAspect=page_aspect if page_src else None,
        repo=RepoMeta(
            fullName=repo.full_name,
            owner=repo.owner,
            name=repo.name,
            stars=repo.stars,
            starsGainedToday=repo.stars_gained_today,
            language=repo.language,
            license=repo.license_spdx,
            url=repo.url,
        ),
        scenes=scenes,
        captions=captions,
        # Only when the ask got a scene of its own. Without that split there is
        # no frame where the video stops being about the repo and starts asking
        # for a comment, so there is nothing honest to cut at.
        ctaFromFrame=ask_frame,
        format=cfg.reel_format,
        hookEmphasis=script.hook_emphasis,
        endcardHandle=cfg.endcard_handle,
        endcardTagline=cfg.endcard_tagline,
    )

    log.info(
        "Spec: %d frames (%.1fs @ %dfps), %d scenes, %d caption words",
        total_frames, total_frames / fps, fps, len(scenes), len(captions),
    )
    return spec


def _classic_scene(scene: Scene, screenshot_src: str | None) -> Scene:
    """One ad scene as the nearest thing the classic renderer can draw.

    Lossy on purpose. This only runs when the ad composition failed to render,
    and the alternative there is no video at all, so a verdict drawn as two
    bullets is the right trade.
    """
    kind = scene.kind
    items = scene.items
    update: dict = {
        "items": [], "emphasis": [], "section": None, "demo": None, "picture": None
    }
    if kind is CueKind.STATEMENT:
        update |= {"kind": CueKind.BULLETS, "bullets": [scene.title or ""], "title": None}
    elif kind is CueKind.POSTER:
        update |= {"kind": CueKind.BULLETS}
    elif kind in (CueKind.VERDICT, CueKind.COMPARE, CueKind.BARS):
        update |= {
            "kind": CueKind.BULLETS,
            "bullets": [f"{i.label} {i.note}".strip()[:40] for i in items][:4],
        }
    elif kind is CueKind.COMMAND:
        update |= {"kind": CueKind.TERMINAL, "codeLanguage": "bash"}
    elif kind is CueKind.FILES:
        update |= {
            "kind": CueKind.CODE,
            "code": "\n".join(i.label for i in items),
            "codeLanguage": "text",
        }
    elif kind in (CueKind.README, CueKind.DEMO, CueKind.SCREEN):
        update |= (
            {"kind": CueKind.SCREENSHOT, "imageSrc": screenshot_src}
            if screenshot_src
            else {"kind": CueKind.REPO_CARD}
        )
    elif kind in (CueKind.METER, CueKind.HUD, CueKind.GLASS):
        update |= {
            "kind": CueKind.BULLETS,
            "imageSrc": None,
            "bullets": [f"{i.label} {i.note}".strip()[:40] for i in items][:4],
        }
    elif kind is CueKind.DIFF:
        update |= {"kind": CueKind.CODE, "codeLanguage": "diff"}
    elif kind is CueKind.STARS:
        last = scene.series[-1].v if scene.series else 0
        update |= {
            "kind": CueKind.STAT,
            "statValue": f"{last:,}",
            "statLabel": "GitHub stars",
            "series": [],
        }
    return scene.model_copy(update=update)


def to_classic(spec: VideoSpec) -> VideoSpec:
    """The same video as the classic `Reel` composition can render it.

    The ad format's fallback: same audio, captions and timings, scenes mapped
    onto the classic kinds. Nothing about the script is re-asked.
    """
    hero = next(
        (s.imageSrc for s in spec.scenes if s.kind is CueKind.SCREENSHOT and s.imageSrc), None
    )
    return spec.model_copy(
        update={
            "format": "classic",
            "scenes": [_classic_scene(s, hero) for s in spec.scenes],
        }
    )
