"""Cancelling one repo's waiting posts from the pipeline, on every platform.

One video is a row per platform. Cancelling one of them and missing the others
publishes the video that was meant to stay in.
"""

from __future__ import annotations

import httpx

from gateway import db
from pipeline import gateway
from tests.gateway_harness import ACCOUNT, CHANNEL
from tests.test_queue_ceiling import BRAND, add, cfg, live  # noqa: F401 - fixtures


async def states(conn) -> dict:
    rows = await conn.execute_fetchall("SELECT video_name, account_id, state FROM queued_posts")
    return {(name.removesuffix(".mp4"), account): state for name, account, state in rows}


async def cancel(http, repo, brand=BRAND):
    return await http.post("/api/queue/cancel", json={"brand": brand, "repo_full_name": repo})


async def test_every_waiting_row_of_the_repo_goes_and_nothing_else_moves(live):  # noqa: F811
    http, conn = live
    await add(conn, "WinRust")
    await add(conn, "WinRust", account=CHANNEL, state="draft")
    await add(conn, "other")

    reply = await cancel(http, "O/winrust")

    assert {row["account_id"] for row in reply.json()["cancelled"]} == {ACCOUNT, CHANNEL}
    assert await states(conn) == {
        ("WinRust", ACCOUNT): "cancelled",
        ("WinRust", CHANNEL): "cancelled",
        ("other", ACCOUNT): "approved",
    }


async def test_a_post_that_went_out_or_is_going_out_stays(live):  # noqa: F811
    http, conn = live
    await add(conn, "x", state="published")
    await add(conn, "x", state="failed")
    await add(conn, "x", state="claimed", account=CHANNEL)
    await conn.execute(
        "UPDATE queued_posts SET claimed_at = ? WHERE state = 'claimed'", (db.iso(db.now()),)
    )
    await conn.commit()

    reply = (await cancel(http, "o/x")).json()

    assert reply["cancelled"] == []
    assert [row["account_id"] for row in reply["in_flight"]] == [CHANNEL]
    left = await conn.execute_fetchall("SELECT state FROM queued_posts")
    assert sorted(state for (state,) in left) == ["claimed", "failed", "published"]


async def test_another_brand_and_a_missing_token_reach_nothing(live):  # noqa: F811
    http, conn = live
    await add(conn, "x")

    assert (await cancel(http, "o/x", brand="someoneelse")).json()["cancelled"] == []
    refused = await http.post(
        "/api/queue/cancel", json={"brand": BRAND, "repo_full_name": "o/x"},
        headers={"Authorization": "Bearer wrong"},
    )
    assert refused.status_code == 401
    assert await states(conn) == {("x", ACCOUNT): "approved"}


def test_a_gateway_without_the_route_is_none_and_not_nothing_waiting(cfg):  # noqa: F811
    old = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(405)))
    assert gateway.cancel_queued(cfg, "o/x", client=old) is None
