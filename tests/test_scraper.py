"""Candidate selection: relevance, README quality, scoring, cooldown."""

from __future__ import annotations

import json
from datetime import date, timedelta
from itertools import islice

import httpx
import pytest
from conftest import candidate

import sources.github
from config import Settings
from pipeline import scraper
from pipeline.scraper import (
    _DEFAULT_ENRICH_TOP,
    ThemeSaturation,
    UsedRepos,
    _cold_start_velocity,
    _is_relevant,
    _readme_quality,
    collect_candidates,
    find_trending_repos,
    score_candidates,
)
from sources.github import GitHubClient

TODAY = date(2026, 7, 30)


# --------------------------------------------------------------------------
# _is_relevant
# --------------------------------------------------------------------------


def item(**kwargs) -> dict:
    return {"name": "thing", "full_name": "owner/thing", "description": "", **kwargs}


def test_declared_topic_is_enough():
    assert _is_relevant(item(topics=["rust", "cli"]))


def test_blocklisted_topic_wins_over_a_relevant_one():
    assert not _is_relevant(item(topics=["ai", "awesome-list"]))


def test_blocklisted_name_is_rejected_even_with_good_topics():
    assert not _is_relevant(
        item(full_name="sindresorhus/awesome-llm", name="awesome-llm", topics=["llm"])
    )


def test_topicless_repos_fall_back_to_keywords():
    assert _is_relevant(item(description="A fast local inference server"))


def test_keywords_are_word_boundary_matched():
    # The reason this matters: substring matching makes "airflow" an AI repo,
    # and then half the feed is data pipelines.
    assert not _is_relevant(item(name="airflow", description="scheduler for batch jobs"))


def test_hyphenated_keywords_survive_tokenization():
    assert _is_relevant(item(description="A self-hosted dashboard"))


def test_an_unrelated_repo_is_rejected():
    assert not _is_relevant(item(name="recipes", description="My grandmother's cooking"))


# --------------------------------------------------------------------------
# _readme_quality
# --------------------------------------------------------------------------

PROSE = " ".join(["word"] * 200)


def test_missing_readme_scores_zero():
    assert _readme_quality("") == 0.0


def test_a_complete_readme_scores_full_marks():
    readme = (
        f"# Tool\n\n{PROSE}\n\n"
        "## Install\n\n```bash\npip install tool\n```\n\n"
        "```python\nimport tool\n```\n"
    )
    assert _readme_quality(readme) == 1.0


def test_one_code_block_scores_less_than_several():
    one = f"{PROSE}\n\n```bash\nx\n```\n"
    several = f"{PROSE}\n\n```bash\nx\n```\n\n```python\ny\n```\n"
    assert _readme_quality(one) < _readme_quality(several)


def test_badge_walls_do_not_count_as_prose():
    # Without badge stripping these 300 lines read as 300 words and earn the
    # length bonus, which is exactly backwards -- this README says nothing.
    badges = "\n".join(["[![Build](https://img.shields.io/b)](https://ci)"] * 300)
    assert _readme_quality(badges) == 0.0


def test_an_install_section_is_worth_something():
    plain = PROSE
    with_install = f"{PROSE}\n\n## Getting Started\n\nRun it.\n"
    assert _readme_quality(with_install) > _readme_quality(plain)


def test_quality_never_exceeds_one():
    readme = (
        f"# Tool\n\n## Install\n\n{PROSE}\n"
        + "\n".join(f"```bash\ncmd{i}\n```" for i in range(10))
    )
    assert _readme_quality(readme) == 1.0


# --------------------------------------------------------------------------
# _cold_start_velocity
# --------------------------------------------------------------------------


def test_young_repos_are_not_damped():
    assert _cold_start_velocity(stars=900, age_days=30) == 30.0


def test_old_repos_are_damped_below_a_real_breakout():
    # The failure this prevents: a 5-year-old 50k-star repo scoring ~27
    # stars/day and outranking a project that gained 800 stars yesterday.
    established = _cold_start_velocity(stars=50_000, age_days=1825)
    breakout = _cold_start_velocity(stars=2_000, age_days=60)
    assert established < breakout


# --------------------------------------------------------------------------
# score_candidates
# --------------------------------------------------------------------------


def used_repos(tmp_path, **marked) -> UsedRepos:
    store = UsedRepos(tmp_path / "used.json", cooldown_days=30)
    for full_name, on in marked.items():
        store.mark_used(full_name.replace("__", "/"), on)
    return store


def test_empty_pool_scores_nothing(tmp_path):
    assert score_candidates([], used_repos(tmp_path)) == []


def test_velocity_dominates_raw_star_count(tmp_path):
    fast = candidate("new/rocket", stars=1_000, velocity=800.0)
    big = candidate("old/giant", stars=200_000, velocity=40.0)

    ranked = score_candidates([big, fast], used_repos(tmp_path), TODAY)

    assert [c.full_name for c in ranked] == ["new/rocket", "old/giant"]


def test_cooldown_zeroes_a_candidate_however_good_it_is(tmp_path):
    fast = candidate("new/rocket", stars=1_000, velocity=800.0)
    other = candidate("old/giant", stars=200_000, velocity=40.0)
    store = used_repos(tmp_path, new__rocket=TODAY)

    ranked = score_candidates([fast, other], store, TODAY)

    assert ranked[0].full_name == "old/giant"
    assert ranked[-1].full_name == "new/rocket"
    assert ranked[-1].score == 0.0


def test_the_breakdown_explains_the_score(tmp_path):
    cand = candidate("a/b", stars=10_000, velocity=100.0, hn_points=600)

    [scored] = score_candidates([cand], used_repos(tmp_path), TODAY)

    multipliers = {"cooldown_multiplier", "theme_multiplier", "fame_multiplier"}
    parts = {"velocity", "own_machine", "hackernews", "readme"}
    assert set(scored.score_breakdown) == parts | multipliers
    components = {k: v for k, v in scored.score_breakdown.items() if k not in multipliers}
    assert scored.score == sum(components.values())
    # Hacker News saturates at 300 points; 600 must not count double.
    assert scored.score_breakdown["hackernews"] == 0.15


def test_a_repo_for_your_own_machine_beats_an_equal_one(tmp_path):
    agent = candidate("a/agent", velocity=100.0, description="Skills for coding agents")
    local = candidate("b/local", velocity=100.0, description="Run big models on your own GPU")

    ranked = score_candidates([agent, local], used_repos(tmp_path), TODAY)

    assert [c.full_name for c in ranked] == ["b/local", "a/agent"]


def test_a_famous_repo_needs_more_than_its_name(tmp_path):
    famous = candidate("old/giant", stars=120_000, velocity=100.0)
    small = candidate("new/small", stars=3_000, velocity=90.0)

    ranked = score_candidates([famous, small], used_repos(tmp_path), TODAY)

    assert [c.full_name for c in ranked] == ["new/small", "old/giant"]


def test_an_old_giant_gets_nothing_for_running_locally(tmp_path):
    giant = candidate("old/giant", stars=72_000, velocity=1.0, topics=["self-hosted"])
    fresh = candidate("new/thing", stars=10_000, velocity=120.0)
    outlier = candidate("a/viral", stars=3_000, velocity=3_300.0)

    ranked = score_candidates([giant, fresh, outlier], used_repos(tmp_path), TODAY)

    assert ranked[-1].full_name == "old/giant"


def test_one_readme_github_will_not_serve_does_not_end_the_batch():
    class Broken:
        def fetch_readme(self, name, budget):
            raise httpx.ConnectError("502")

    cand = candidate("a/b")
    scraper._enrich(Settings(github_token="x"), Broken(), _NoHackerNews(), cand)
    assert cand.readme == ""


@pytest.mark.parametrize("text", ["[]", "null", "not json", '{"a/b": [1]}'])
def test_a_damaged_id_cache_reads_as_empty(tmp_path, text):
    path = tmp_path / "repo_ids.json"
    path.write_text(text)
    assert scraper._known_ids(path) == {}


def test_unmark_can_find_a_renamed_repos_other_names(monkeypatch, tmp_path):
    monkeypatch.setattr(Settings, "data_dir", property(lambda self: tmp_path))
    (tmp_path / "repo_ids.json").write_text('{"a/x": 7, "b/x": 7, "c/y": 8}')
    cfg = Settings(github_token="x")
    assert scraper.other_names(cfg, "a/x") == ["b/x"]
    assert scraper.other_names(cfg, "never/seen") == []


def test_a_slow_repo_that_fits_still_gets_its_readme():
    fast = [candidate(f"f/{i}", velocity=100.0 - i) for i in range(4)]
    fits = candidate("b/local", velocity=1.0, topics=["self-hosted"])

    picked = scraper._shortlist([*fast, fits], 2)

    assert [c.full_name for c in picked] == ["f/0", "f/1", "b/local"]


def test_a_single_candidate_is_normalised_against_itself(tmp_path):
    [scored] = score_candidates([candidate("a/b", velocity=7.0)], used_repos(tmp_path), TODAY)
    assert scored.score_breakdown["velocity"] == 0.55


def test_a_pool_with_no_velocity_at_all_does_not_divide_by_zero(tmp_path):
    cands = [candidate("a/b", velocity=0.0), candidate("c/d", velocity=0.0)]
    ranked = score_candidates(cands, used_repos(tmp_path), TODAY)
    assert all(c.score_breakdown["velocity"] == 0.0 for c in ranked)


# --------------------------------------------------------------------------
# UsedRepos
# --------------------------------------------------------------------------


def test_an_unseen_repo_is_free_to_use(tmp_path):
    assert UsedRepos(tmp_path / "used.json").penalty("a/b", TODAY) == 1.0


def test_a_repo_used_today_is_blocked(tmp_path):
    store = UsedRepos(tmp_path / "used.json", cooldown_days=30)
    store.mark_used("a/b", TODAY)
    assert store.penalty("a/b", TODAY) == 0.0


def test_the_cooldown_expires_on_the_boundary_day(tmp_path):
    store = UsedRepos(tmp_path / "used.json", cooldown_days=30)
    store.mark_used("a/b", TODAY - timedelta(days=30))
    assert store.is_covered("a/b", TODAY) is False

    store.mark_used("c/d", TODAY - timedelta(days=29))
    assert store.is_covered("c/d", TODAY) is True


def test_marks_survive_a_reload(tmp_path):
    path = tmp_path / "used.json"
    UsedRepos(path, cooldown_days=30).mark_used("a/b", TODAY)
    assert UsedRepos(path, cooldown_days=30).penalty("a/b", TODAY) == 0.0


def test_clearing_a_mark_frees_the_repo(tmp_path):
    path = tmp_path / "used.json"
    store = UsedRepos(path, cooldown_days=30)
    store.mark_used("a/b", TODAY)

    assert store.clear("a/b") == TODAY.isoformat()
    assert store.penalty("a/b", TODAY) == 1.0
    assert UsedRepos(path).used_on("a/b") is None
    # Clearing something that was never marked is a no-op, not an error.
    assert store.clear("a/b") is None


def test_a_corrupt_store_degrades_instead_of_crashing(tmp_path):
    path = tmp_path / "used.json"
    path.write_text("{ this is not json")
    assert UsedRepos(path).penalty("a/b", TODAY) == 1.0


# --------------------------------------------------------------------------
# merge -- the gateway's copy folded back in
# --------------------------------------------------------------------------


def test_merge_recovers_a_repo_this_machine_never_knew(tmp_path):
    path = tmp_path / "used.json"
    store = UsedRepos(path, cooldown_days=30)

    assert store.merge({"a/b": TODAY.isoformat()}) == ["a/b"]
    assert store.penalty("a/b", TODAY) == 0.0
    # Written through, so the next run does not need the gateway to agree.
    assert UsedRepos(path).used_on("a/b") == TODAY.isoformat()


def test_merge_never_drops_a_local_only_repo(tmp_path):
    """`--posted` marks repos the gateway is never told about. A merge that
    replaced would hand them straight back to discovery."""
    store = UsedRepos(tmp_path / "used.json", cooldown_days=30)
    store.mark_used("hand/posted", TODAY)

    store.merge({"a/b": TODAY.isoformat()})
    assert store.used_on("hand/posted") == TODAY.isoformat()


def test_an_old_remote_date_does_not_undo_a_second_cooldown(tmp_path):
    """Covered in August and again today: the sync used to hand August back,
    so the repo was free again the same night."""
    store = UsedRepos(tmp_path / "used.json", cooldown_days=30)
    store.mark_used("a/b", TODAY)

    assert store.merge({"a/b": (TODAY - timedelta(days=100)).isoformat()}) == []
    assert store.is_covered("a/b", TODAY)


def test_a_newer_remote_date_restarts_the_cooldown(tmp_path):
    store = UsedRepos(tmp_path / "used.json", cooldown_days=30)
    store.mark_used("a/b", TODAY - timedelta(days=100))

    assert store.merge({"a/b": TODAY.isoformat()}) == ["a/b"]
    assert store.is_covered("a/b", TODAY)


def test_merging_nothing_does_not_rewrite_the_file(tmp_path):
    """A gateway that agrees is the normal case on the machine that enqueued."""
    path = tmp_path / "used.json"
    store = UsedRepos(path, cooldown_days=30)
    store.mark_used("a/b", TODAY)
    before = path.stat().st_mtime_ns

    assert store.merge({"a/b": TODAY.isoformat()}) == []
    assert path.stat().st_mtime_ns == before


def test_an_empty_remote_is_the_documented_failure(tmp_path):
    """fetch_covered returns {} for every failure, so this is the down path."""
    store = UsedRepos(tmp_path / "used.json", cooldown_days=30)
    store.mark_used("a/b", TODAY)

    assert store.merge({}) == []
    assert store.penalty("a/b", TODAY) == 0.0


# --------------------------------------------------------------------------
# is_covered -- the discovery-time filter, which is what stops the re-scrape
# --------------------------------------------------------------------------


def test_a_covered_repo_is_recognised_before_it_is_scored(tmp_path):
    store = UsedRepos(tmp_path / "used.json", cooldown_days=30)
    store.mark_used("a/b", TODAY)

    assert store.is_covered("a/b", TODAY) is True
    assert store.is_covered("c/d", TODAY) is False


def test_is_covered_and_the_penalty_agree_while_inside_the_window(tmp_path):
    """Both express the hard gate. Two answers to "may we use this at all" is a bug
    waiting, but once the gate lifts `penalty` is free to keep ramping (below)."""
    store = UsedRepos(tmp_path / "used.json", cooldown_days=30)
    store.mark_used("fresh/repo", TODAY)
    store.mark_used("inside/repo", TODAY - timedelta(days=29))

    for name in ("fresh/repo", "inside/repo", "never/seen"):
        blocked = store.is_covered(name, TODAY)
        assert blocked == (name != "never/seen")
        if blocked:
            assert store.penalty(name, TODAY) == 0.0


def test_penalty_ramps_back_up_after_the_gate_lifts(tmp_path):
    """A repeat has to earn its way back rather than snap straight to even
    footing with a repo that has never run, which is what let a repo
    trending again a month later outrank fresh content on velocity alone."""
    store = UsedRepos(tmp_path / "used.json", cooldown_days=30, recovery_days=30)
    store.mark_used("a/b", TODAY - timedelta(days=30))  # gate just lifted

    assert store.is_covered("a/b", TODAY) is False
    assert store.penalty("a/b", TODAY) == 0.0
    assert store.penalty("a/b", TODAY + timedelta(days=15)) == pytest.approx(0.5)
    assert store.penalty("a/b", TODAY + timedelta(days=29)) < 1.0
    assert store.penalty("a/b", TODAY + timedelta(days=30)) == 1.0


def test_a_zero_recovery_window_is_the_old_binary_behaviour(tmp_path):
    store = UsedRepos(tmp_path / "used.json", cooldown_days=30, recovery_days=0)
    store.mark_used("a/b", TODAY - timedelta(days=30))
    assert store.penalty("a/b", TODAY) == 1.0


def test_covered_lists_everything_ever_made_newest_first(tmp_path):
    """The record outlives the cooldown: "have we done this" is not "may we do it"."""
    store = UsedRepos(tmp_path / "used.json", cooldown_days=30)
    store.mark_used("old/one", TODAY - timedelta(days=200))
    store.mark_used("new/one", TODAY)

    assert [name for name, _ in store.covered()] == ["new/one", "old/one"]
    # The old one is off cooldown and still on the list.
    assert store.is_covered("old/one", TODAY) is False


def test_covered_now_drops_what_has_aged_out(tmp_path):
    """The filter a caller wants before refusing to re-ship a render.

    `covered()` keeps `old/one` forever; a caller asking "is this still
    spoken for" needs the ones still inside the window, not the full record.
    """
    store = UsedRepos(tmp_path / "used.json", cooldown_days=30)
    store.mark_used("old/one", TODAY - timedelta(days=200))
    store.mark_used("new/one", TODAY)

    assert [name for name, _ in store.covered_now(TODAY)] == ["new/one"]


# --------------------------------------------------------------------------
# find_trending_repos -- enrichment has to cover the whole batch
# --------------------------------------------------------------------------


def _spy_collect(monkeypatch, pool):
    """Capture the enrich_top find_trending_repos asks for."""
    seen = {}

    def fake(cfg, *, enrich_top=_DEFAULT_ENRICH_TOP, on=None):
        seen["enrich_top"] = enrich_top
        return pool

    monkeypatch.setattr(scraper, "collect_candidates", fake)
    return seen


def test_a_batch_larger_than_the_default_enriches_the_whole_batch(monkeypatch):
    """The README shortlist is picked by velocity and the winners by score, so
    an unenriched repo can place inside the top N and be scripted from its one
    line description. Certain at --batch 15 against a constant 12."""
    pool = [candidate(full_name=f"o/r{i}", score=1.0, readme="x") for i in range(20)]
    seen = _spy_collect(monkeypatch, pool)

    find_trending_repos(cfg=object(), count=15)
    assert seen["enrich_top"] == 15


def test_a_small_batch_does_not_lower_the_ceiling(monkeypatch):
    """Enrichment costs a request each, so one video still shortlists 12 and
    picks the best of them rather than enriching exactly one."""
    pool = [candidate(full_name=f"o/r{i}", score=1.0, readme="x") for i in range(20)]
    seen = _spy_collect(monkeypatch, pool)

    find_trending_repos(cfg=object(), count=1)
    assert seen["enrich_top"] == _DEFAULT_ENRICH_TOP


# --------------------------------------------------------------------------
# Theme spreading
# --------------------------------------------------------------------------


def test_a_batch_does_not_repeat_a_theme():
    """Three videos from one batch reach one audience inside one day, and the
    account's first 52 repos carried `ai-agents` eleven times."""
    ranked = [
        candidate("o/agent-a", score=0.9, topics=["ai-agents", "llm"]),
        candidate("o/agent-b", score=0.8, topics=["ai-agents", "claude-code"]),
        candidate("o/db", score=0.7, topics=["database", "sql"]),
    ]
    picked = scraper._spread_themes(ranked, 2)

    assert [c.full_name for c in picked] == ["o/agent-a", "o/db"]


def test_a_language_in_common_is_not_a_theme_in_common():
    """Two Rust CLIs are not the same video. Only what a repo is *about*
    collides, so build-and-packaging tags never block a pick."""
    ranked = [
        candidate("o/one", score=0.9, language="Rust", topics=["rust", "cli", "search"]),
        candidate("o/two", score=0.8, language="Rust", topics=["rust", "cli", "terminal"]),
    ]
    picked = scraper._spread_themes(ranked, 2)

    assert len(picked) == 2


def test_a_single_theme_pool_still_fills_the_batch():
    """A night where everything trending is agents is a real Tuesday. A batch
    of one is worse than a batch of three that overlap, so it backfills on
    score rather than returning short."""
    ranked = [
        candidate(f"o/agent-{i}", score=1.0 - i / 10, topics=["ai-agents"]) for i in range(4)
    ]
    picked = scraper._spread_themes(ranked, 3)

    assert [c.full_name for c in picked] == ["o/agent-0", "o/agent-1", "o/agent-2"]


def test_an_untagged_repo_never_blocks_another():
    """No topics means no theme to collide on, not a theme that matches
    everything."""
    ranked = [
        candidate("o/one", score=0.9, topics=[]),
        candidate("o/two", score=0.8, topics=[]),
    ]
    picked = scraper._spread_themes(ranked, 2)

    assert len(picked) == 2


# --------------------------------------------------------------------------
# Theme saturation across days
# --------------------------------------------------------------------------


def _built(tmp_path, day: str, name: str, topics: list[str]):
    run = tmp_path / day / name
    run.mkdir(parents=True)
    (run / "repo.json").write_text(
        json.dumps({"full_name": f"o/{name}", "name": name, "owner": "o",
                    "url": "u", "stars": 1, "topics": topics})
    )


def test_a_theme_the_last_few_days_were_all_about_is_penalised(tmp_path):
    """Three a day on a velocity ranking means the same subject every day, and
    within-batch spreading cannot see yesterday."""
    for i, day in enumerate(["2026-08-14", "2026-08-15", "2026-08-16"]):
        _built(tmp_path, day, f"agent{i}", ["ai-agents"])
    sat = ThemeSaturation.from_build_dir(tmp_path, date(2026, 8, 17))

    assert sat.penalty(candidate("o/new", topics=["ai-agents"])) == pytest.approx(0.3)
    assert sat.penalty(candidate("o/other", topics=["database"])) == 1.0


def test_saturation_only_looks_at_the_recent_window(tmp_path):
    """A theme covered a fortnight ago is not saturation, it is history. The
    30 day repo cooldown is what stops the repo itself repeating."""
    _built(tmp_path, "2026-07-20", "old", ["ai-agents"])
    sat = ThemeSaturation.from_build_dir(tmp_path, date(2026, 8, 17))

    assert sat.penalty(candidate("o/new", topics=["ai-agents"])) == 1.0


def test_a_partly_saturated_theme_is_only_partly_penalised(tmp_path):
    """It has to lose to a comparable candidate on a fresh theme, not to every
    candidate."""
    _built(tmp_path, "2026-08-16", "a", ["ai-agents"])
    _built(tmp_path, "2026-08-16", "b", ["database"])
    sat = ThemeSaturation.from_build_dir(tmp_path, date(2026, 8, 17))

    assert sat.penalty(candidate("o/new", topics=["ai-agents"])) == pytest.approx(0.65)


def test_an_unreadable_run_folder_does_not_fail_a_run(tmp_path):
    """A half written folder is a normal thing to find in build/."""
    (tmp_path / "2026-08-16" / "broken").mkdir(parents=True)
    (tmp_path / "2026-08-16" / "broken" / "repo.json").write_text("{not json")
    _built(tmp_path, "2026-08-16", "ok", ["ai-agents"])
    sat = ThemeSaturation.from_build_dir(tmp_path, date(2026, 8, 17))

    assert sat.penalty(candidate("o/new", topics=["ai-agents"])) == pytest.approx(0.3)


def test_an_empty_build_dir_scores_exactly_as_before(tmp_path):
    """A fresh checkout has no history to be saturated by."""
    sat = ThemeSaturation.from_build_dir(tmp_path, date(2026, 8, 17))
    assert sat.penalty(candidate("o/new", topics=["ai-agents"])) == 1.0


def test_saturation_is_optional_in_scoring(tmp_path):
    """Absent means no penalty, so a caller with no build directory to read
    scores exactly as it did before."""
    cands = [candidate("o/a", velocity=5.0, topics=["ai-agents"])]
    [scored] = score_candidates(cands, used_repos(tmp_path), TODAY)

    assert scored.score_breakdown["theme_multiplier"] == 1.0


def test_a_run_folder_from_an_older_version_has_no_theme(tmp_path):
    """`repo.json` is read back with `model_construct`, which skips validation.
    A folder written before topics were recorded must read as "no theme" rather
    than raising in the middle of discovery."""
    run = tmp_path / "2026-08-16" / "old"
    run.mkdir(parents=True)
    run.joinpath("repo.json").write_text(
        json.dumps({"full_name": "o/old", "name": "old", "owner": "o", "url": "u", "stars": 1})
    )
    sat = ThemeSaturation.from_build_dir(tmp_path, date(2026, 8, 17))

    assert sat.penalty(candidate("o/new", topics=["ai-agents"])) == 1.0


# --------------------------------------------------------------------------
# Discovery depth
# --------------------------------------------------------------------------


def _search_item(full_name: str, stars: int = 5_000) -> dict:
    owner, _, name = full_name.partition("/")
    return {
        "full_name": full_name,
        "name": name,
        "owner": {"login": owner},
        "html_url": f"https://github.com/{full_name}",
        "description": "An LLM agent framework",
        "stargazers_count": stars,
        "forks_count": 10,
        "language": "Python",
        "license": {"spdx_id": "MIT"},
        "topics": ["llm"],
        "created_at": "2026-07-01T00:00:00Z",
        "pushed_at": "2026-08-17T00:00:00Z",
    }


class _FakeGitHub:
    """A client whose supply is deep enough to page through."""

    def __init__(self, supply: list[dict]):
        self.supply = supply
        self.consumed = 0
        self.ids: dict[str, int] = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def iter_repositories(self, query, *, max_results):
        for item in self.supply[:max_results]:
            self.consumed += 1
            yield item

    def fetch_readme(self, full_name, budget):
        return "# readme"

    def repo_ids(self, names):
        return {n: self.ids[n] for n in names if n in self.ids}

    @property
    def rate_limit_remaining(self):
        return "29"


class _FrozenDate(date):
    @classmethod
    def today(cls):
        return TODAY


@pytest.fixture
def _discovery(monkeypatch, tmp_path):
    """Discovery with the network and the real data/ removed."""
    # Discovery runs on TODAY, but StarHistory.save() prunes against the
    # clock. Freeze it, or the snapshots expire once the real date passes
    # TODAY plus keep_days.
    monkeypatch.setattr(sources.github, "date", _FrozenDate)
    monkeypatch.setattr(Settings, "data_dir", property(lambda self: tmp_path))
    monkeypatch.setattr(scraper.gateway, "fetch_covered", lambda cfg: {})
    monkeypatch.setattr(scraper.gateway, "fetch_rendered", lambda cfg: set())
    monkeypatch.setattr(scraper, "HackerNewsClient", lambda: _NoHackerNews())


class _NoHackerNews:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def top_story_for_repo(self, full_name):
        return None


def _run_discovery(monkeypatch, gh: _FakeGitHub, **settings):
    monkeypatch.setattr(scraper, "GitHubClient", lambda token: gh)
    cfg = Settings(github_token="x", **settings)
    return collect_candidates(cfg, on=TODAY)


def test_discovery_pages_past_a_slice_that_is_entirely_covered(monkeypatch, tmp_path, _discovery):
    """The cooldown list eats a stars-sorted result set from the top, so the
    repos we featured last week sit in front of everything else every night.
    A fixed window of 50 results was a window of zero candidates on two
    consecutive nights; the depth has to follow the cooldown list."""
    covered = [f"o/old{i}" for i in range(60)]
    used = UsedRepos(tmp_path / "used_repos.json", cooldown_days=30)
    for name in covered:
        used.mark_used(name, TODAY)
    used.save()

    gh = _FakeGitHub([_search_item(n) for n in covered + [f"o/new{i}" for i in range(10)]])
    ranked = _run_discovery(monkeypatch, gh, candidate_target=5, candidate_search_cap=400)

    assert [c.full_name for c in ranked[:2]] == ["o/new0", "o/new1"]
    # Five per query, and the second query owes its own five, so the ten fresh
    # repos behind the covered slice are all reached.
    assert len(ranked) == 10


def test_a_renamed_repo_is_still_the_one_we_made(monkeypatch, tmp_path, _discovery):
    """`Lemxy/WinRust` came back as `The-Rustceeans/WinRust` and was made again."""
    used = UsedRepos(tmp_path / "used_repos.json", cooldown_days=30)
    used.mark_used("old/name", TODAY)
    used.save()
    gh = _FakeGitHub([
        {**_search_item("new/name"), "id": 7},
        {**_search_item("o/other"), "id": 8},
        {**_search_item("o/other-stale"), "id": 8},
    ])
    gh.ids = {"old/name": 7}

    ranked = _run_discovery(monkeypatch, gh)

    assert [c.full_name for c in ranked] == ["o/other"]
    assert json.loads((tmp_path / "repo_ids.json").read_text()) == {"old/name": 7}


def test_a_winner_outside_the_shortlist_still_gets_its_readme(monkeypatch, _discovery):
    bare = candidate("o/deep")
    bare.score = 0.1
    monkeypatch.setattr(scraper, "collect_candidates", lambda cfg, **kw: [bare])
    monkeypatch.setattr(scraper, "GitHubClient", lambda token: _FakeGitHub([]))

    [winner] = find_trending_repos(Settings(github_token="x"), count=1)

    assert winner.readme == "# readme"


def test_discovery_stops_at_the_target_rather_than_the_cap(monkeypatch, _discovery):
    """Paging deep is what a bad night costs, not what every night costs. A
    page nobody asks for is a search request never spent."""
    gh = _FakeGitHub([_search_item(f"o/r{i}") for i in range(400)])
    ranked = _run_discovery(monkeypatch, gh, candidate_target=3, candidate_search_cap=400)

    assert len(ranked) == 6
    # Three candidates for the first query, then the second query pages over
    # those same three before finding three of its own. Nine items read out of
    # a supply of four hundred, because nobody asked for the rest.
    assert gh.consumed == 9


def test_every_repo_paged_over_is_snapshotted_even_when_it_is_dropped(
    monkeypatch, tmp_path, _discovery
):
    """Velocity is 55% of the score and a missing day cannot be backfilled, so
    the repos we page past on the way to a candidate still have to be recorded.
    They are tomorrow's pool."""
    used = UsedRepos(tmp_path / "used_repos.json", cooldown_days=30)
    used.mark_used("o/old0", TODAY)
    used.save()

    gh = _FakeGitHub([_search_item("o/old0"), _search_item("o/new0")])
    _run_discovery(monkeypatch, gh, candidate_target=1, candidate_search_cap=400)

    history = json.loads((tmp_path / "star_history.json").read_text())
    assert "o/old0" in history


def test_the_client_never_fetches_a_page_the_caller_does_not_ask_for(monkeypatch):
    """`iter_repositories` is a generator for exactly this reason: the caller
    is the only one who knows when it has enough."""
    pages = []

    class _Resp:
        headers = {"x-ratelimit-remaining": "29"}

        def json(self):
            return {"items": [_search_item(f"o/r{i}") for i in range(100)]}

    def _get(path, **kw):
        pages.append(kw["params"]["page"])
        return _Resp()

    gh = GitHubClient()
    monkeypatch.setattr(gh, "_get", _get)

    first_ten = list(islice(gh.iter_repositories("q", max_results=400), 10))

    assert len(first_ten) == 10
    assert pages == [1]


def _item(spdx, description, *, stars=20_000, topics=()):
    return {
        "name": "thing", "full_name": "a/thing", "description": description,
        "stargazers_count": stars, "topics": list(topics), "license": {"spdx_id": spdx},
    }


@pytest.mark.parametrize(
    ("item", "passes"),
    [
        (_item("AGPL-3.0", "A fast file explorer for Windows"), True),
        (_item("GPL-3.0", "Run unmodified apps on Android"), True),
        # An app with no AI or developer word in it is still on topic.
        (_item("MIT", "Convert 300 formats offline by drag and drop"), True),
        # A library under copyleft, a famous app and no licence at all stay out.
        (_item("GPL-3.0", "An agent framework", topics=["ai"]), False),
        (_item("AGPL-3.0", "Remote desktop for Windows", stars=137_000), False),
        (_item(None, "A fast file explorer for Windows"), False),
        (_item("MIT", "A recipe collection"), False),
    ],
)
def test_copyleft_is_for_apps_a_viewer_runs(item, passes):
    assert scraper._passes_hard_filters(item) is passes


@pytest.mark.parametrize(
    ("description", "topics"),
    [
        ("Cross-platform adult content client for Windows", []),
        ("Offline gallery for Android", ["hentai"]),
        ("本地优先的 Windows 任务管理器 GPU", []),
        ("Aimbot for Windows games", []),
        ("Waifu generator for Windows. 18+.", []),
        ("Watch any film on Linux", ["piracy"]),
        ("Offline reader for Android", ["hentai2read"]),
        ("An infostealer for Windows", []),
        ("A Linux command and control tool", ["rootkit"]),
    ],
)
def test_some_apps_never_reach_an_account_nobody_reviews(description, topics):
    assert not scraper._passes_hard_filters(_item("MIT", description, topics=topics))


@pytest.mark.parametrize(
    "description", ["A widget kit for iOS 18+ and iPhone", "An antivirus dashboard for Windows"]
)
def test_the_block_does_not_take_ordinary_apps_with_it(description):
    assert scraper._passes_hard_filters(_item("MIT", description))


def test_an_english_description_with_a_translation_still_passes():
    text = "One radio, never offline. Native AirDrop on Windows over your Wi-Fi ｜ 一块网卡"
    assert scraper._passes_hard_filters(_item("MIT", text))
