"""Talking to the DM gateway from the Mac.

Two calls at publish time. The cover goes up first, because Meta fetches
`cover_url` when the container is created and cannot read a local path. The post
is registered afterwards, because the media id does not exist until the publish
succeeds.

**Everything here is best effort and returns rather than raises.** That is the
same rule `render_covers` and `copy_to_clipboard` follow, and the opposite of
`publish_reel`, which raises because a half-finished upload is worth stopping
on. A cluster that is down must never fail a publish that already produced a
video: the cover falls back to `thumb_offset`, and a post that failed to
register can be registered by hand later, while the comment is still inside
Meta's seven day reply window.

Configuring nothing disables all of it. An empty `GATEWAY_URL` is the normal
state for anyone who cloned this repo and does not run the gateway.
"""

from __future__ import annotations

import logging
import re
from contextlib import AbstractContextManager, nullcontext
from datetime import datetime
from pathlib import Path

import httpx

from config import Settings
from pipeline.models import VisualCue

log = logging.getLogger(__name__)

# The scriptwriter is told the caption gets a call to action appended, but it
# writes its own anyway often enough to matter, and neither its wording nor its
# placement is predictable. Two shapes, both seen for real in one evening:
#
#   a line of its own       "Comment ADHD and I will send you the link."
#   the tail of a paragraph "...patched only afterwards. Comment REVIEW for the link."
# TikTok's one caption field. Measured in UTF-16 runes rather than characters,
# which matters only for emoji and astral glyphs, and PROFILE.md bans both. The
# gateway trims to the same number; this is here so the copy that reaches a
# viewer is decided where the wording rules live rather than by a truncation
# somewhere downstream.
_TIKTOK_TITLE_LIMIT = 2_200
_YOUTUBE_TITLE_LIMIT = 100

_CTA_LINE_RE = re.compile(
    r"^\s*(?:comment\s+[A-Za-z0-9]{2,}|follow\s+(?:for|to|so|us|me|this|the\s+account))\b.*$",
    re.IGNORECASE,
)
# Inside a paragraph the keyword must be capitalised to count, which every
# instance of the ask is. That keeps ordinary prose such as "Comment on the
# issue and the maintainer replies" from being mistaken for one.
#
# The follow half needs the same care for the same reason. "Follow the migration
# guide" and "follow the symlink" are ordinary sentences in this niche, so only
# the handful of words that can only be a request count, and "follow the" is
# deliberately not among them.
_CTA_SENTENCE_RE = re.compile(
    r"\s*(?:Comment\s+[A-Z][A-Z0-9]+|Follow\s+(?:for|so|us|me|this account|the account))"
    r"\b[^.!?\n]*[.!?]"
)

# A run of hashtags closing the last line of prose, so it can be lifted onto a
# line of its own. Anchored at the end, so tags mentioned mid-sentence stay put.
_TRAILING_TAGS_RE = re.compile(r"(\s+#[^\s#]+(?:\s+#[^\s#]+)*)\s*$")

# Words too ordinary to use as the ask. `comment_matches` in the gateway tests
# whole words against the comment text, so a keyword of OPEN on a video about
# an open source reviewer fires on "open source is great" and DMs a link to
# someone who never asked for one. That is the one thing the gateway must not
# do. These are the segment names common enough in repo names to be a real
# risk; the check is only ever applied to the first segment, so a repo actually
# called `open` still gets a usable keyword from its full name.
_TOO_COMMON = {
    "agent", "agents", "ai", "api", "app", "auto", "awesome", "build", "chat",
    "cli", "cloud", "code", "core", "data", "deep", "dev", "docs", "engine",
    "fast", "free", "go", "hub", "kit", "lab", "lite", "live", "llm", "main",
    "mini", "ml", "net", "new", "next", "node", "one", "open", "pro", "py",
    "run", "self", "server", "smart", "stack", "super", "test", "the", "tiny",
    "tool", "tools", "ultra", "web", "zero",
}

# Short. Nothing here is worth making a publish wait, and the publish itself
# already has a much longer clock running.
_TIMEOUT = 20.0


def _configured(cfg: Settings) -> bool:
    return bool(cfg.gateway_url and cfg.gateway_token)


def keyword_for(repo_name: str, cfg: Settings) -> str:
    """The word this post asks people to comment, derived from the repo.

    Not required for correctness: the gateway maps a comment to its post and the
    post to its link, so one shared keyword would already return the right URL
    per Reel. It is worth doing anyway because "Comment GROK" reads as specific
    to this video where "Comment SEND" reads as a template, and this audience
    can tell the difference.

    The first segment of the repo name, so `grok-build` becomes GROK rather than
    GROKBUILD. Short enough to type from memory, which is the whole point of
    asking for it.

    The first segment is skipped when it is an ordinary word, because the ask
    has to be something nobody types by accident. `open-code-review` gives
    OPENCODEREVIEW rather than OPEN, which is longer to type and worth it: OPEN
    fires on "open source is great" and sends a link to someone who was only
    talking.
    """
    bare = repo_name.rsplit("/", 1)[-1]
    first = "".join(c for c in bare.split("-")[0].split("_")[0] if c.isalnum())
    whole = "".join(c for c in bare if c.isalnum())

    if first.lower() in _TOO_COMMON:
        first = ""

    for candidate in (first, whole):
        # Two letters is not a word anyone will type deliberately, and it
        # collides with ordinary comment text.
        if len(candidate) >= 3:
            return candidate.upper()[:14]
    return cfg.gateway_keyword.upper()


def strip_written_cta(text: str) -> str:
    """Remove any ask the model wrote itself, so ours is the only one.

    The prompt tells the scriptwriter that the call to action is appended
    afterwards. It writes one anyway, often enough that both places this text
    reaches a viewer have to defend against it, and in wording and placement
    that vary.

    Heard in a rendered voiceover on alibaba/open-code-review, which read
    "Comment REVIEW and I will send the link. Comment OPENCODEREVIEW if you
    want the link." back to back, asking for two different words in the same
    breath. The caption had the same pair. Fixing one channel and not the
    other is how that shipped, so both now call this.
    """
    # Our own caption ask is two sentences on one line, so the line rule does
    # not see it and the sentence rule would take only its second half. Matched
    # whole and dropped first, which is what keeps `add_caption_cta` idempotent.
    kept = [line for line in text.splitlines() if line.strip() != CAPTION_CTA]
    cleaned = "\n".join(
        _CTA_SENTENCE_RE.sub("", line).rstrip() for line in kept if not _CTA_LINE_RE.match(line)
    )
    return cleaned.strip()


def _repo_line(link: str) -> str:
    """The line naming the repo, or nothing when there is no repo to name.

    Both builders below join with the empty parts dropped, so returning ""
    takes the line out rather than leaving "Repo:" with nothing after it. An
    account whose subject is not a GitHub project has no URL to give, and the
    queue accepts a row without one; this is the copy side of the same rule.
    """
    return f"Repo: {link}" if link else ""


def youtube_description(caption: str, link: str) -> str:
    """The Instagram caption, rewritten for a surface with no DMs.

    The ask does not port, for a different reason than it used to. It was that
    a description saying "comment TENSORFLOW if you want the link" promised a
    private reply YouTube has no way to send. Now the ask is a follow, which
    that surface calls subscribing, so the wording is still wrong even though
    the action exists. Either way the written ask comes out and the repo URL
    goes in directly.

    Here rather than in the gateway, because this is where `strip_written_cta`
    and the wording rules already live, and a gateway that rebuilt the copy
    would be a second place for it to drift. That drift is the exact failure
    `strip_written_cta` was written for.

    The hashtags stay, and stay last. YouTube reads the first three hashtags in
    a description as the ones it shows above the title, and they are the same
    topic words either way.
    """
    lines = [line for line in strip_written_cta(caption).splitlines() if line.strip()]
    tags = lines.pop() if lines and lines[-1].lstrip().startswith("#") else ""
    prose = "\n".join(lines).strip()
    return "\n\n".join(part for part in (prose, _repo_line(link), tags) if part)


def youtube_title(hook: str, repo_full_name: str | None) -> str:
    """The hook, then the project's name, so a search for the name finds it.

    YouTube is the one destination people search. The hook stays whole and
    first, because the feed cuts a title from the end.
    """
    name = (repo_full_name or "").rpartition("/")[2]
    if not name or name.lower() in hook.lower():
        return hook
    whole = f"{hook} | {name}"
    return whole if len(whole) <= _YOUTUBE_TITLE_LIMIT else hook


def tiktok_title(caption: str, link: str) -> str:
    """The Instagram caption, folded into the one field TikTok has.

    A third shape, not a variation on the other two. Instagram takes a caption
    and YouTube takes a title plus a description, so `youtube_description`
    could drop the ask and keep everything else in place. TikTok has one
    `title` of 2,200 UTF-16 runes carrying the ask, the link and the hashtags
    together, and it is what shows under the video rather than above it.

    **The ask stays**, which is the difference from YouTube. It came out there
    because a description saying "follow" on a surface that calls it
    subscribing reads wrong. TikTok is a feed like Instagram's, the word is the
    same word, and the ask is the account's current call to action on all three
    surfaces.

    The written ask the model produced anyway still comes out, the same way it
    does everywhere else, so ours is the only one. Fixing two channels of three
    is how a video shipped asking for two different things in one breath.

    Here rather than in the gateway for the reason `youtube_description` is
    here: this is where `strip_written_cta` and the wording rules live, and a
    gateway that rebuilt the copy would be a second place for it to drift.
    """
    lines = [line for line in strip_written_cta(caption).splitlines() if line.strip()]
    tags = lines.pop() if lines and lines[-1].lstrip().startswith("#") else ""
    prose = "\n".join(lines).strip()
    whole = "\n\n".join(
        part for part in (prose, CAPTION_CTA, _repo_line(link), tags) if part
    )
    if len(whole) <= _TIKTOK_TITLE_LIMIT:
        return whole

    # Over the limit, things come off in the order they are worth least. The
    # hashtags go first, then the link: a truncated URL is worse than no URL
    # and half a hashtag is a tell. The prose is trimmed last and the ask is
    # never trimmed, because a caption that runs out mid sentence still reads
    # as a caption, and one that loses its call to action has lost the only
    # thing it was asking for.
    #
    # Reaching any of this means something odd upstream: the caption is written
    # to a budget an order of magnitude inside this.
    for without in (
        (prose, CAPTION_CTA, _repo_line(link)),
        (prose, CAPTION_CTA),
    ):
        shorter = "\n\n".join(part for part in without if part)
        if len(shorter) <= _TIKTOK_TITLE_LIMIT:
            return shorter

    room = _TIKTOK_TITLE_LIMIT - len(CAPTION_CTA) - 2
    return f"{prose[:room].rstrip()}\n\n{CAPTION_CTA}"


def strip_cta_cues(cues: list[VisualCue]) -> list[VisualCue]:
    """Take the model's own ask out of the visual cues, the third channel.

    `strip_written_cta` defends the voiceover and the caption. A cue excerpt is
    neither, so it kept the sentence after the other two dropped it, and the
    cost is not cosmetic. An excerpt is matched against the transcript to place
    the scene cut, a stripped sentence is never spoken, and `_align_to_captions`
    abandons the whole video when one cue cannot be found. So a single stray ask
    costs every scene its word level timing and falls back to a proportional
    guess, silently, on a video that looks fine until the cuts drift.

    Seen on `alibaba/open-code-review`, the same run named above, which is why
    this reuses those regexes rather than matching the ask its own way. Fixing
    two channels of three is how that shipped the first time.

    A cue that is nothing but the ask is dropped rather than blanked, because
    the spoken ask already gets a scene of its own in `build_spec`. A cue that
    never had an excerpt keeps its place; `_allocate_frames` gives it a floor
    weight on purpose.
    """
    kept: list[VisualCue] = []
    for cue in cues:
        excerpt = strip_written_cta(cue.spoken_excerpt)
        if excerpt or not cue.spoken_excerpt.strip():
            kept.append(cue.model_copy(update={"spoken_excerpt": excerpt}))
    # Every cue being an ask means the match is wrong rather than the script;
    # a video with no beats at all is worse than one that is timed by guess.
    return kept or cues


# The ask, in the one wording all three channels use. The voice reads it, the
# end card shows it and the caption carries it, so it lives here once.
#
# **It asks for a follow, and it used to ask for a comment.** "Comment SEND if
# you want the link" ran for the account's first 53 posts and drew two comments,
# both from people who unfollowed once the DM arrived. It could not have done
# much else: the thing being traded is a public GitHub URL, which a developer
# can find faster than they can comment and wait, and gating it behind a follow
# selects precisely the follower who leaves when they have it. A tap is the
# cheapest action a viewer can take and the account was never asking for it.
#
# The nightly cadence is the reason given, because the brand name already
# promises it and a reason to come back is what a follow actually is.
SPOKEN_CTA = "Follow for a new one every night."
CAPTION_CTA = "New one every night. Follow so tomorrow's finds you."


def spoken_cta(cfg: Settings) -> str | None:
    """The sentence the voice reads at the end.

    Appended after the scriptwriter rather than requested from it, for two
    reasons. It is the same every time, so spending prompt budget and a
    validation round trip on it buys nothing. And leaving it to the model means
    it is occasionally missing, which quietly breaks the mechanic on that video
    with no error anywhere.

    It lands after the `max_script_words` check on purpose: the limit exists to
    keep Claude terse, and this is not Claude's text.

    **No longer gated on the gateway being configured.** It was, because a video
    telling people to comment a word nothing listens for is a promise the
    account cannot keep. A follow needs nothing listening, so a checkout with no
    gateway now gets the ask too. It still returns `str | None` because
    `pipeline/spec.py` reads None as "no outro scene", and that is the seam for
    turning the ask off.
    """
    return SPOKEN_CTA


def add_caption_cta(caption: str, cfg: Settings) -> str:
    """Insert the follow ask, above the hashtags.

    It goes above the hashtags rather than at the very top, because the first
    line of a caption competes with the hook for the one line Instagram shows
    before "more", and the hook earns that space.

    **Any call to action the model wrote is removed first**, not just a byte
    identical one. The scriptwriter writes its own often enough to matter, in
    its own wording and its own placement, and two asks in one caption is worse
    than either alone.

    Obeys the same text rules as everything else: no colons, no dashes, no
    hype.
    """
    cta = CAPTION_CTA

    lines = strip_written_cta(caption).splitlines()
    # Hashtags are asked for as a trailing block, and the model routinely ends
    # the last sentence with them instead. Line-anchored, that block is
    # invisible, the ask lands underneath it, and the caption reads exactly the
    # way this function exists to prevent. Split them onto a line of their own
    # first, so the ask goes above them and the tags still end the caption.
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and not lines[-1].lstrip().startswith("#"):
        run = _TRAILING_TAGS_RE.search(lines[-1])
        if run:
            lines[-1] = lines[-1][: run.start()].rstrip()
            lines.append(run.group(1).strip())
    # Hashtags live in a trailing block. Find where it starts so the call to
    # action lands in the prose rather than after a wall of tags nobody reads.
    first_tag = next(
        (i for i, line in enumerate(lines) if line.lstrip().startswith("#")), len(lines)
    )
    head, tail = lines[:first_tag], lines[first_tag:]
    while head and not head[-1].strip():
        head.pop()

    return "\n".join([*head, "", cta, *(["", *tail] if tail else [])]).strip() + "\n"


def _headers(cfg: Settings) -> dict[str, str]:
    return {"authorization": f"Bearer {cfg.gateway_token}"}


def _scope(cfg: Settings) -> dict[str, str]:
    """Which account is asking, for every read that can answer for one.

    Sent as `account_id`, which is what the gateway calls it since F10. A
    gateway older than that reads `ig_user_id` and ignores this, and answers
    for every account, which is the F8 behaviour this replaced. That window
    closes when the image deploys, and the image deploys itself.

    Left off, the gateway answers for all of them, and until a second account
    existed that was harmless: the Instagram row and the YouTube row are the
    same video for the same repo. With two accounts it is wrong in the
    expensive direction. Account 2's discovery would read account 1's
    commitments as its own and drop those repos, and the two would starve each
    other out of the top of a stars-sorted result set, which is the failure
    that killed two nights of batches in August with only one account doing it
    to itself. F8.

    Empty when no account is selected, which sends no parameter and asks the
    same question this code asked before, so a checkout mid migration is not a
    third behaviour to reason about.

    **`brand` goes alongside, not instead.** A gateway that knows `?brand=`
    answers for every destination the identity holds and lets the brand win
    over the account id; one older than that ignores the unknown parameter and
    scopes by the account id exactly as before. Sending only the brand would
    make an older gateway answer for everyone, which is F8 again. An account
    with no Instagram id used to send nothing at all; with a brand it is
    scoped on any gateway new enough to know what a brand is.
    """
    scope = {"account_id": cfg.ig_user_id} if cfg.ig_user_id else {}
    if cfg.brand:
        scope["brand"] = cfg.brand
    return scope


def _borrow(existing: httpx.Client | None) -> AbstractContextManager[httpx.Client]:
    """Use the caller's client without closing it, or own one and close it.

    The same seam `publisher._client` opens, and here for the reason it warns
    about: everything else in this module makes one call and `with client or
    httpx.Client(...)` closes a borrowed client on the way out, which nothing
    noticed until the backfill became the first caller to register more than
    one post through the same client.
    """
    if existing is not None:
        return nullcontext(existing)
    return httpx.Client(timeout=_TIMEOUT)


def upload_cover(
    cover_path: Path, slug: str, cfg: Settings, *, client: httpx.Client | None = None
) -> str | None:
    """Upload cover.png and return the public URL Meta can fetch, or None.

    None is a normal answer, not an error: it means the caller should let
    `thumb_offset` pick the frame instead, which is the same moment cover.png is
    rendered from, minus the hook band.
    """
    if not _configured(cfg):
        return None
    if not cover_path.exists():
        log.debug("No cover at %s, nothing to upload", cover_path)
        return None

    url = f"{cfg.gateway_url.rstrip('/')}/api/covers"
    try:
        with client or httpx.Client(timeout=_TIMEOUT) as http:
            response = http.post(
                url,
                headers=_headers(cfg),
                files={"file": (cover_path.name, cover_path.read_bytes(), "image/png")},
                data={"slug": slug},
            )
            response.raise_for_status()
            public_url = response.json().get("url")
    except (httpx.HTTPError, ValueError, OSError) as exc:
        log.warning("Cover upload failed, falling back to a video frame: %s", exc)
        return None

    if not public_url:
        log.warning("Cover upload returned no url")
        return None
    log.info("Cover hosted at %s", public_url)
    return public_url


def upload_media(
    path: Path, slug: str, cfg: Settings, *, client: httpx.Client | None = None
) -> str | None:
    """Host any file Meta has to fetch, and return the public URL.

    Unlike the cover, the video is **not** optional. Meta pulls the MP4 from a
    public URL on this API path, so if this returns None there is no publish at
    all. The caller decides how loudly to fail: `_publish_run` raises for the
    video and shrugs for the cover.
    """
    if not _configured(cfg):
        return None
    if not path.exists():
        log.debug("Nothing to upload at %s", path)
        return None

    url = f"{cfg.gateway_url.rstrip('/')}/api/media"
    mime = "video/mp4" if path.suffix.lower() == ".mp4" else "image/png"
    try:
        # Videos are tens of MB and the upload crosses the internet to the
        # cluster, so this gets its own, longer clock.
        with client or httpx.Client(timeout=cfg.ig_upload_timeout_s) as http:
            response = http.post(
                url,
                headers=_headers(cfg),
                files={"file": (path.name, path.read_bytes(), mime)},
                data={"slug": slug},
            )
            response.raise_for_status()
            public_url = response.json().get("url")
    except (httpx.HTTPError, ValueError, OSError) as exc:
        log.warning("Hosting %s failed: %s", path.name, exc)
        return None

    if public_url:
        log.info("Hosting %s at %s", path.name, public_url)
    return public_url


def enqueue(
    video_name: str,
    link: str,
    cfg: Settings,
    *,
    caption: str = "",
    keyword: str | None = None,
    cover_name: str | None = None,
    repo_full_name: str | None = None,
    approved: bool = False,
    client: httpx.Client | None = None,
    account: str | None = None,
    title: str = "",
    recipe: str = "",
    hook: str = "",
    trial: bool = False,
    slot_override: datetime | None = None,
) -> dict | None:
    """Hand a rendered video to the gateway's schedule. None means it did not take.

    `trial` queues it as an Instagram Trial Reel, for a `kind=trial` slot.

    `slot_override` pins it: the first slot of its kind due at or after that
    time takes it ahead of the line (`db.next_approved`). Without it, the post
    waits its turn.

    `account` picks the destination and defaults to the Instagram one. A
    YouTube channel is another account row with its own queue and its own
    slots, so the same video going to both is two calls here rather than one
    call with a list: the two rows are approved, reordered, held and cancelled
    independently, and one failing must not take the other with it.

    `title` is required by YouTube and meaningless on Instagram.

    `recipe` travels with the video because it cannot be reconstructed later.
    It fingerprints the checkout and the settings that wrote the script, and it
    is written into the run folder on whichever machine rendered. The numbers
    live on the gateway, so without sending it the only join is the repo name
    against a build folder on the machine that happens to be asking, which is
    wrong rather than missing once two machines render.

    `hook` travels for the same reason and matters more. It is what the feedback
    loop reads back into the next prompt, so looking it up on the asking machine
    means the loop can argue from an opening that was never on a video.

    The odd one out in this module: everything else here shrugs on failure
    because a publish has already happened and the video exists either way.
    This one *is* the publish, so the caller treats None as a failure and says
    so. It still returns rather than raising, because the caller is the one that
    knows whether the cooldown has been started yet.

    Filenames rather than URLs, because `/api/media` already stored them and a
    URL baked into a row that sits in a queue for a week would rot with the
    hostname.
    """
    if not _configured(cfg):
        return None

    url = f"{cfg.gateway_url.rstrip('/')}/api/queue"
    payload = {
        "account_id": account or cfg.ig_user_id,
        "video_name": video_name,
        "cover_name": cover_name,
        "caption": caption,
        "keyword": keyword or cfg.gateway_keyword,
        "link": link,
        "repo_full_name": repo_full_name,
        "approved": approved,
        "title": title,
        "recipe": recipe,
        "hook": hook,
    }
    if trial:
        # Only when set, so a gateway older than trials still takes every
        # ordinary post.
        payload["trial"] = True
    if slot_override is not None:
        payload["slot_override"] = slot_override.isoformat()
    try:
        with client or httpx.Client(timeout=_TIMEOUT) as http:
            response = http.post(url, headers=_headers(cfg), json=payload)
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        detail = ""
        if isinstance(exc, httpx.HTTPStatusError):
            detail = f" ({exc.response.text[:200]})"
        log.warning("Queueing %s with the gateway failed: %s%s", video_name, exc, detail)
        return None


# Where a gateway older than the `complete` marker cut `/api/queue`, per account
# and oldest first, without saying so.
_OLD_QUEUE_LIMIT = 200


def _read_queue(
    cfg: Settings, params: dict, client: httpx.Client | None
) -> tuple[list[dict], bool] | None:
    """Rows from `/api/queue` and whether they are all of them. None if unread.

    The gateway deploys itself and the render host is pulled, so either may be
    the older one. A current gateway says `complete`. An older one ignores
    `state` and stops at 200 rows, so only a shorter answer is known whole.
    """
    if not _configured(cfg):
        return None
    url = f"{cfg.gateway_url.rstrip('/')}/api/queue"
    try:
        with client or httpx.Client(timeout=_TIMEOUT) as http:
            response = http.get(url, headers=_headers(cfg), params=params)
            response.raise_for_status()
            body = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.debug("Could not read the gateway queue: %s", exc)
        return None
    rows = body.get("queue") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        log.warning("The gateway answered /api/queue without a queue in it")
        return None
    complete = body.get("complete") is True or len(rows) < _OLD_QUEUE_LIMIT
    if not complete:
        log.warning(
            "The gateway is older than this checkout and may have cut the queue at "
            "%d rows, so the newest posts may be missing", _OLD_QUEUE_LIMIT,
        )
    return rows, complete


def fetch_queue(
    cfg: Settings, *, client: httpx.Client | None = None, whole: bool = False
) -> list[dict] | None:
    """What the gateway already holds, so a second push can be refused.

    None means the question could not be asked, which is different from "the
    queue is empty" and is why the caller must not read it as a green light.

    `whole` makes a list that may be cut short None as well, for a caller that
    decides on what is absent. A listing would rather show what there is.
    """
    read = _read_queue(cfg, _scope(cfg), client)
    if read is None:
        return None
    rows, complete = read
    return None if whole and not complete else rows


def fetch_results(
    cfg: Settings,
    *,
    client: httpx.Client | None = None,
    include_trials: bool = False,
    limit: int | None = None,
) -> list[dict]:
    """How the account's own published Reels did, newest first.

    **Trial reposts are left out unless asked for.** A trial went only to
    non-followers, so its numbers answer a different question, and every
    caller here joins on the repo name: a trial would replace its own first
    post's numbers in the join. `--cohorts trial` and `--trial-repost` ask.

    `limit` reaches past the newest 100 posts, which is where the gateway
    stops by default. An older gateway ignores it.

    An empty list for every failure, and for "no gateway configured", because
    the caller is a prompt builder rather than a guard. Nothing here is worth
    stopping a render over: the worst case is the script gets written the way
    every script before it was written, with no idea what happened last time.
    That is a step backwards from good, not a broken run.
    """
    if not _configured(cfg):
        return []
    url = f"{cfg.gateway_url.rstrip('/')}/api/results"
    params = _scope(cfg) if limit is None else {**_scope(cfg), "limit": limit}
    try:
        with client or httpx.Client(timeout=_TIMEOUT) as http:
            response = http.get(url, headers=_headers(cfg), params=params)
            response.raise_for_status()
            rows = list(response.json().get("results") or [])
            return rows if include_trials else [r for r in rows if not r.get("trial")]
    except (httpx.HTTPError, ValueError) as exc:
        log.debug("Could not read the gateway results: %s", exc)
        return []


def fetch_covered(cfg: Settings, *, client: httpx.Client | None = None) -> dict[str, str]:
    """Repos the gateway has seen committed, as `owner/repo` to an ISO date.

    The dates come back as timestamps and are cut to a date here, because the
    cooldown is counted in days and `UsedRepos` stores `YYYY-MM-DD`.

    An empty dict for every failure, matching `fetch_results`. A gateway that is
    down costs discovery nothing: the local store is the one it already reads,
    and this only ever adds to it.
    """
    if not _configured(cfg):
        return {}
    url = f"{cfg.gateway_url.rstrip('/')}/api/covered"
    try:
        with client or httpx.Client(timeout=_TIMEOUT) as http:
            response = http.get(url, headers=_headers(cfg), params=_scope(cfg))
            response.raise_for_status()
            rows = response.json().get("covered") or []
    except (httpx.HTTPError, ValueError) as exc:
        log.debug("Could not read the gateway's covered repos: %s", exc)
        return {}

    out: dict[str, str] = {}
    for row in rows:
        name, covered_at = row.get("repo_full_name"), row.get("covered_at")
        if not name or not covered_at:
            continue
        out[name] = str(covered_at)[:10]
    return out


def fetch_covered_subjects(cfg: Settings, *, client: httpx.Client | None = None) -> dict[str, str]:
    """This brand's cooldown table, as subject key to an ISO date.

    Every kind of key, `person:Q9235` as well as `repo:owner/name`. The
    `subjects` list only comes back when a brand is named, and an older gateway
    leaves it out, so both read as an empty dict, as does every failure.
    """
    if not _configured(cfg) or not cfg.brand:
        return {}
    url = f"{cfg.gateway_url.rstrip('/')}/api/covered"
    try:
        with _borrow(client) as http:
            response = http.get(url, headers=_headers(cfg), params={"brand": cfg.brand})
            response.raise_for_status()
            rows = response.json().get("subjects") or []
    except (httpx.HTTPError, ValueError) as exc:
        log.debug("Could not read the gateway's covered subjects: %s", exc)
        return {}
    return {
        row["subject_key"]: str(row["committed_at"])[:10]
        for row in rows
        if row.get("subject_key") and row.get("committed_at")
    }


# States of a post that has not gone out and still will.
_WAITING = ("draft", "approved")


def fetch_pending_count(cfg: Settings, *, client: httpx.Client | None = None) -> int | None:
    """How many videos are waiting on the main schedule, drafts and armed together.

    Both count. A draft is a post somebody still has to watch, and the reason
    to stop rendering is that the line is long, not that it is armed.

    None rather than 0 when the gateway cannot be reached, or when an older one
    may have cut the list short, because the two mean opposite things to the
    caller: 0 invites a batch, and unknown must not.

    **One destination's queue counts, never the brand's**, and that is the
    whole point of the filter. One render makes a row per destination, so
    counting every destination would divide the ceiling the nightly was
    calibrated against by the number of platforms. So this sends an account id
    and deliberately no `brand`, unlike every other read here.

    The destination is Instagram when the account has one, which is the feed
    the ceiling was calibrated on, and otherwise the first destination the
    account does have, never an unscoped read of every account's queue. So a
    paused TikTok's backlog of armed rows does not hold up a brand that posts
    to Instagram.
    """
    destination = (
        cfg.ig_user_id or cfg.youtube_channel_id or cfg.facebook_page_id or cfg.tiktok_open_id
    )
    if not destination:
        # Unscoped, the gateway answers for every account.
        return None
    read = _read_queue(cfg, {"account_id": destination, "state": list(_WAITING)}, client)
    if read is None:
        return None
    rows, complete = read
    if not complete:
        return None
    # Filtered here too, because an older gateway ignores `state`. Trial reposts
    # have their own slot and their own ceiling (`pipeline/trial.py`), so a
    # waiting trial must not stop tonight's render.
    waiting = [r for r in rows if r.get("state") in _WAITING and not r.get("trial")]
    names = [r.get("video_name") for r in waiting]
    return len({n for n in names if n}) + sum(1 for n in names if not n)


def fetch_accounts(cfg: Settings, *, client: httpx.Client | None = None) -> list[dict] | None:
    """Every destination the gateway has registered, or None if it could not say.

    **None rather than an empty list, unlike every other reader here.** Those
    return empty on failure because the run continues either way: a missing
    covered list costs a duplicate, a missing results list costs a run its
    hindsight. This one is read only by `--destinations`, whose whole output is
    a comparison between what is configured locally and what is registered
    there, and an empty list would render as "nothing is registered", which is
    the alarming answer rather than the true one.

    The only unscoped read in this file. It answers "what is set up", which has
    no account to be scoped to.
    """
    if not _configured(cfg):
        return None
    url = f"{cfg.gateway_url.rstrip('/')}/api/accounts"
    try:
        with client or httpx.Client(timeout=_TIMEOUT) as http:
            response = http.get(url, headers=_headers(cfg))
            response.raise_for_status()
            rows = response.json().get("accounts")
    except (httpx.HTTPError, ValueError) as exc:
        log.debug("Could not read the gateway's accounts: %s", exc)
        return None
    return rows if isinstance(rows, list) else None


def fetch_rendered(cfg: Settings, *, client: httpx.Client | None = None) -> dict[str, str]:
    """Repos a Reel has already been built for, as `owner/repo` to an ISO date.

    Read before discovery alongside `fetch_covered`, and kept apart from it on
    purpose. A covered repo is a commitment and gets merged into
    `data/used_repos.json`, which is what the 30 day cooldown is counted from.
    A rendered repo is only "this video already exists", so it is dropped for
    today and never written down; `--unmark` or deleting the row is enough to
    bring it back.

    An empty dict for every failure, matching `fetch_covered`. A gateway that
    is down means a repo might get rendered twice, which is the behaviour this
    project had before the endpoint existed.
    """
    if not _configured(cfg):
        return {}
    url = f"{cfg.gateway_url.rstrip('/')}/api/rendered"
    try:
        with client or httpx.Client(timeout=_TIMEOUT) as http:
            response = http.get(url, headers=_headers(cfg), params=_scope(cfg))
            response.raise_for_status()
            rows = response.json().get("rendered") or []
    except (httpx.HTTPError, ValueError) as exc:
        log.debug("Could not read the gateway's rendered repos: %s", exc)
        return {}

    out: dict[str, str] = {}
    for row in rows:
        name, rendered_at = row.get("repo_full_name"), row.get("rendered_at")
        if not name or not rendered_at:
            continue
        out[name] = str(rendered_at)[:10]
    return out


def register_rendered(
    repo_full_name: str,
    cfg: Settings,
    *,
    run_folder: str = "",
    score: float = 0.0,
    score_breakdown: dict[str, float] | None = None,
    client: httpx.Client | None = None,
) -> bool:
    """Tell the gateway a Reel for this repo now exists. True if it took.

    Sent when a render finishes, which is the earliest and weakest thing this
    module reports. It starts no cooldown and takes no slot; it only stops the
    next discovery pass ranking a repo whose video is already on disk.

    The score rides along because this is the only message sent about the pick
    itself. `score_candidates` splits it into velocity, stars, Hacker News and
    README quality and writes the lot into `repo.json`, where it has never left
    the machine that ranked, so nothing anywhere could answer why discovery
    keeps landing on the same corner of GitHub.

    Best effort, like everything else here. A gateway that is down means the
    duplicate guard falls back to the local store, which is exactly how
    discovery behaved before this existed.
    """
    if not _configured(cfg):
        return False

    url = f"{cfg.gateway_url.rstrip('/')}/api/rendered"
    payload = {
        "repo_full_name": repo_full_name,
        "account_id": cfg.ig_user_id or "",
        "run_folder": run_folder,
        "score": score,
        "score_breakdown": score_breakdown or {},
    }
    try:
        with _borrow(client) as http:
            response = http.post(url, headers=_headers(cfg), json=payload)
            response.raise_for_status()
    except (httpx.HTTPError, ValueError) as exc:
        # Debug, not warning. The consequence is one repeated render on a later
        # day, and the run that just succeeded is not the place to shout about
        # it. `--covered` is where a missing record actually shows up.
        log.debug("Could not record the render of %s with the gateway: %s", repo_full_name, exc)
        return False

    log.info("Gateway knows %s is rendered, so discovery will not rebuild it", repo_full_name)
    return True


def forget_rendered(
    repo_full_name: str, cfg: Settings, *, client: httpx.Client | None = None
) -> bool:
    """Take back the render record, so a rejected video stops blocking its repo.

    The other half of `--unmark`. Rendering is the one step meant to be free to
    throw away, so undoing the record of it has to be as cheap as deleting the
    folder.
    """
    if not _configured(cfg):
        return False

    url = f"{cfg.gateway_url.rstrip('/')}/api/rendered/{repo_full_name.strip('/')}"
    try:
        with _borrow(client) as http:
            response = http.delete(url, headers=_headers(cfg), params=_scope(cfg))
            response.raise_for_status()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning(
            "Could not clear the gateway's render record for %s: %s. "
            "Discovery may keep skipping it; clear it by hand.",
            repo_full_name,
            exc,
        )
        return False
    return True


def record_covered(
    cfg: Settings,
    subject_key: str,
    *,
    committed_at: str | None = None,
    source: str = "",
    client: httpx.Client | None = None,
) -> bool:
    """Put one commitment on the gateway's cooldown table. True if it took.

    `subject_key` is `repo:<owner>/<name>` or `person:<wikidata id>`. The
    gateway keeps the newest date when the subject is already covered, so
    sending an old date is safe and covering a subject again restarts its
    cooldown. Needs `BRAND`, because the table is per identity.

    Best effort: the local store still has it, and a gateway that predates the
    table answers 405, which reads here as "not recorded".
    """
    if not _configured(cfg) or not cfg.brand:
        return False
    payload = {"brand": cfg.brand, "subject_key": subject_key, "source": source}
    if committed_at:
        payload["committed_at"] = committed_at
    try:
        with _borrow(client) as http:
            response = http.post(
                f"{cfg.gateway_url.rstrip('/')}/api/covered", headers=_headers(cfg), json=payload
            )
            response.raise_for_status()
    except (httpx.HTTPError, ValueError) as exc:
        log.debug("Could not record %s as covered on the gateway: %s", subject_key, exc)
        return False
    return True


def forget_covered(
    cfg: Settings, subject_key: str, *, client: httpx.Client | None = None
) -> bool:
    """Take one brand's commitment back off the gateway's cooldown table."""
    if not _configured(cfg) or not cfg.brand:
        return False
    url = f"{cfg.gateway_url.rstrip('/')}/api/covered/{subject_key}"
    try:
        with _borrow(client) as http:
            response = http.delete(url, headers=_headers(cfg), params={"brand": cfg.brand})
            response.raise_for_status()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning(
            "Could not clear %s from the gateway's cooldown table: %s. "
            "Discovery may keep skipping it; clear it by hand.",
            subject_key,
            exc,
        )
        return False
    return True


def cancel_queued(
    cfg: Settings, wanted: str | list[int], *, client: httpx.Client | None = None
) -> dict | None:
    """Take waiting posts out of this brand's line.

    A repo name takes that repo's posts on every platform. A list of queue
    numbers takes those rows, for a video that has no repo.

    None means the gateway could not be asked, or is older than the route.
    """
    if not _configured(cfg) or not cfg.brand:
        return None
    named = "repo_full_name" if isinstance(wanted, str) else "ids"
    try:
        with _borrow(client) as http:
            response = http.post(
                f"{cfg.gateway_url.rstrip('/')}/api/queue/cancel",
                headers=_headers(cfg),
                json={"brand": cfg.brand, named: wanted},
            )
            response.raise_for_status()
            body = response.json()
            return {key: list(body[key]) for key in ("cancelled", "in_flight")}
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        log.warning("Could not cancel %s on the gateway: %s", wanted, exc)
        return None


def send_queued(
    cfg: Settings, ids: list[int], *, client: httpx.Client | None = None
) -> dict | None:
    """Publish waiting posts of this brand now. None when the gateway did not take it."""
    if not _configured(cfg) or not cfg.brand:
        return None
    try:
        with _borrow(client) as http:
            response = http.post(
                f"{cfg.gateway_url.rstrip('/')}/api/queue/publish",
                headers=_headers(cfg),
                json={"brand": cfg.brand, "ids": ids},
            )
            response.raise_for_status()
            body = response.json()
            return {key: list(body[key]) for key in ("started", "refused")}
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        log.warning("Could not send %s on the gateway: %s", ids, exc)
        return None


def fetch_brand_settings(cfg: Settings, *, client: httpx.Client | None = None) -> dict | None:
    """This brand's settings row on the gateway, or None if there is none to read.

    None covers "no row", "no gateway" and "could not reach it" alike, and the
    caller treats all three as a reason not to run per brand work: an identity
    rendering on defaults because its row was never seeded is the soft failure
    this read exists to prevent.
    """
    if not _configured(cfg) or not cfg.brand:
        return None
    url = f"{cfg.gateway_url.rstrip('/')}/api/brands/{cfg.brand}"
    try:
        with _borrow(client) as http:
            response = http.get(url, headers=_headers(cfg))
            response.raise_for_status()
            body = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.debug("Could not read the gateway's settings for %s: %s", cfg.brand, exc)
        return None
    return body if isinstance(body, dict) and isinstance(body.get("settings"), dict) else None


def put_brand_settings(
    cfg: Settings,
    settings: dict,
    *,
    if_version: int,
    client: httpx.Client | None = None,
) -> dict:
    """Replace this brand's settings, pinned to the version last read.

    **Raises rather than returning**, unlike the rest of this module. It is only
    called by a person running `--brand-settings push`, and a refused write
    (a stale version, a key outside the allowlist) is exactly what they need to
    see, with the gateway's own reason.
    """
    if not _configured(cfg) or not cfg.brand:
        raise RuntimeError("Set GATEWAY_URL, GATEWAY_TOKEN and BRAND to write brand settings.")
    url = f"{cfg.gateway_url.rstrip('/')}/api/brands/{cfg.brand}"
    with _borrow(client) as http:
        response = http.put(
            url, headers=_headers(cfg), json={"settings": settings, "if_version": if_version}
        )
        if response.status_code >= 400:
            raise RuntimeError(
                f"The gateway refused {cfg.brand}'s settings ({response.status_code}): "
                f"{response.text[:300]}"
            )
        return response.json()


def report_run(
    cfg: Settings,
    kind: str,
    *,
    outcome: str = "running",
    run_id: int | None = None,
    results: list[dict] | None = None,
    host: str = "",
    client: httpx.Client | None = None,
) -> int | None:
    """Tell the gateway a run started, or how it ended. Returns the run id.

    Without `run_id` it opens a run; with one it finishes it. Best effort, and
    None on failure: a night that renders must never fail because the report
    about it did not land.
    """
    if not _configured(cfg) or not cfg.brand:
        return None
    payload: dict = {
        "brand": cfg.brand, "kind": kind, "outcome": outcome, "host": host,
        "results": results or [],
    }
    if run_id is not None:
        payload["run_id"] = run_id
    try:
        with _borrow(client) as http:
            response = http.post(
                f"{cfg.gateway_url.rstrip('/')}/api/runs", headers=_headers(cfg), json=payload
            )
            response.raise_for_status()
            return int(response.json()["id"])
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        log.debug("Could not report the %s run to the gateway: %s", kind, exc)
        return None


def register_post(
    media_id: str,
    link: str,
    cfg: Settings,
    *,
    keyword: str | None = None,
    published_at: datetime | None = None,
    poll_comments: bool = True,
    client: httpx.Client | None = None,
) -> bool:
    """Tell the gateway to watch this post's comments. True if it took.

    Failing here costs a day of the keyword mechanic on one post, not the post
    itself, and it is recoverable by hand for seven days.

    `poll_comments=False` registers a post to be measured and never answered,
    which is what a backfill wants: see `pipeline/backfill.py`. `published_at`
    goes with it, because a post registered after the fact would otherwise be
    dated the moment somebody noticed it was missing.
    """
    if not _configured(cfg):
        return False

    url = f"{cfg.gateway_url.rstrip('/')}/api/posts"
    payload: dict[str, object] = {
        "media_id": media_id,
        "account_id": cfg.ig_user_id,
        "link": link,
        "keyword": keyword or cfg.gateway_keyword,
        "poll_comments": poll_comments,
    }
    if published_at is not None:
        payload["published_at"] = published_at.isoformat()
    try:
        with _borrow(client) as http:
            response = http.post(url, headers=_headers(cfg), json=payload)
            response.raise_for_status()
            detail = str((response.json() or {}).get("detail", ""))
    except (httpx.HTTPError, ValueError) as exc:
        log.warning(
            "Registering %s with the gateway failed: %s. "
            "Comments on it will not be answered until it is registered by hand.",
            media_id,
            exc,
        )
        return False

    # A gateway older than schema v8 has never heard of `poll_comments`, and
    # pydantic drops a field a model does not declare rather than complaining.
    # So asking an old one to measure a post quietly arms its comment poller
    # instead, and the first anyone would know is a DM going out about a Reel
    # from last week. The reply is the only evidence available, and it names
    # which of the two things it did.
    if not poll_comments and not detail.startswith("measuring"):
        log.error(
            "Asked the gateway to measure %s without polling it, and it answered %r. "
            "That gateway predates the flag and has armed the comment poller instead. "
            "Deploy the current image before backfilling.",
            media_id,
            detail,
        )
        return False

    # Says which of the two things was asked for. The guard above already
    # proved the gateway agreed, and a backfill printing "watching" for eight
    # old posts reads exactly like the failure that guard exists to catch.
    if poll_comments:
        log.info("Gateway is watching %s for %r", media_id, payload["keyword"])
    else:
        log.info("Gateway is measuring %s, not watching its comments", media_id)
    return True
