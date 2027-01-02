"""What the Mac talks to, plus the two routes that answer to nobody.

The pipeline calls `/api/covers` and `/api/posts` at publish time and both are
best effort on its side: a gateway that is down must never fail a publish that
already produced a video.

`/covers/<name>.png` is the only reason this service serves files. Meta fetches
`cover_url` once, at container creation, from its own servers, which is why a
local path cannot work and why the route needs no auth. `/healthz` and
`/metrics` are for the cluster.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from collections.abc import Container
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse, Response

from gateway import db, scheduler
from gateway.config_slots import apply_config_slots
from gateway.graph import GraphError
from gateway.models import (
    BRAND_NAME,
    AccountRegistration,
    BrandUpdate,
    CoveredSubject,
    CoverUploaded,
    FacebookAccountRegistration,
    PostRegistration,
    QueueCancel,
    Queued,
    QueueSend,
    QueueSubmission,
    Registered,
    RenderedRepo,
    RunReport,
    TikTokAccountRegistration,
    YouTubeAccountRegistration,
)

log = logging.getLogger(__name__)

router = APIRouter()

# `db.QUEUE_STATES`, spelled out because a type cannot be built from it.
_QueueState = Literal["draft", "approved", "claimed", "published", "failed", "cancelled"]


def _account(account_id: str | None, ig_user_id: str | None) -> str | None:
    """The account a read is scoped to, under either name.

    `ig_user_id` was the account key everywhere until 2026-08-26, and it is
    still what a render host sends until it is pulled. The gateway image
    deploys itself and the render host is pulled by hand, so the side that lags
    is always the one sending the old name; refusing it would turn a rename
    with no behaviour into discovery reading every account's commitments as its
    own, which is exactly the failure F8 was fixed to prevent. F10.

    Delete the second parameter once every render host reports the new name,
    and not before.
    """
    return account_id or ig_user_id


async def _scope_ids(
    request: Request, account_id: str | None, ig_user_id: str | None, brand: str | None
) -> list[str | None]:
    """The account ids a read answers for, with `?brand=` taken into account.

    `[None]` is the unscoped read every route answered before brands existed.
    `?brand=` resolves to every destination that identity holds, inactive ones
    included, so a render host asking as a brand sees the whole identity's
    queue and history rather than whichever platform its `.env` named first.
    That matters for an account with no Instagram, which sent no scope at all
    and so read every account's lists (F8).

    A brand naming no account answers for nothing, never for everything: an
    empty list rather than `[None]`, because a misspelt brand that returned the
    whole database would hand one identity every other identity's cooldowns.

    **Given together with an account id, the brand wins.** A render host sends
    both so that a gateway older than this, which ignores `brand`, still scopes
    by the account id rather than answering for everyone. If the brand narrowed
    to that one account instead, an up to date host would get exactly the old
    single destination answer and brand scoping would never take effect.
    """
    if brand is None:
        return [_account(account_id, ig_user_id)]
    return list(await db.accounts_for_brand(request.app.state.db, brand))

# Anything outside this cannot become part of a path on disk.
_SAFE_NAME = re.compile(r"[^a-z0-9-]+")
_MAX_COVER_BYTES = 8 * 1024 * 1024

# Video is the reason this service hosts anything at all beyond covers.
# `upload_type=resumable` is documented as Facebook Login only, so on the
# Instagram Login path Meta will not take the MP4 as bytes: it fetches
# `video_url` from a public server. This is that server.
_MAX_VIDEO_BYTES = 300 * 1024 * 1024
_MEDIA_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".mp4": "video/mp4"}

# Meta fetches the file once, while the container is being created. Keeping it
# much beyond that only fills the volume, which is 1Gi and shared with the
# database. A week is generous for retries and a republish.
_MEDIA_TTL_DAYS = 7


async def require_token(request: Request) -> None:
    """Bearer auth for everything the Mac calls.

    Compared in constant time out of habit rather than need; the cost is nil and
    the alternative is a timing oracle on a shared secret.
    """
    expected = request.app.state.cfg.api_token
    header = request.headers.get("authorization", "")
    scheme, _, presented = header.partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(presented, expected):
        raise HTTPException(status_code=401, detail="bad or missing bearer token")


def safe_cover_name(slug: str, payload: bytes) -> str:
    """`slug-<digest>.png`, with the digest making a re-upload idempotent.

    The digest also means two runs of the same repo on different days do not
    fight over one filename, and a cover already fetched by Meta is never
    overwritten under it.
    """
    cleaned = _SAFE_NAME.sub("-", slug.lower()).strip("-") or "cover"
    digest = hashlib.sha256(payload).hexdigest()[:12]
    return f"{cleaned[:60]}-{digest}.png"


@router.get("/healthz", response_class=PlainTextResponse)
async def healthz() -> str:
    return "ok"


@router.get("/metrics")
async def metrics(request: Request) -> Response:
    """Export the counters, filling in the queue gauge as we go.

    `queue_depth` is read here rather than written from the scheduler tick, for
    two reasons. It is a gauge describing a table, so the truthful value is
    whatever the table says at scrape time and not whatever the last tick left
    behind. And the scheduler is off by default, which would have left the
    gauge empty on exactly the deployments where a stuck post is least likely
    to be noticed by a person.

    Two grouped counts over a table with tens of rows, every 30 seconds.
    """
    await _refresh_queue_depth(request.app.state.db, request.app.state.metrics)
    return Response(
        content=request.app.state.metrics.export(),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


async def _refresh_queue_depth(conn: Any, metrics: Any) -> None:
    depth = await db.queue_depth_by_account(conn)
    # Every account crossed with every state, including the pairs at zero.
    # Without this a row leaving `failed` would leave the series at its last
    # non-zero value forever, so the alert that fired would never resolve. An
    # account is included whether or not it has ever queued anything, because a
    # destination sitting at zero is exactly what "it stopped publishing three
    # days ago" looks like.
    accounts = {str(row["account_id"]) for row in await db.all_accounts(conn, platform=None)}
    # Plus any account that owns rows but no longer has a row of its own, which
    # is a queue nothing will drain and the last thing to hide from a gauge.
    accounts |= {account for account, _ in depth}
    # A claim nothing finished. Read here for the same reason as the depth
    # above, and published for every account including the zeroes, so the
    # alert that fires on it can resolve.
    stale = await db.stale_claims_by_account(conn)
    for account in sorted(accounts):
        for state in db.QUEUE_STATES:
            metrics.queue_depth.labels(state=state, account=account).set(
                depth.get((account, state), 0)
            )
        metrics.stale_claims.labels(account=account).set(stale.get(account, 0))

    # The last finished run per brand, for every brand an account or a run
    # names, at zero when there has never been one.
    finished = {
        run["brand"]: run for run in await db.latest_runs(conn) if run["finished_at"]
    }
    brands = {str(row["brand"]) for row in await db.all_accounts(conn, platform=None)}
    brands |= set(finished)
    for brand in sorted(b for b in brands if b):
        when = db.parse_iso(finished[brand]["finished_at"]) if brand in finished else None
        metrics.last_run.labels(brand=brand).set(when.timestamp() if when else 0)


@router.post("/api/runs", dependencies=[Depends(require_token)])
async def report_run(request: Request, body: RunReport) -> dict:
    """A render host saying a night started, or how it ended.

    Without `run_id` this opens a run and returns its id; with one it finishes
    that run. A start that is never finished stays `running`, which is the
    shape a host that died mid batch leaves, and the panel shows it as such.
    """
    conn = request.app.state.db

    def stamp(when: datetime | None) -> str:
        moment = when or db.now()
        return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).isoformat()

    results = json.dumps([video.model_dump() for video in body.results])
    if body.run_id is None:
        run_id = await db.record_run(
            conn,
            brand=body.brand,
            kind=body.kind,
            host=body.host,
            started_at=stamp(body.started_at),
            finished_at=stamp(body.finished_at) if body.finished_at else None,
            outcome=body.outcome,
            results=results,
        )
    else:
        run_id = body.run_id
        found = await db.finish_run(
            conn,
            run_id,
            finished_at=stamp(body.finished_at),
            outcome=body.outcome,
            results=results,
        )
        if not found:
            raise HTTPException(status_code=404, detail=f"no run {run_id}")
    log.info("Run %d for %s (%s): %s", run_id, body.brand, body.kind, body.outcome)
    return {"id": run_id, "brand": body.brand, "outcome": body.outcome}


@router.post("/api/posts", response_model=Registered, dependencies=[Depends(require_token)])
async def register_post(request: Request, body: PostRegistration) -> Registered:
    await db.register_post(
        request.app.state.db,
        media_id=body.media_id,
        account_id=body.account_id,
        keyword=body.keyword,
        link=body.link,
        published_at=body.published_at.isoformat() if body.published_at else None,
        poll_comments=body.poll_comments,
    )
    if not body.poll_comments:
        log.info("Measuring %s, not watching its comments", body.media_id)
        return Registered(detail=f"measuring {body.media_id}")
    log.info("Watching %s for the keyword %r", body.media_id, body.keyword)
    return Registered(detail=f"watching {body.media_id}")


@router.get("/api/accounts", dependencies=[Depends(require_token)])
async def list_accounts(request: Request) -> dict:
    """Every destination registered here, so a consent trip can be checked.

    The read that was missing. Four registration routes write and nothing read
    back, so "did that consent trip actually happen" could only be answered by
    opening the panel on a machine holding a session cookie, or by publishing
    and seeing. With one account and four platforms that was a mild annoyance;
    it is the question asked most often per account added.

    Deliberately unscoped, unlike every other reader on this router. Those take
    an account id because they answer for one account's queue or history, and
    this one answers "what is set up", which has no account to be scoped to.
    Nothing it returns is a secret: see `db.registered_destinations`.
    """
    return {"accounts": await db.registered_destinations(request.app.state.db)}


@router.get("/api/brands", dependencies=[Depends(require_token)])
async def list_brand_settings(request: Request) -> dict:
    """Every brand that has settings, for a night that runs every identity."""
    return {"brands": await db.list_brands(request.app.state.db)}


@router.get("/api/brands/{brand}", dependencies=[Depends(require_token)])
async def get_brand_settings(request: Request, brand: str) -> dict:
    """One identity's settings. 404 when none were written.

    A 404 rather than an empty object so a render host can refuse the run: an
    identity that renders on defaults because a row was never seeded is the
    soft failure this table was designed against.
    """
    row = await db.get_brand(request.app.state.db, brand)
    if row is None:
        raise HTTPException(status_code=404, detail=f"no settings for brand {brand!r}")
    return row


@router.put("/api/brands/{brand}", dependencies=[Depends(require_token)])
async def put_brand_settings(request: Request, brand: str, body: BrandUpdate) -> dict:
    """Replace one identity's settings, pinned to the version the caller read.

    409 on a stale or missing `if_version`, naming the version the brand is
    at, so the caller re-reads and redoes the edit rather than overwriting
    somebody else's.
    """
    if not re.fullmatch(BRAND_NAME, brand):
        raise HTTPException(status_code=422, detail=f"{brand!r} is not a brand label")
    try:
        row = await db.put_brand(
            request.app.state.db,
            brand,
            body.settings.model_dump(exclude_none=True),
            if_version=body.if_version,
        )
    except db.BrandVersionConflict as exc:
        raise HTTPException(
            status_code=409,
            detail=f"{brand} is at version {exc.current}; re-read and send that as if_version",
        ) from exc
    log.info("Brand %s settings now at version %d", brand, row["version"])
    return row


async def _give_it_slots(request: Request) -> None:
    """Give a destination registered just now its brand's slots.

    The registration stands whatever happens here, and boot does this again.
    """
    try:
        await apply_config_slots(request.app.state.db, request.app.state.cfg)
    except Exception:  # noqa: BLE001 - see above
        log.exception("Registered, but its slots could not be applied; a restart does it")


@router.post("/api/accounts", response_model=Registered, dependencies=[Depends(require_token)])
async def register_account(request: Request, body: AccountRegistration) -> Registered:
    app = request.app
    expires_at = db.now() + timedelta(seconds=body.expires_in) if body.expires_in else None
    await db.upsert_account(
        app.state.db,
        account_id=body.account_id,
        access_token=body.access_token,
        username=body.username,
        expires_at=expires_at,
        brand=body.brand,
    )

    await _give_it_slots(request)
    detail = "stored"
    if body.subscribe:
        # Without this the account produces no webhooks at all, and the failure
        # looks exactly like "nobody is messaging us".
        try:
            await app.state.graph.subscribe_messages(token=body.access_token)
            detail = "stored and subscribed to messages"
        except GraphError as exc:
            log.warning("subscribed_apps failed for %s: %s", body.account_id, exc)
            detail = f"stored, but the messages subscription failed ({exc})"
    return Registered(detail=detail)


@router.post(
    "/api/accounts/youtube", response_model=Registered, dependencies=[Depends(require_token)]
)
async def register_youtube_account(
    request: Request, body: YouTubeAccountRegistration
) -> Registered:
    """Register a channel to publish to, and store what mints its tokens.

    Two writes rather than one, because the account row is the scheduling
    identity and the credentials are the secret. The credentials go first: an
    account row whose credentials never arrived is an account the scheduler
    would pick up and fail on, while credentials with no account row are inert.
    """
    conn = request.app.state.db
    await db.upsert_youtube_credentials(
        conn,
        channel_id=body.channel_id,
        client_id=body.client_id,
        client_secret=body.client_secret,
        refresh_token=body.refresh_token,
    )
    await db.upsert_account(
        conn,
        account_id=body.channel_id,
        # No Meta token exists for a channel. See the v10 migration for why the
        # column stays NOT NULL rather than being rebuilt to allow a null.
        access_token="",
        username=body.username,
        platform=db.PLATFORM_YOUTUBE,
        brand=body.brand,
    )
    # The channel id only. Nothing about the secret or the refresh token
    # reaches a log line, here or anywhere.
    log.info("Registered the YouTube channel %s", body.channel_id)
    await _give_it_slots(request)
    return Registered(detail=f"stored {body.channel_id}")


@router.post(
    "/api/accounts/tiktok", response_model=Registered, dependencies=[Depends(require_token)]
)
async def register_tiktok_account(
    request: Request, body: TikTokAccountRegistration
) -> Registered:
    """Register a TikTok account to publish to, and store what mints its tokens.

    Credentials first and the account row second, the same order as the YouTube
    route and for the same reason: an account row whose credentials never
    arrived is a row the scheduler picks up and fails on, while credentials
    with no account row are inert.
    """
    conn = request.app.state.db
    await db.upsert_tiktok_credentials(
        conn,
        open_id=body.open_id,
        client_key=body.client_key,
        client_secret=body.client_secret,
        refresh_token=body.refresh_token,
        refresh_expires_in=body.refresh_expires_in,
    )
    await db.upsert_account(
        conn,
        account_id=body.open_id,
        # No Meta token exists for a TikTok account. See the v10 migration for
        # why the column stays NOT NULL rather than being rebuilt to allow null.
        access_token="",
        username=body.username,
        platform=db.PLATFORM_TIKTOK,
        brand=body.brand,
    )
    # The open id only. Nothing about the secret or the refresh token reaches a
    # log line, here or anywhere.
    log.info("Registered the TikTok account %s", body.open_id)
    await _give_it_slots(request)
    return Registered(detail=f"stored {body.open_id}")


@router.post(
    "/api/accounts/facebook", response_model=Registered, dependencies=[Depends(require_token)]
)
async def register_facebook_account(
    request: Request, body: FacebookAccountRegistration
) -> Registered:
    """Register a Facebook Page to publish Reels to.

    **One write, where the other two destinations take two.** A Page access
    token is a token plus an expiry, which is what `accounts` already holds, so
    there is no credentials table to fill first and no ordering to get right.

    No `subscribed_apps` call, unlike `/api/accounts`. That subscription is
    what makes an Instagram account produce comment webhooks, and the keyword
    mechanic is that one surface. A Page here publishes and is never spoken to.
    """
    conn = request.app.state.db
    expires_at = db.now() + timedelta(seconds=body.expires_in) if body.expires_in else None
    await db.upsert_account(
        conn,
        account_id=body.page_id,
        access_token=body.access_token,
        username=body.username,
        expires_at=expires_at,
        platform=db.PLATFORM_FACEBOOK,
        brand=body.brand,
    )
    # The Page id only. Nothing about the token reaches a log line, here or
    # anywhere.
    log.info("Registered the Facebook Page %s", body.page_id)
    await _give_it_slots(request)
    return Registered(detail=f"stored {body.page_id}")


@router.post("/api/covers", response_model=CoverUploaded, dependencies=[Depends(require_token)])
async def upload_cover(
    request: Request,
    file: Annotated[UploadFile, File()],
    slug: Annotated[str, Form()] = "cover",
) -> CoverUploaded:
    payload = await file.read()
    if not payload:
        raise HTTPException(status_code=400, detail="empty upload")
    if len(payload) > _MAX_COVER_BYTES:
        raise HTTPException(status_code=413, detail="cover is too large")

    cfg = request.app.state.cfg
    name = safe_cover_name(slug, payload)
    covers_dir = Path(cfg.covers_dir)
    covers_dir.mkdir(parents=True, exist_ok=True)
    (covers_dir / name).write_bytes(payload)
    return CoverUploaded(name=name, url=f"{cfg.public_base_url}/covers/{name}")


@router.get("/covers/{name}")
async def serve_cover(request: Request, name: str) -> FileResponse:
    # Rebuilt from the basename rather than trusted, so no combination of dots
    # and slashes reaches a parent directory.
    cleaned = Path(name).name
    path = Path(request.app.state.cfg.covers_dir) / cleaned
    if not cleaned.endswith(".png") or not path.is_file():
        raise HTTPException(status_code=404, detail="no such cover")
    return FileResponse(path, media_type="image/png")


def _prune_media(directory: Path, *, keep: Container[str] = frozenset()) -> int:
    """Drop anything older than the TTL. Returns how many went.

    Called on upload rather than on a timer: uploads are the only thing that
    grows this directory, so that is exactly when it needs bounding, and it
    saves a background task that could fail silently.

    `keep` is the queue's exemption list, and it is load bearing. Age alone is
    the wrong rule once posts are scheduled days out: a ten post queue at one a
    day would have its last three videos deleted before their turn, and the
    symptom would be a publish failing with a 404 from Meta's fetcher a week
    after the upload that caused it.
    """
    cutoff = db.now() - timedelta(days=_MEDIA_TTL_DAYS)
    removed = 0
    for path in directory.glob("*"):
        # Extension check first, and it is not cosmetic. If this directory were
        # ever pointed at /state itself, an age sweep would delete
        # gateway.sqlite3 and every conversation in it. Only files this service
        # put here are eligible.
        if path.suffix.lower() not in _MEDIA_TYPES:
            continue
        if path.name in keep:
            continue
        try:
            if path.is_file() and datetime.fromtimestamp(path.stat().st_mtime, UTC) < cutoff:
                path.unlink()
                removed += 1
        except OSError as exc:  # a file vanishing under us is not an error
            log.debug("Could not prune %s: %s", path, exc)
    return removed


@router.post("/api/media", response_model=CoverUploaded, dependencies=[Depends(require_token)])
async def upload_media(
    request: Request,
    file: Annotated[UploadFile, File()],
    slug: Annotated[str, Form()] = "media",
) -> CoverUploaded:
    """Host a file Meta has to fetch, and hand back the URL it should fetch.

    Covers and videos both come through here. The video is the load bearing
    one: without a public URL there is no way to publish a Reel on the
    Instagram Login path at all.
    """
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in _MEDIA_TYPES:
        raise HTTPException(
            status_code=415,
            detail=f"unsupported type {suffix!r}, expected one of {sorted(_MEDIA_TYPES)}",
        )

    payload = await file.read()
    if not payload:
        raise HTTPException(status_code=400, detail="empty upload")
    limit = _MAX_VIDEO_BYTES if suffix == ".mp4" else _MAX_COVER_BYTES
    if len(payload) > limit:
        raise HTTPException(status_code=413, detail=f"{suffix} larger than {limit} bytes")

    cfg = request.app.state.cfg
    media_dir = Path(cfg.covers_dir)
    media_dir.mkdir(parents=True, exist_ok=True)
    pruned = _prune_media(media_dir, keep=await db.live_media_names(request.app.state.db))
    if pruned:
        log.info("Pruned %d media files past %d days", pruned, _MEDIA_TTL_DAYS)

    name = safe_cover_name(slug, payload).removesuffix(".png") + suffix
    (media_dir / name).write_bytes(payload)
    log.info("Hosting %s (%.1f MB)", name, len(payload) / 1_048_576)
    return CoverUploaded(name=name, url=f"{cfg.public_base_url}/media/{name}")


@router.post("/api/queue", response_model=Queued, dependencies=[Depends(require_token)])
async def enqueue(request: Request, body: QueueSubmission) -> Queued:
    """Take a rendered Reel into the schedule.

    The files are expected to be up already, through `/api/media`. This is
    checked rather than assumed: a row pointing at a file that is not there
    would fail at publish time, days later, with nobody watching.
    """
    cfg = request.app.state.cfg
    media_dir = Path(cfg.covers_dir)
    for name in (body.video_name, body.cover_name):
        if name and not (media_dir / name).is_file():
            raise HTTPException(status_code=400, detail=f"no uploaded media named {name!r}")

    if body.trial:
        # Trial Reels exist on Instagram only. Refused here rather than at
        # publish time, where it would fail days later with nobody watching.
        account = await db.get_account(request.app.state.db, body.account_id)
        platform = str(account["platform"] or db.PLATFORM_INSTAGRAM) if account else ""
        if platform != db.PLATFORM_INSTAGRAM:
            raise HTTPException(
                status_code=400,
                detail="a trial needs an Instagram destination, not "
                f"{platform or 'an unknown account'}",
            )

    if not cfg.scheduler_enabled:
        # Accepted anyway, because refusing would strand a video that is already
        # uploaded. Said plainly, because a queue nothing drains looks identical
        # to a queue that is working right up until the first slot is missed.
        log.warning("Post queued while GATEWAY_SCHEDULER_ENABLED is off; nothing will publish it")

    queued_id = await db.enqueue_post(
        request.app.state.db,
        account_id=body.account_id,
        video_name=body.video_name,
        cover_name=body.cover_name,
        caption=body.caption,
        keyword=body.keyword,
        link=body.link,
        repo_full_name=body.repo_full_name,
        approved=body.approved,
        slot_override=body.slot_override,
        title=body.title,
        recipe=body.recipe,
        hook=body.hook,
        trial=body.trial,
    )
    state = db.QUEUE_APPROVED if body.approved else db.QUEUE_DRAFT
    detail = (
        "queued and armed" if body.approved else "queued as a draft, approve it to arm it"
    )
    if not cfg.scheduler_enabled:
        detail += " (the scheduler is off, so nothing will publish it)"
    log.info("Queued %s as %d (%s)", body.video_name, queued_id, state)
    return Queued(id=queued_id, state=state, detail=detail)


@router.get("/api/queue", dependencies=[Depends(require_token)])
async def list_queue(
    request: Request,
    account_id: str | None = None,
    ig_user_id: str | None = None,
    brand: str | None = None,
    state: Annotated[list[_QueueState] | None, Query()] = None,
) -> dict:
    """The queue as the Mac sees it, whole unless `?state=` narrows it.

    `state` repeats, and a word that is not a state is a 422: an empty list
    for a typo would read as "nothing is waiting" and invite a batch.

    `complete` says no row was cut off. This route used to stop at the oldest
    200 per account without saying so, and a pipeline newer than its gateway
    has to tell the two apart, since only one of them can be counted.
    """
    rows: list = []
    ids = await _scope_ids(request, account_id, ig_user_id, brand)
    for one in ids:
        rows += await db.queued_posts(request.app.state.db, account_id=one, states=state)
    if len(ids) > 1:
        rows.sort(key=lambda row: (row["position"], row["id"]))
    return {
        "complete": True,
        "queue": [
            {
                "id": row["id"],
                "state": row["state"],
                "video_name": row["video_name"],
                "repo_full_name": row["repo_full_name"],
                "keyword": row["keyword"],
                "media_id": row["media_id"],
                "permalink": row["permalink"],
                "created_at": row["created_at"],
                "published_at": row["published_at"],
                "recipe": row["recipe"],
                "failure": row["failure"],
                # So the Mac can keep trial reposts out of the --max-queue
                # count and out of --history's "last publish wins".
                "trial": bool(row["trial"]),
            }
            for row in rows
        ]
    }


@router.post("/api/queue/cancel", dependencies=[Depends(require_token)])
async def cancel_queued(request: Request, body: QueueCancel) -> dict:
    """Cancel waiting posts of one brand, by repo or by row id.

    By repo it takes every platform at once, because one video is a row per
    platform and cancelling only some of them publishes the rest. By id it
    takes exactly the rows named, for a video that has no repo. Nothing else in
    the brand's line moves. The cooldown stays; `--unmark` lifts it.

    Drafts and approved posts only. A failed post or an old claim may be live
    already, and a person reads that row in the panel first. `in_flight` names
    what a slot is publishing now, since that one was not stopped.
    """
    conn = request.app.state.db
    wanted = (body.repo_full_name or "").lower()
    ids = set(body.ids or ())
    cancelled, in_flight = [], []
    waiting = (db.QUEUE_DRAFT, db.QUEUE_APPROVED, db.QUEUE_CLAIMED)
    for account_id in await db.accounts_for_brand(conn, body.brand):
        for row in await db.queued_posts(conn, account_id=account_id, states=waiting):
            repo = str(row["repo_full_name"] or "").lower()
            if not (int(row["id"]) in ids if ids else repo == wanted):
                continue
            one = {"id": row["id"], "account_id": account_id, "was": row["state"]}
            stop = row["state"] != db.QUEUE_CLAIMED
            if stop and await db.cancel_queued(conn, int(row["id"])):
                cancelled.append(one)
            else:
                in_flight.append(one)
    log.info("Cancelled %d post(s) of %s for %s", len(cancelled), wanted or sorted(ids), body.brand)
    return {"cancelled": cancelled, "in_flight": in_flight}


@router.post("/api/queue/publish", dependencies=[Depends(require_token)])
async def send_queued(request: Request, body: QueueSend) -> dict:
    """Publish named posts of one brand now, for `--send`.

    The panel's "Publish now" for the holder of the queue token, who can
    already queue an armed post for the next slot. Stricter than the button,
    since nobody reads the row first: only a draft or an approved post, never
    one that failed or has an upload at the platform, and never on a paused
    destination. Slots are not touched.

    `refused` says why for each post left alone. It returns before the posts
    exist, so the caller reads the queue for how they ended.
    """
    conn = request.app.state.db
    started, refused = [], []
    mine = set(await db.accounts_for_brand(conn, body.brand))
    for queued_id in dict.fromkeys(body.ids):
        row = await db.get_queued(conn, queued_id)
        account = await db.get_account(conn, str(row["account_id"])) if row else None
        why = ""
        if row is None or account is None or str(row["account_id"]) not in mine:
            why = f"not a post of {body.brand}"
        elif row["state"] not in (db.QUEUE_DRAFT, db.QUEUE_APPROVED):
            why = f"it is {row['state']}"
        elif row["container_id"]:
            why = "an upload exists at the platform and may be live"
        elif not account["active"]:
            why = f"{account['platform']} is paused"
        else:
            if row["state"] == db.QUEUE_DRAFT:
                await db.set_queue_state(conn, queued_id, db.QUEUE_APPROVED, reset_attempts=True)
            if not await db.claim_queued(conn, queued_id):
                why = "a slot took it first"
        if why:
            refused.append({"id": queued_id, "why": why})
            continue
        claimed = await db.get_queued(conn, queued_id)
        scheduler.start_publish(request.app.state, account=account, queued=claimed)
        started.append({"id": queued_id, "platform": account["platform"]})
    log.info("Send now for %s: started %s, refused %s", body.brand, started, refused)
    return {"started": started, "refused": refused}


@router.get("/api/covered", dependencies=[Depends(require_token)])
async def list_covered(
    request: Request,
    account_id: str | None = None,
    ig_user_id: str | None = None,
    brand: str | None = None,
) -> dict:
    """Every repo already committed to, so the Mac can skip it before scraping.

    Discovery drops a covered repo before enrichment, so this arriving first
    costs nothing and saves a README fetch on every repo it excludes. The Mac
    merges it into `data/used_repos.json` rather than trusting it outright:
    `--posted` marks repos this service never hears about, and a merge that
    replaced would quietly un-cover them.

    **`subjects` is added when a brand is named**: every key that brand's
    table holds, people included. `covered` stays repos only, in the shape an
    older render host parses, so an episode's subject had nowhere to be read
    back from until this.
    """
    ids = await _scope_ids(request, account_id, ig_user_id, brand)
    newest: dict[str, dict] = {}
    for one in ids:
        for row in await db.covered_repos(request.app.state.db, one):
            seen = newest.get(row["repo_full_name"])
            if seen is None or row["covered_at"] > seen["covered_at"]:
                newest[row["repo_full_name"]] = row
    body: dict = {"covered": sorted(newest.values(), key=lambda r: r["covered_at"])}
    if brand is not None:
        body["subjects"] = [
            dict(row) for row in await db.covered_subjects(request.app.state.db, brand)
        ]
    return body


@router.post("/api/covered", response_model=Registered, dependencies=[Depends(require_token)])
async def record_covered(request: Request, body: CoveredSubject) -> Registered:
    """Record a commitment, newest date wins.

    What `--posted`, an episode's enqueue and the one-off import of the render
    host's `used_repos.json` write. An older date for a subject already covered
    changes nothing, and the reply says which happened.
    """
    committed = body.committed_at or db.now()
    if committed.tzinfo is None:
        committed = committed.replace(tzinfo=UTC)
    changed = await db.record_covered(
        request.app.state.db,
        brand=body.brand,
        subject_key=body.subject_key,
        committed_at=committed.isoformat(),
        source=body.source,
    )
    return Registered(
        detail=(
            f"{body.subject_key} covered for {body.brand} from {committed.date()}"
            if changed
            else f"{body.subject_key} was already covered for {body.brand} from a later date"
        )
    )


@router.delete(
    "/api/covered/{subject_key:path}",
    response_model=Registered,
    dependencies=[Depends(require_token)],
)
async def forget_covered(request: Request, subject_key: str, brand: str) -> Registered:
    """Take a commitment back out, which is what `--unmark` means.

    Needs the brand, because one identity cancelling a post must not lift the
    cooldown for another that also covered the subject. Idempotent, like the
    rendered list's delete.
    """
    removed = await db.forget_covered(request.app.state.db, brand=brand, subject_key=subject_key)
    return Registered(
        detail=(
            f"{subject_key} is no longer covered for {brand}"
            if removed
            else f"{subject_key} was not covered for {brand}"
        )
    )


@router.get("/api/rendered", dependencies=[Depends(require_token)])
async def list_rendered(
    request: Request,
    account_id: str | None = None,
    ig_user_id: str | None = None,
    brand: str | None = None,
) -> dict:
    """Every repo a Reel has already been built for, so the Mac skips rebuilding.

    Separate from `/api/covered` because the two are not the same promise. That
    one is a commitment and the Mac merges it into the store the cooldown is
    counted from. This is reversible, costs no cooldown, and exists only to
    stop a batch spending a script and a render on a video already on disk.
    """
    first: dict[str, Any] = {}
    for one in await _scope_ids(request, account_id, ig_user_id, brand):
        for row in await db.rendered_repos_list(request.app.state.db, one):
            seen = first.get(row["repo_full_name"])
            if seen is None or row["rendered_at"] < seen["rendered_at"]:
                first[row["repo_full_name"]] = row
    rows = sorted(first.values(), key=lambda row: row["rendered_at"])
    return {
        "rendered": [
            {
                "repo_full_name": row["repo_full_name"],
                "run_folder": row["run_folder"],
                "rendered_at": row["rendered_at"],
            }
            for row in rows
        ]
    }


@router.post("/api/rendered", response_model=Registered, dependencies=[Depends(require_token)])
async def record_rendered(request: Request, body: RenderedRepo) -> Registered:
    """Note that a Reel for this repo exists, so discovery stops rebuilding it.

    Called when a render finishes, which is earlier and weaker than everything
    else that writes to this service. Nothing is uploaded, no slot is taken and
    no cooldown starts. `DELETE` takes it back out when the video is rejected.
    """
    await db.record_rendered(
        request.app.state.db,
        repo_full_name=body.repo_full_name,
        account_id=body.account_id,
        run_folder=body.run_folder,
        score=body.score,
        # Stored as the JSON it arrived as. Nothing here queries inside it, and
        # the panel is the only reader.
        score_breakdown=json.dumps(body.score_breakdown) if body.score_breakdown else "",
    )
    log.info("Recorded a render of %s (%s)", body.repo_full_name, body.run_folder or "no folder")
    return Registered(detail=f"{body.repo_full_name} recorded as rendered")


@router.delete(
    "/api/rendered/{owner}/{repo}",
    response_model=Registered,
    dependencies=[Depends(require_token)],
)
async def forget_rendered(
    request: Request,
    owner: str,
    repo: str,
    account_id: str | None = None,
    ig_user_id: str | None = None,
) -> Registered:
    """Forget a render, so a rejected video stops blocking its repo.

    Idempotent, and says which it was. `--unmark` clears the local cooldown and
    calls this in the same breath, and it must not fail on the common case of a
    repo that was marked by hand and never rendered here.
    """
    full_name = f"{owner}/{repo}"
    removed = await db.forget_rendered(
        request.app.state.db, full_name, _account(account_id, ig_user_id)
    )
    log.info("Forgot %d render record(s) for %s", removed, full_name)
    return Registered(
        detail=(
            f"{full_name} is no longer recorded as rendered"
            if removed
            else f"{full_name} was not recorded as rendered"
        )
    )


@router.get("/api/results", dependencies=[Depends(require_token)])
async def list_results(
    request: Request,
    account_id: str | None = None,
    ig_user_id: str | None = None,
    brand: str | None = None,
    limit: Annotated[int, Query(ge=1, le=10_000)] = 100,
) -> dict:
    """How the published Reels did, for the machine that writes the next one.

    `limit` is how many of each account's newest posts to look at. The default
    suits the scriptwriter; the trial picker wants posts older than that.

    The Posts page answers this for a person. This answers it for the
    scriptwriter, which until now wrote every script as though it were the
    first: the pipeline generated, published and measured, and the measurement
    reached a web page and stopped. Nothing that decided what to say had ever
    seen what happened last time.

    `skip_rate` is the field worth carrying. It is the share who scrolled past
    inside the first three seconds, so it scores the opening on its own,
    separately from the length, the pacing and everything the voice says after
    it. The repo name comes along because it is what the Mac can join on: this
    service never sees a hook, and the run folder that does is on the laptop.

    Posts with no reading yet are omitted rather than sent as zeroes. A zero
    skip rate reads as a perfect hook, and the newest post always has one.

    **Instagram only, structurally and on purpose.** `skip_rate` is the share
    who scrolled past inside three seconds, and it is the one number the loop
    turns on. YouTube's `averageViewPercentage` scores a whole video and TikTok
    exposes no retention metric at all, so there is nothing to substitute.
    Other platforms' numbers belong in the insights table and on the Posts
    page; feeding them here would corrupt the single measurement everything
    else is argued from. F5.

    The `skip_rate` filter below already excluded them, because nothing else
    can produce one. The platform filter says so rather than relying on that,
    which would be a rule holding by accident.
    """
    conn = request.app.state.db
    rows: list = []
    readings: dict = {}
    counts: dict = {}
    for one in await _scope_ids(request, account_id, ig_user_id, brand):
        rows += await db.published_media(conn, one, limit=limit)
        readings.update(await db.latest_insights(conn, one, platform=db.PLATFORM_INSTAGRAM))
        counts.update(await db.reading_counts(conn, one, platform=db.PLATFORM_INSTAGRAM))

    results = []
    for row in rows:
        reading = readings.get(row["media_id"])
        if not reading or not reading["skip_rate"]:
            continue
        results.append(
            {
                "media_id": row["media_id"],
                "repo_full_name": row["repo_full_name"],
                "published_at": row["published_at"],
                # When the video was made, as against when it went out. The
                # queue runs days deep, so these are different questions and
                # only the first one can be grouped by a code change.
                "created_at": row["created_at"],
                "recipe": row["recipe"],
                # The opening that earned or lost the audience. Sent from here
                # rather than looked up on the asking machine, which is how a
                # hook that never shipped got reported as the one that scored.
                "hook": row["hook"],
                # A trial repost reached non-followers only, so its numbers are
                # a different audience's. Callers that learn from the results
                # leave these out; `--cohorts trial` compares them.
                "trial": bool(row["trial"]),
                "views": reading["views"],
                "reach": reading["reach"],
                "skip_rate": reading["skip_rate"],
                "avg_watch_ms": reading["avg_watch_ms"],
                # How many times this post has been read, so a caller can tell
                # a settled number from one still arriving. A Reel reaches
                # about 99 percent of its final views by the third reading.
                "readings": counts.get(row["media_id"], 0),
                # Already collected and never sent. Skip rate scores the
                # opening; nothing scored whether the video was worth passing
                # on, so every analysis this feeds optimised the one metric
                # that happened to be exposed.
                "likes": reading["likes"],
                "comments": reading["comments"],
                "saved": reading["saved"],
                "shares": reading["shares"],
            }
        )
    return {"results": results}


@router.get("/media/{name}")
async def serve_media(request: Request, name: str) -> FileResponse:
    cleaned = Path(name).name
    media_type = _MEDIA_TYPES.get(Path(cleaned).suffix.lower())
    path = Path(request.app.state.cfg.covers_dir) / cleaned
    if media_type is None or not path.is_file():
        raise HTTPException(status_code=404, detail="no such media")
    return FileResponse(path, media_type=media_type)
