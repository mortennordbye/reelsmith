"""Trial reposts: which past Reels to post again as Instagram Trial Reels.

A trial goes only to people who do not follow the account, and Instagram moves
it to the profile by itself if it performs. So the question here is narrow:
which finished videos have already shown they hold an audience, and have not
been tried this way yet. The posting goes through the gateway's queue
(`kind=trial` slots); see docs/gateway.md.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

# A Reel reaches about 99 percent of its final views by its third daily
# reading, the same threshold `--cohorts` holds unsettled posts back with.
SETTLED_AFTER = 3
# Its first run is over, and the 30 day cooldown has passed for its followers.
MIN_AGE_DAYS = 30
# A winner has reached people as well as held them. Below this, a handful of
# saves on a post that never took off makes a high ratio out of noise: the
# first dry run ranked a 172 view post second on 40 saves per 1k. 500 is the
# account's own breakout line, the "Over 500" column of `--cohorts`.
MIN_VIEWS = 500
# How many trials may wait in the queue at once. One slot a day drains them,
# so more than a few is a backlog that only ages.
MAX_WAITING = 3
# How many of the newest posts to read results for: all of them. The gateway's
# default is 100, which at three a day is barely past `MIN_AGE_DAYS`.
RESULTS_LIMIT = 10_000


def _published(row: dict) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(row.get("published_at") or ""))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def saves_per_1k(row: dict) -> float:
    views = int(row.get("views") or 0)
    saved = row.get("saved")
    return 0.0 if saved is None or views <= 0 else int(saved) / views * 1000


def pick(
    rows: Iterable[dict], *, now: datetime, exclude: Iterable[str] = (), count: int = 1
) -> list[dict]:
    """The best `count` posts to try again, best first.

    Only posts past the breakout line (`MIN_VIEWS`), then ranked on average
    watch time and saves per thousand views together, as the mean of the two
    ranks. Over 91 settled posts these two predict views best;
    skip rate is the weakest of the three (`pipeline/results.py`).
    """
    done = set(exclude)
    cutoff = now - timedelta(days=MIN_AGE_DAYS)
    # One per repo first, and the latest: it is the one the account stands behind
    # and the one the run folder holds. Filtering on age before this let an old
    # post through on its own when the same repo went out again last week.
    latest: dict[str, dict] = {}
    for row in rows:
        repo = str(row.get("repo_full_name") or "")
        when = _published(row)
        if not repo or row.get("trial") or when is None:
            continue
        if repo not in latest or (_published(latest[repo]) or when) < when:
            latest[repo] = row
    pool: dict[str, dict] = {}
    for repo, row in latest.items():
        when = _published(row)
        if (
            repo in done
            or when is None
            or when > cutoff
            or int(row.get("readings") or 0) < SETTLED_AFTER
            or int(row.get("views") or 0) < MIN_VIEWS
        ):
            continue
        pool[repo] = row
    posts = list(pool.values())
    by_watch = sorted(posts, key=lambda r: -float(r.get("avg_watch_ms") or 0))
    by_saves = sorted(posts, key=lambda r: -saves_per_1k(r))
    rank = {id(r): i for i, r in enumerate(by_watch)}
    for i, r in enumerate(by_saves):
        rank[id(r)] += i
    return sorted(posts, key=lambda r: rank[id(r)])[:count]


def tried(results: Iterable[dict], queue: Iterable[dict]) -> set[str]:
    """Repos already posted or waiting as a trial. Cancelled ones may go again."""
    done = {str(r.get("repo_full_name") or "") for r in results if r.get("trial")}
    done |= {
        str(r.get("repo_full_name") or "")
        for r in queue
        if r.get("trial") and r.get("state") != "cancelled"
    }
    return done - {""}


def waiting(queue: Iterable[dict]) -> int:
    """Trials in the line and not yet out."""
    return sum(
        1 for r in queue
        if r.get("trial") and r.get("state") in ("draft", "approved", "claimed", "failed")
    )
