"""Trial reposts: a past Reel posted again as an Instagram Trial Reel.

A trial has a lane of its own. The failure worth guarding is a crossing: a
repost taking tonight's render's slot, or a fresh render going out as a trial
that no follower is ever shown.
"""

from __future__ import annotations

import json

import httpx
import pytest

from gateway import db, schedule, scheduler
from gateway.metrics import Metrics
from tests.gateway_harness import ACCOUNT, settings
from tests.test_gateway_scheduler import PublishingMeta, graph_for


@pytest.fixture
def cfg(tmp_path):
    return settings(
        tmp_path, scheduler_enabled=True, publish_poll_interval_s=0.001,
        publish_timeout_s=2, public_base_url="https://gate.example.test",
    )


@pytest.fixture
async def conn(cfg):
    connection = await db.connect(cfg.db_path)
    await db.upsert_account(connection, account_id=ACCOUNT, access_token="tok")
    yield connection
    await connection.close()


class RecordingMeta(PublishingMeta):
    """Keeps the query of every container call, which is where trial_params goes."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.containers: list[dict[str, str]] = []

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/media") and request.method == "POST":
            self.containers.append(dict(request.url.params))
        return super()._handle(request)


async def queue(conn, name: str, *, trial: bool) -> int:
    return await db.enqueue_post(
        conn, account_id=ACCOUNT, video_name=name, cover_name=None, caption="hi",
        keyword="UV", link="https://github.com/astral-sh/uv", repo_full_name="astral-sh/uv",
        approved=True, trial=trial,
    )


async def slot_now(conn, *, trial: bool) -> None:
    local = db.now()
    await db.add_slot(
        conn, account_id=ACCOUNT, hour=local.hour, minute=local.minute, tz="UTC", trial=trial,
    )


async def test_a_trial_slot_publishes_the_trial_as_a_trial_reel(conn, cfg):
    meta = RecordingMeta()
    fresh = await queue(conn, "fresh.mp4", trial=False)
    repost = await queue(conn, "repost.mp4", trial=True)
    await slot_now(conn, trial=True)

    await scheduler.tick_once(conn, graph_for(meta, cfg), cfg, Metrics())

    assert (await db.get_queued(conn, repost))["state"] == db.QUEUE_PUBLISHED
    assert (await db.get_queued(conn, fresh))["state"] == db.QUEUE_APPROVED
    sent = json.loads(meta.containers[0]["trial_params"])
    assert sent == {"graduation_strategy": "SS_PERFORMANCE"}


async def test_a_normal_slot_never_takes_a_trial(conn, cfg):
    meta = RecordingMeta()
    repost = await queue(conn, "repost.mp4", trial=True)  # first in line
    fresh = await queue(conn, "fresh.mp4", trial=False)
    await slot_now(conn, trial=False)

    await scheduler.tick_once(conn, graph_for(meta, cfg), cfg, Metrics())

    assert (await db.get_queued(conn, fresh))["state"] == db.QUEUE_PUBLISHED
    assert (await db.get_queued(conn, repost))["state"] == db.QUEUE_APPROVED
    assert "trial_params" not in meta.containers[0]


async def test_an_empty_trial_slot_waits_rather_than_taking_a_fresh_video(conn, cfg):
    meta = RecordingMeta()
    fresh = await queue(conn, "fresh.mp4", trial=False)
    await slot_now(conn, trial=True)

    assert await scheduler.tick_once(conn, graph_for(meta, cfg), cfg, Metrics()) == 0
    assert (await db.get_queued(conn, fresh))["state"] == db.QUEUE_APPROVED
    assert meta.containers == []


def test_kind_trial_parses_and_anything_else_is_refused():
    specs = schedule.parse_slots(
        "16:10 Europe/Oslo brand=thenightlybuild kind=trial\n08:10 Europe/Oslo"
    )
    assert [s.trial for s in specs] == [True, False]
    try:
        schedule.parse_slots("16:10 kind=trail")
    except schedule.SlotSpecError as exc:
        assert "trail" in str(exc)
    else:
        raise AssertionError("a misspelt kind was accepted")


async def test_config_sync_keeps_a_trial_slot_apart_from_a_normal_one(conn):
    specs = schedule.parse_slots("16:10 Europe/Oslo kind=trial\n16:10 Europe/Oslo")
    await db.sync_config_slots(conn, ACCOUNT, specs)
    rows = await db.all_slots(conn, ACCOUNT)
    assert sorted(bool(r["trial"]) for r in rows) == [False, True]

    # Unchanged on the next boot: same ids, so the derived jitter stays put.
    ids = {r["id"] for r in rows}
    await db.sync_config_slots(conn, ACCOUNT, specs)
    assert {r["id"] for r in await db.all_slots(conn, ACCOUNT)} == ids


async def test_results_say_which_posts_were_trials(conn):
    repost = await queue(conn, "repost.mp4", trial=True)
    await db.mark_queue_published(conn, repost, media_id="m-trial", permalink=None)
    rows = await db.published_media(conn, ACCOUNT)
    assert [bool(r["trial"]) for r in rows if r["media_id"] == "m-trial"] == [True]


async def test_a_trial_does_not_restart_the_cooldown(conn):
    """The newest commitment wins, so a trial's row or its published post would
    otherwise put a repo from months ago back on cooldown."""
    first = await queue(conn, "first.mp4", trial=False)
    trial = await queue(conn, "trial.mp4", trial=True)
    await conn.execute(
        "UPDATE queued_posts SET created_at = '2026-08-01T00:00:00+00:00', media_id = 'm1' "
        "WHERE id = ?", (first,),
    )
    await conn.execute("UPDATE queued_posts SET media_id = 'm2' WHERE id = ?", (trial,))
    await conn.commit()
    for media_id in ("m1", "m2"):
        await db.register_post(
            conn, media_id=media_id, account_id=ACCOUNT, keyword="UV",
            link="https://github.com/astral-sh/uv",
        )

    [row] = await db.covered_repos(conn, ACCOUNT)

    assert row["covered_at"].startswith("2026-08-01")
