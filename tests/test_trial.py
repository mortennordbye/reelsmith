"""Trial reposts on the pipeline's side: which past Reels to try again, and
keeping their numbers out of everything that learns from results.

A trial reached non-followers only. Its readings joined on the repo name would
replace the first post's, so the scriptwriter would learn from an audience the
next video is not made for.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from config import Settings
from pipeline import gateway, results, trial

IG = "17841400000000000"
NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)


def post(repo, *, days_ago=40, watch=10_000, views=1000, saved=5, readings=5, trial_=False):
    return {
        "repo_full_name": repo,
        "published_at": (NOW - timedelta(days=days_ago)).isoformat(),
        "avg_watch_ms": watch, "views": views, "saved": saved, "readings": readings,
        "trial": trial_,
    }


@pytest.fixture
def cfg() -> Settings:
    return Settings(
        github_token="x", ig_user_id=IG, gateway_url="https://gate.example.test",
        gateway_token="t", _env_file=None,
    )


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_the_best_settled_old_post_is_picked_first():
    rows = [
        post("a/weak", watch=5_000, saved=1),
        post("b/strong", watch=14_000, saved=20),
        post("c/middle", watch=9_000, saved=8),
    ]
    assert [r["repo_full_name"] for r in trial.pick(rows, now=NOW, count=2)] == [
        "b/strong", "c/middle",
    ]


def test_young_unsettled_tried_and_trial_rows_are_never_picked():
    rows = [
        post("a/young", days_ago=10, watch=99_000),
        post("b/unsettled", readings=2, watch=99_000),
        post("c/tried", watch=99_000),
        post("d/a-trial", watch=99_000, trial_=True),
        post("e/fine"),
        post("f/never-took-off", views=172, saved=7, watch=99_000),
    ]
    picked = trial.pick(rows, now=NOW, exclude={"c/tried"}, count=5)
    assert [r["repo_full_name"] for r in picked] == ["e/fine"]


def test_tried_counts_published_trials_and_waiting_ones_but_not_cancelled():
    done = trial.tried(
        [post("a/out", trial_=True), post("b/first")],
        [
            {"repo_full_name": "c/waiting", "trial": True, "state": "approved"},
            {"repo_full_name": "d/cancelled", "trial": True, "state": "cancelled"},
        ],
    )
    assert done == {"a/out", "c/waiting"}


def test_results_leave_trials_out_unless_asked(cfg):
    def handler(request):
        rows = [post("a/first"), post("a/first", trial_=True)]
        return httpx.Response(200, json={"results": rows})

    plain = gateway.fetch_results(cfg, client=_client(handler))
    both = gateway.fetch_results(cfg, client=_client(handler), include_trials=True)
    assert [r["trial"] for r in plain] == [False]
    assert len(both) == 2


def test_a_waiting_trial_does_not_count_against_the_nightly_ceiling(cfg):
    def handler(request):
        return httpx.Response(200, json={"queue": [
            {"state": "approved"}, {"state": "approved", "trial": True},
        ]})

    assert gateway.fetch_pending_count(cfg, client=_client(handler)) == 1


def test_enqueue_sends_trial_only_when_set(cfg):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"id": 1, "state": "approved"})

    gateway.enqueue("a.mp4", "https://github.com/a/b", cfg, client=_client(handler))
    gateway.enqueue("a.mp4", "https://github.com/a/b", cfg, client=_client(handler), trial=True)
    assert "trial" not in sent[0]
    assert sent[1]["trial"] is True


def test_enqueue_sends_a_pin_only_when_set(cfg):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"id": 1, "state": "approved"})

    when = datetime(2026, 12, 13, 6, 30, tzinfo=UTC)
    gateway.enqueue("a.mp4", "", cfg, client=_client(handler))
    gateway.enqueue("a.mp4", "", cfg, client=_client(handler), slot_override=when)
    assert "slot_override" not in sent[0]
    assert datetime.fromisoformat(sent[1]["slot_override"]) == when


def test_a_bare_pin_is_local_time():
    import main

    pin = main._parse_pin("2026-12-13T07:30")
    assert pin.tzinfo is not None
    assert pin.replace(tzinfo=None) == datetime(2026, 12, 13, 7, 30)
    assert main._parse_pin("2026-12-13T07:30+01:00").utcoffset() == timedelta(hours=1)
    assert main._parse_pin(None) is None


def test_the_run_folder_that_shipped_is_found_per_repo(tmp_path):
    for day, name in (("2026-10-01", "a-b.v1"), ("2026-10-02", "a-b")):
        run = tmp_path / day / name
        run.mkdir(parents=True)
        (run / "repo.json").write_text(json.dumps({"full_name": "a/b"}))
        (run / "script.json").write_text(json.dumps({"hook": "h"}))
    assert results.run_dirs_by_repo(tmp_path)["a/b"].name == "a-b"


def test_a_repo_that_went_out_again_last_week_is_not_picked_on_its_old_post():
    """The run folder holds the new video, so the old post's numbers and hook
    would go out on a video they do not belong to."""
    rows = [post("o/a", days_ago=80, watch=99_000), post("o/a", days_ago=3)]

    assert trial.pick(rows, now=NOW, count=1) == []
