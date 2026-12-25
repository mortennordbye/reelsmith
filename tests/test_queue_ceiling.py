"""The queue as the pipeline reads it once an account has a long history.

`GET /api/queue` used to stop at the oldest 200 rows per account. Past that
every row it sent was already published, so the ceiling read 0 every night and
the nightly rendered into a line nobody could see. The gateway deploys itself
and the render host is pulled, so both orders of update are covered here.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

import main
from config import Settings
from gateway import db
from gateway.api import _QueueState
from gateway.app import create_app
from pipeline import gateway
from tests.gateway_harness import ACCOUNT, API_TOKEN, CHANNEL, OPEN_ID, FakeMeta, settings

AUTH = {"Authorization": f"Bearer {API_TOKEN}"}
BRAND = "thenightlybuild"
OLD = datetime(2026, 6, 1, tzinfo=UTC)
HISTORY = 230


@pytest.fixture
def cfg() -> Settings:
    return Settings(
        github_token="x", ig_user_id=ACCOUNT, youtube_channel_id=CHANNEL,
        tiktok_open_id=OPEN_ID, brand=BRAND, gateway_url="https://gate.example.test",
        gateway_token=API_TOKEN, _env_file=None,
    )


@pytest.fixture
async def live(tmp_path):
    """The real gateway with no history, and an HTTP client on it."""
    async with FakeMeta().client() as fake:
        app = create_app(settings(tmp_path), http=fake, background=False)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://gate.example.test",
                headers=AUTH,
            ) as http,
        ):
            conn = app.state.db
            for account, platform in (
                (ACCOUNT, "instagram"), (CHANNEL, "youtube"), (OPEN_ID, "tiktok"),
            ):
                await db.upsert_account(conn, account_id=account, access_token="tok")
                await conn.execute(
                    "UPDATE accounts SET brand = ?, platform = ? WHERE account_id = ?",
                    (BRAND, platform, account),
                )
            await conn.commit()
            yield http, conn


async def add(conn, name, *, state="approved", account=ACCOUNT, trial=False, day=0) -> None:
    """One row, straight into the table: hundreds of uploads would test nothing."""
    when = (OLD + timedelta(days=day)).isoformat()
    published = state == "published"
    await conn.execute(
        "INSERT INTO queued_posts (account_id, state, video_name, caption, repo_full_name, "
        "keyword, link, position, created_at, published_at, media_id, trial) "
        "VALUES (?, ?, ?, '', ?, 'K', '', "
        "(SELECT COALESCE(MAX(position), 0) + 1 FROM queued_posts), ?, ?, ?, ?)",
        (account, state, f"{name}.mp4", f"o/{name}", when, when if published else None,
         f"m-{account}-{name}" if published else None, int(trial)),
    )


async def history(conn, account=ACCOUNT) -> None:
    for i in range(HISTORY):
        await add(conn, f"old{i}", state="published", account=account, day=i // 3)
    await conn.commit()


async def answered(http, call):
    """Run a pipeline read against the live app and return what it made of it.

    The pipeline's client is synchronous and the app is not, so the request is
    recorded, sent for real, and the real answer handed back.
    """
    seen = []

    def record(request):
        seen.append(request)
        return httpx.Response(503)

    call(httpx.Client(transport=httpx.MockTransport(record)))
    reply = await http.get(str(seen[0].url))
    assert reply.status_code == 200, reply.text
    return call(httpx.Client(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json=reply.json())
    )))


def old_gateway(rows):
    """What the route did before: `state` ignored, the first 200, no marker."""
    return httpx.Client(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json={"queue": rows[:200]})
    ))


# --- The ceiling -------------------------------------------------------------


async def test_waiting_posts_are_counted_behind_more_than_200_published(live, cfg):
    http, conn = live
    await history(conn)
    for i in range(4):
        await add(conn, f"new{i}")
    await add(conn, "new4", state="draft")
    await conn.commit()

    count = await answered(http, lambda c: gateway.fetch_pending_count(cfg, client=c))

    assert count == 5


async def test_only_videos_on_the_main_schedule_count(live, cfg):
    """Not rows times platforms, not trials, not a paused TikTok's backlog."""
    http, conn = live
    await history(conn)
    for i in range(3):
        for account in (ACCOUNT, CHANNEL, OPEN_ID):
            await add(conn, f"new{i}", account=account)
    for i in range(210):
        await add(conn, f"stuck{i}", account=OPEN_ID)
    await add(conn, "old1", trial=True)
    await add(conn, "new0")  # the same video twice is one video
    for state in ("failed", "cancelled", "claimed"):
        await add(conn, state, state=state)
    await conn.execute("UPDATE accounts SET active = 0 WHERE account_id = ?", (OPEN_ID,))
    await conn.commit()

    count = await answered(http, lambda c: gateway.fetch_pending_count(cfg, client=c))

    assert count == 3


async def test_a_render_host_not_yet_pulled_sees_the_waiting_rows_too(live):
    """It sends no `state` and counts what comes back, so the plain answer has
    to hold everything."""
    http, conn = live
    await history(conn)
    await add(conn, "new")
    await conn.commit()

    body = (await http.get("/api/queue", params={"account_id": ACCOUNT})).json()

    assert body["complete"] is True
    assert len(body["queue"]) == HISTORY + 1
    assert body["queue"][-1]["state"] == "approved"


def test_an_old_gateway_with_a_full_page_is_unknown_never_zero(cfg):
    rows = [{"state": "published"}] * HISTORY + [{"state": "approved"}] * 9

    assert gateway.fetch_pending_count(cfg, client=old_gateway(rows)) is None


def test_an_old_gateway_with_a_short_list_can_still_be_counted(cfg):
    rows = [{"state": "published"}] * 190 + [{"state": "approved", "video_name": "a.mp4"}]

    assert gateway.fetch_pending_count(cfg, client=old_gateway(rows)) == 1


@pytest.mark.parametrize("body", [{}, {"queue": None}, []])
def test_an_answer_with_no_queue_in_it_is_unknown(cfg, body):
    client = httpx.Client(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json=body)
    ))
    assert gateway.fetch_pending_count(cfg, client=client) is None


def test_an_account_with_no_destination_never_counts_everyones_queue(cfg):
    bare = cfg.model_copy(update={"ig_user_id": "", "youtube_channel_id": "",
                                  "tiktok_open_id": ""})
    rows = [{"state": "approved"}]

    assert gateway.fetch_pending_count(bare, client=old_gateway(rows)) is None


# --- The state filter --------------------------------------------------------


async def test_state_filters_and_repeats(live):
    http, conn = live
    for state in db.QUEUE_STATES:
        await add(conn, state, state=state)
    await conn.commit()

    async def states(*wanted):
        rows = (await http.get("/api/queue", params={"state": wanted})).json()["queue"]
        return {row["state"] for row in rows}

    assert await states("draft") == {"draft"}
    assert await states("draft", "approved") == {"draft", "approved"}
    assert await states(*db.QUEUE_STATES) == set(db.QUEUE_STATES)


async def test_a_misspelt_state_is_refused_rather_than_answered_with_nothing(live):
    http, _ = live
    assert (await http.get("/api/queue", params={"state": "aproved"})).status_code == 422


def test_the_filter_knows_every_state():
    assert set(_QueueState.__args__) == set(db.QUEUE_STATES)


# --- Trials and the history listing ------------------------------------------


async def test_a_waiting_trial_and_a_recent_publish_are_visible(live, cfg):
    http, conn = live
    await history(conn)
    await add(conn, "recent", state="published", day=200)
    await add(conn, "old1", trial=True)
    await conn.commit()

    rows = await answered(http, lambda c: gateway.fetch_queue(cfg, client=c, whole=True))

    assert main.trial_mod.waiting(rows) == 1
    assert main.trial_mod.tried([], rows) == {"o/old1"}
    assert "o/recent" in {r["repo_full_name"] for r in rows if r["published_at"]}


def test_a_cut_list_is_shown_but_never_decided_on(cfg):
    rows = [{"state": "published"}] * HISTORY

    assert len(gateway.fetch_queue(cfg, client=old_gateway(rows))) == 200
    assert gateway.fetch_queue(cfg, client=old_gateway(rows), whole=True) is None


def test_trials_ask_for_the_whole_queue_and_every_result(cfg, monkeypatch, tmp_path):
    asked = {}
    monkeypatch.setattr(main.gateway, "fetch_queue",
                        lambda _cfg, **kw: asked.update(queue=kw) or [])
    monkeypatch.setattr(main.gateway, "fetch_results",
                        lambda _cfg, **kw: asked.update(results=kw) or [])
    monkeypatch.setattr(main.results_mod, "run_dirs_by_repo", lambda _dir: {})

    main._trial_repost(cfg, 1, dry=True)

    assert asked["queue"] == {"whole": True}
    assert asked["results"]["limit"] > 1000


# --- The other lists that stopped early --------------------------------------


async def test_covered_and_rendered_hold_more_than_500(live):
    http, conn = live
    for i in range(520):
        await add(conn, f"r{i}", state="published", day=i)
        await conn.execute(
            "INSERT INTO rendered_repos (repo_full_name, account_id, run_folder, rendered_at) "
            "VALUES (?, ?, '', ?)",
            (f"o/r{i}", ACCOUNT, (OLD + timedelta(days=i)).isoformat()),
        )
    await conn.commit()

    for path, key in (("/api/covered", "covered"), ("/api/rendered", "rendered")):
        body = (await http.get(path, params={"account_id": ACCOUNT})).json()
        names = {row["repo_full_name"] for row in body[key]}
        assert {"o/r0", "o/r519"} <= names, path
        assert len(names) == 520, path


async def test_results_reach_past_100_only_when_asked(live, cfg):
    http, conn = live
    await history(conn)
    for i in range(HISTORY):
        await db.record_insights(
            conn, media_id=f"m-{ACCOUNT}-old{i}", account_id=ACCOUNT,
            metrics={"views": 900, "skip_rate": 60.0},
        )

    plain = await answered(http, lambda c: gateway.fetch_results(cfg, client=c))
    deep = await answered(http, lambda c: gateway.fetch_results(cfg, client=c, limit=10_000))

    assert len(plain) == 100
    assert len(deep) == HISTORY
    assert json.dumps(plain) == json.dumps(deep[:100])
    assert (await http.get("/api/results", params={"limit": 0})).status_code == 422
