"""reelsmith -- automated Instagram Reels for trending AI/dev tooling.

    python main.py                      full run
    python main.py --stop-after script  stop early to inspect an artifact
    python main.py --repo astral-sh/uv  skip discovery, use a specific repo
    python main.py --resume 2026-07-30/astral-sh-uv   re-render from artifacts

    python main.py --post               render, then publish it unattended
    python main.py --publish 2026-07-30/astral-sh-uv  publish a run you approved

    python main.py --batch 3            render the top 3 repos in one sitting
    python main.py --recover            finish and queue what a killed batch left behind

    python main.py --candidates         rank today's repos, generate nothing
    python main.py --covered            list every repo already made into a Reel
    python main.py --history            every repo we have touched, and when it went out
    python main.py --cohorts slot       compare the published Reels by slot, or by recipe
    python main.py --results            how the published Reels did, worst hook last
    python main.py --backfill           find Reels posted by hand; --yes measures them
    python main.py --snapshot           record star counts only (run daily)
    python main.py --refresh-token      renew the Instagram token by hand
                                        (--snapshot already does it when due)
    python main.py --posted astral-sh/uv    start the 30-day cooldown
    python main.py --unmark astral-sh/uv    undo that
    python main.py --cancel astral-sh/uv    take its waiting posts out of the line
    python main.py --cancel 1605,1606       the same for posts with no repo, by number

    python main.py --new-account <name>     make an empty accounts/<name>/ profile

Every run belongs to one account. Pass `--account <name>`, or set
REELSMITH_ACCOUNT in .env; there is no default, and a run without one fails at
startup naming the accounts it can see. An account is a directory under
accounts/<name>/ holding its own .env, data/ store and ref/ voice recording.

Every stage writes its output to build/<account>/<date>/<owner-repo>/ before the
next one starts, so a failure late in the pipeline never costs you the earlier
work. The <date>/<owner-repo> arguments to --resume, --publish and --enqueue are
resolved under the selected account, so they keep the shape they always had.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import shutil
import socket
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from statistics import median
from typing import Annotated

import typer
from rich.console import Console
from rich.logging import RichHandler

from config import (
    ROOT,
    ConfigError,
    Settings,
    available_accounts,
    get_settings,
    require_github_token,
    require_instagram,
    resolve_account,
    resolve_claude_cli,
    select_account,
)
from pipeline import backfill as backfill_mod
from pipeline import captions as captions_mod
from pipeline import claude as claude_cli
from pipeline import gateway, migrate, publisher, renderer, scraper, screenshot, tts
from pipeline import results as results_mod
from pipeline import spec as spec_mod
from pipeline import trial as trial_mod
from pipeline.models import (
    Caption,
    CueKind,
    DemoClip,
    EpisodeScript,
    Picture,
    ReadmeSection,
    RepoCandidate,
    StarPoint,
    SubjectCandidate,
    VideoScript,
    VideoSpec,
)
from pipeline.scriptwriter import write_script

app = typer.Typer(add_completion=False, help=__doc__)
console = Console()
log = logging.getLogger("reelsmith")


class Stage(StrEnum):
    SCRAPE = "scrape"
    SCRIPT = "script"
    AUDIO = "audio"
    CAPTIONS = "captions"
    RENDER = "render"


ORDER = [Stage.SCRAPE, Stage.SCRIPT, Stage.AUDIO, Stage.CAPTIONS, Stage.RENDER]


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(message)s",
        datefmt="[%X]",
        handlers=[RichHandler(console=console, rich_tracebacks=True, show_path=False)],
    )
    # These are chatty at INFO and drown out our own progress.
    for noisy in ("httpx", "httpcore", "faster_whisper", "huggingface_hub", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _preflight(*, need_github: bool, need_claude: bool, need_instagram: bool = False) -> None:
    """Fail on missing prerequisites before spending any time or tokens.

    Exits rather than raising: every caller wants the same readable message and
    a non-zero status, not a traceback.
    """
    cfg = get_settings()
    try:
        if need_github:
            require_github_token(cfg)
        if need_claude:
            resolve_claude_cli()
        if need_instagram:
            require_instagram(cfg)
    except ConfigError as exc:
        console.print(f"[bold red]Setup problem[/]\n{exc}")
        raise typer.Exit(1) from exc


@app.command()
def run(
    candidates: Annotated[
        bool,
        typer.Option("--candidates", help="Only rank today's repos; generate nothing"),
    ] = False,
    snapshot: Annotated[
        bool,
        typer.Option("--snapshot", help="Record star counts only; generate nothing"),
    ] = False,
    covered: Annotated[
        bool,
        typer.Option("--covered", help="List every repo already made into a Reel"),
    ] = False,
    show_subjects: Annotated[
        bool,
        typer.Option(
            "--subjects",
            help=(
                "Rank tonight's subjects for a niche that is not GitHub. "
                "--no-research skips the proposals."
            ),
        ),
    ] = False,
    history: Annotated[
        bool,
        typer.Option("--history", help="Every repo we have touched, and when it last went out"),
    ] = False,
    destinations: Annotated[
        bool,
        typer.Option(
            "--destinations",
            help="Which platforms this account is set up to publish to, here and on the gateway",
        ),
    ] = False,
    cohorts: Annotated[
        str | None,
        typer.Option(
            "--cohorts",
            help="Compare the published Reels by 'recipe' or 'slot', "
            "or 'trial' against each first post",
        ),
    ] = None,
    show_results: Annotated[
        bool,
        typer.Option("--results", help="How the published Reels did, worst hook last"),
    ] = False,
    backfill: Annotated[
        bool,
        typer.Option("--backfill", help="Find Reels posted by hand and measure them too"),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", help="With --backfill, register instead of only listing"),
    ] = False,
    batch: Annotated[
        int | None,
        typer.Option("--batch", help="Render this many distinct repos in one sitting"),
    ] = None,
    max_queue: Annotated[
        int | None,
        typer.Option("--max-queue", help="Skip the batch when this many posts are already waiting"),
    ] = None,
    recover: Annotated[
        bool,
        typer.Option("--recover", help="Finish and queue any run a killed batch left half-built"),
    ] = False,
    trial_repost: Annotated[
        int | None,
        typer.Option(
            "--trial-repost",
            help="Queue this many past winners again as Instagram Trial Reels",
        ),
    ] = None,
    dry_trial: Annotated[
        bool,
        typer.Option("--dry", help="With --trial-repost: show the picks, queue nothing"),
    ] = False,
    posted: Annotated[
        str | None,
        typer.Option("--posted", help="Mark a repo as posted, starting its cooldown"),
    ] = None,
    cancel: Annotated[
        str | None,
        typer.Option("--cancel", help="Take waiting posts out of the line, by repo or by number"),
    ] = None,
    send: Annotated[
        str | None,
        typer.Option("--send", help="Publish waiting posts now, by queue number: 1535,1536"),
    ] = None,
    unmark: Annotated[
        str | None,
        typer.Option("--unmark", help="Clear a repo's cooldown"),
    ] = None,
    brand_settings: Annotated[
        str | None,
        typer.Option(
            "--brand-settings",
            help="'show' what the gateway holds for BRAND, or 'push' this account's values to it",
        ),
    ] = None,
    covered_push: Annotated[
        bool,
        typer.Option(
            "--covered-push",
            help="Copy this account's used_repos.json onto the gateway's cooldown table",
        ),
    ] = False,
    pipeline_kind: Annotated[
        str | None,
        typer.Option(
            "--pipeline",
            help="With --brand-settings push, what a night renders: 'reel', 'episode' or 'manual'",
        ),
    ] = None,
    repo_full_name: Annotated[
        str | None,
        typer.Option("--repo", help="Skip discovery, e.g. 'astral-sh/uv'"),
    ] = None,
    stop_after: Annotated[
        Stage | None,
        typer.Option("--stop-after", help="Stop after this stage"),
    ] = None,
    resume: Annotated[
        str | None,
        typer.Option("--resume", help="Re-run from artifacts, e.g. '2026-07-30/astral-sh-uv'"),
    ] = None,
    post: Annotated[
        bool,
        typer.Option("--post", help="Publish to Instagram once the render finishes"),
    ] = False,
    publish: Annotated[
        str | None,
        typer.Option("--publish", help="Publish an existing run, e.g. '2026-07-30/astral-sh-uv'"),
    ] = None,
    enqueue: Annotated[
        str | None,
        typer.Option(
            "--enqueue", help="Send an existing run to the gateway's schedule"
        ),
    ] = None,
    approve: Annotated[
        bool,
        typer.Option("--approve", help="Arm the queued post, so a slot may publish it"),
    ] = False,
    adopt: Annotated[
        str | None,
        typer.Option("--adopt", help="Take a hand rendered .mp4 into a run folder"),
    ] = None,
    at: Annotated[
        str | None,
        typer.Option(
            "--at",
            help="With --enqueue, pin the post on every platform, e.g. 2026-12-13T07:30 (local)",
        ),
    ] = None,
    episode: Annotated[
        bool,
        typer.Option("--episode", help="Write tonight's episode for a niche that is not GitHub"),
    ] = False,
    subject: Annotated[
        str | None,
        typer.Option("--subject", help="With --episode, name the subject instead of ranking"),
    ] = None,
    render: Annotated[
        bool,
        typer.Option("--render", help="With --episode, speak it and cut it as well"),
    ] = False,
    hook: Annotated[
        str | None,
        typer.Option("--hook", help="With --adopt, the opening line skip rate scores"),
    ] = None,
    slug: Annotated[
        str | None,
        typer.Option("--slug", help="With --adopt, the run folder name"),
    ] = None,
    refresh_token: Annotated[
        bool,
        typer.Option("--refresh-token", help="Renew the Instagram token; run at least monthly"),
    ] = False,
    cover_url: Annotated[
        str | None,
        typer.Option("--cover-url", help="Public URL of the cover image; else a video frame"),
    ] = None,
    no_research: Annotated[
        bool, typer.Option("--no-research", help="Skip Claude's web search (faster, cheaper)")
    ] = False,
    preview_voice: Annotated[
        bool,
        typer.Option("--preview-voice", help="Synthesize one sample line and exit"),
    ] = False,
    account: Annotated[
        str | None,
        typer.Option("--account", help="Which account under accounts/ this run is for"),
    ] = None,
    new_account: Annotated[
        str | None,
        typer.Option("--new-account", help="Create an empty accounts/<name>/ profile"),
    ] = None,
    all_accounts: Annotated[
        bool,
        typer.Option(
            "--all-accounts",
            help="Tonight's work for every account, in turn, as each brand's settings say",
        ),
    ] = False,
    plan: Annotated[
        bool,
        typer.Option(
            "--plan", help="With --all-accounts, say what each would do and spend nothing"
        ),
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    _setup_logging(verbose)

    # Before anything reads a Settings, because `get_settings()` is cached and
    # every stage downstream reads whichever one it hands back. This is the
    # whole of `--account`: bind the process, and no stage signature changes.
    if new_account:
        return _new_account(new_account)
    # Binds each account itself, so it must never go through `resolve_account`:
    # a host whose `.env` still names one account would otherwise run that one.
    if all_accounts:
        return _all_accounts(plan=plan)
    try:
        cfg = select_account(resolve_account(account))
    except ConfigError as exc:
        console.print(f"[bold red]Setup problem[/]\n{exc}")
        raise typer.Exit(1) from exc
    log.debug("Account %s, build dir %s", cfg.account, cfg.build_dir)

    if no_research:
        cfg.claude_research = False

    # --- Bookkeeping commands: do one thing, then stop. --------------------
    if posted:
        scraper.mark_featured(cfg, posted)
        # The gateway's cooldown table as well as the local store. A repo posted
        # by hand was the one commitment the gateway never heard about, so the
        # only complete list lived in a JSON file on one machine's share.
        on_gateway = gateway.record_covered(cfg, f"repo:{posted}", source="posted")
        console.print(
            f"[bold green]Marked posted:[/] {posted} "
            f"[dim](on cooldown for {cfg.repo_cooldown_days} days"
            f"{'' if on_gateway else '; not recorded on the gateway'})[/]"
        )
        return

    if cancel:
        # A repo always has a slash, so anything without one is queue numbers.
        target: str | list[int] = cancel
        if "/" not in cancel:
            try:
                target = [int(part.strip().lstrip("#")) for part in cancel.split(",")]
            except ValueError:
                console.print("[bold red]--cancel takes owner/repo or queue numbers[/]")
                raise typer.Exit(1) from None
        gone = gateway.cancel_queued(cfg, target)
        if gone is None:
            console.print(f"[bold red]The gateway could not cancel {cancel}.[/]")
            raise typer.Exit(1)
        for row in gone["in_flight"]:
            console.print(f"[bold red]#{row['id']} is being published and was not stopped.[/]")
        if gone["cancelled"]:
            ids = ", ".join(f"#{row['id']}" for row in gone["cancelled"])
            console.print(
                f"[bold green]Cancelled[/] {cancel} "
                f"[dim]({ids}). Its cooldown stays; --unmark lifts it.[/]"
            )
        elif not gone["in_flight"]:
            console.print(f"[yellow]Nothing of {cancel} is waiting.[/]")
        return

    if send:
        try:
            wanted = [int(part.strip().lstrip("#")) for part in send.split(",")]
        except ValueError:
            console.print("[bold red]--send takes queue numbers, e.g. 1535,1536[/]")
            raise typer.Exit(1) from None
        sent = gateway.send_queued(cfg, wanted)
        if sent is None:
            console.print("[bold red]The gateway did not take it.[/]")
            raise typer.Exit(1)
        for row in sent["started"]:
            console.print(f"[bold green]Publishing[/] #{row['id']} on {row['platform']}")
        for row in sent["refused"]:
            console.print(f"[yellow]#{row['id']} was not sent:[/] {row['why']}")
        if sent["refused"]:
            raise typer.Exit(1)
        return

    if unmark:
        # A person is named by the key the enqueue printed, `person:Q5686`, and
        # lives on the gateway only.
        if unmark.startswith("person:"):
            cleared = gateway.forget_covered(cfg, unmark)
            console.print(
                f"[bold green]Cooldown cleared:[/] {unmark}" if cleared
                else f"[red]The gateway did not clear {unmark}.[/]"
            )
            return
        was = scraper.unmark_featured(cfg, unmark)
        # The gateway holds three separate reasons to skip a repo: a commitment
        # in its cooldown table, one derived from the queue, and a render. A
        # rejected video usually has more than one. Clearing some and leaving
        # the rest is how a repo stays invisible to discovery with nothing
        # local left to explain it. The queue half clears when the post is
        # cancelled, which is the rule it always had.
        gateway.forget_covered(cfg, f"repo:{unmark}")
        forgotten = gateway.forget_rendered(unmark, cfg)
        # A renamed repo is blocked by its id, so every name it had has to go.
        for name in scraper.other_names(cfg, unmark):
            scraper.unmark_featured(cfg, name)
            gateway.forget_covered(cfg, f"repo:{name}")
            gateway.forget_rendered(name, cfg)
            console.print(f"[dim]Also cleared its other name, {name}[/]")
        if was:
            console.print(f"[bold green]Cooldown cleared:[/] {unmark} [dim](was set {was})[/]")
        elif forgotten:
            console.print(f"[bold green]Render record cleared:[/] {unmark}")
        else:
            console.print(f"[yellow]{unmark} was not on cooldown.[/]")
        return

    if brand_settings:
        _brand_settings(
            cfg, brand_settings, batch=batch, max_queue=max_queue, pipeline=pipeline_kind
        )
        return

    if covered_push:
        _covered_push(cfg)
        return

    if candidates:
        _preflight(need_github=True, need_claude=False)
        scraper.inspect_candidates(cfg)
        return

    if show_subjects:
        from pipeline import subjects

        subjects.inspect(cfg, ai=cfg.claude_research)
        return

    if covered:
        _show_covered(cfg)
        return

    if history:
        _show_history(cfg)
        return

    if destinations:
        _show_destinations(cfg)
        return

    if cohorts == "trial":
        _show_trial_cohort(cfg)
        return

    if cohorts:
        _show_cohorts(cfg, cohorts)
        return

    if trial_repost is not None:
        _trial_repost(cfg, trial_repost, dry=dry_trial)
        return

    if show_results:
        _show_results(cfg)
        return

    if backfill:
        _preflight(need_github=False, need_claude=False, need_instagram=True)
        _backfill(cfg, apply=yes)
        return

    if snapshot:
        _preflight(need_github=True, need_claude=False)
        count = scraper.snapshot_stars(cfg)
        console.print(f"[bold green]Snapshotted[/] {count} repos")
        # Piggybacked on the daily job because the failure it prevents is a slow
        # one: a token nobody refreshed for 60 days is dead and needs a browser
        # to replace. A no-op on almost every run is the intended behaviour.
        try:
            if state := publisher.refresh_token_if_due(cfg):
                console.print(f"[dim]Instagram token renewed, {state.days_left:.0f} days left[/]")
        except publisher.PublishError as exc:
            console.print(f"[yellow]Instagram token not renewed:[/] {exc}")
        return

    if refresh_token:
        _preflight(need_github=False, need_claude=False, need_instagram=True)
        try:
            state = publisher.refresh_token(cfg)
        except publisher.PublishError as exc:
            console.print(f"[bold red]Could not refresh the token[/]\n{exc}")
            raise typer.Exit(1) from exc
        left = f"{state.days_left:.0f} days" if state.days_left is not None else "unknown"
        console.print(f"[bold green]Token renewed[/] [dim](valid for {left})[/]")
        console.print(f"[dim]Stored in {cfg.ig_token_path}[/]")
        return

    # --- Per brand work reads its brand's settings first. ------------------
    # Everything above is bookkeeping and inspection; everything below renders,
    # queues or publishes, so this is where an identity's settings have to be
    # in place. A read that fails refuses the run rather than rendering on
    # defaults. A host with no BRAND or no gateway skips this entirely.
    batch, max_queue = _apply_brand(cfg, batch=batch, max_queue=max_queue)

    if publish:
        _preflight(need_github=False, need_claude=False, need_instagram=True)
        _publish_run(cfg, cfg.build_dir / publish, cover_url=cover_url)
        return

    if episode:
        _preflight(need_github=False, need_claude=True)
        # Asked before the script is paid for. A named subject is a person
        # deciding, so only a ranked pick is held to the brand's ceiling.
        if not subject and max_queue is not None and _queue_room(cfg, max_queue) <= 0:
            return
        run_dir = _write_episode(cfg, subject, render=render)
        if render and approve:
            _enqueue_run(cfg, run_dir, approved=True)
        return

    if adopt:
        if not hook:
            console.print(
                "[bold red]--adopt needs --hook.[/] "
                "[dim]It is the opening line, and the feedback loop reads it back.[/]"
            )
            raise typer.Exit(1)
        _adopt_video(cfg, Path(adopt), hook=hook, slug=slug)
        return

    if enqueue:
        _enqueue_run(cfg, cfg.build_dir / enqueue, approved=approve, pin=_parse_pin(at))
        return
    if at:
        console.print("[bold red]--at only works with --enqueue.[/]")
        raise typer.Exit(1)

    if preview_voice:
        sample = (
            "Eden is a homelab run entirely from Git. Talos Linux on Proxmox, "
            "ArgoCD on top. The useful part is the deploy pattern."
        )
        out = cfg.build_dir / f"voice-preview-{tts.voice_name(cfg)}{tts.audio_suffix(cfg)}"
        tts.synthesize(sample, out, cfg)
        console.print(f"[bold green]Preview:[/] {out}")
        return

    if recover:
        # No GitHub and no Claude: recovery re-runs stages, it never decides to
        # spend. A run with no script is reported and left for discovery.
        _preflight(need_github=False, need_claude=False, need_instagram=post)
        _recover(cfg, approve=approve, max_queue=max_queue)
        return

    if batch is not None:
        if batch < 1:
            console.print("[bold red]--batch needs a positive number.[/]")
            raise typer.Exit(1)
        _preflight(need_github=True, need_claude=True, need_instagram=post)
        _run_batch(
            cfg, batch, stop_after=stop_after, post=post, cover_url=cover_url,
            max_queue=max_queue,
        )
        return

    _preflight(
        need_github=resume is None and repo_full_name is None,
        need_claude=stop_after != Stage.SCRAPE,
        # Checked now rather than after the render, so a missing token costs a
        # config error instead of ten minutes of Remotion.
        need_instagram=post,
    )

    run_dir = cfg.build_dir / resume if resume else None
    if resume and not (run_dir and run_dir.exists()):
        console.print(f"[bold red]No such build dir:[/] {run_dir}")
        raise typer.Exit(1)

    def done(stage: Stage) -> bool:
        return stop_after is not None and ORDER.index(stage) >= ORDER.index(stop_after)

    # ---- 1. Scrape ------------------------------------------------------
    if run_dir and (run_dir / "repo.json").exists():
        repo = RepoCandidate.model_validate_json((run_dir / "repo.json").read_text())
        console.rule(f"[dim]resuming {repo.full_name}")
    else:
        console.rule("[bold]1/5  Finding today's repository")
        if repo_full_name:
            import httpx

            from sources.github import GitHubClient

            # No token required here: one named repo costs a single core
            # request, which fits inside the anonymous budget.
            with GitHubClient(cfg.github_token) as gh:
                try:
                    item = gh.fetch_repo(repo_full_name)
                except httpx.HTTPStatusError as exc:
                    console.print(
                        f"[bold red]Could not fetch {repo_full_name}[/] "
                        f"(HTTP {exc.response.status_code}). "
                        f"Check the name, and that the repo is public."
                    )
                    raise typer.Exit(1) from exc
                repo = scraper._to_candidate(item)
                repo.readme = gh.fetch_readme(repo.full_name, cfg.readme_char_budget)
            # Discovery snapshots every repo it sees; this path skips discovery,
            # so record it by hand or a later run has no history for this repo.
            scraper.record_snapshot(cfg, repo)
        else:
            repo = scraper.find_trending_repo(cfg)

        run_dir = cfg.run_dir(repo.slug)
        (run_dir / "repo.json").write_text(repo.model_dump_json(indent=2))

    console.print(
        f"  [cyan]{repo.full_name}[/]  {repo.stars:,}★  "
        f"{repo.language or '?'}  {repo.license_spdx or '?'}"
    )
    console.print(f"  [dim]{repo.description[:110]}[/]")
    if done(Stage.SCRAPE):
        return _finish(run_dir)

    script = _render_one(cfg, repo, run_dir, stop_after=stop_after)
    if script is None:
        return _finish(run_dir)

    if post:
        console.rule("[bold]Publishing to Instagram")
        _publish_run(cfg, run_dir, cover_url=cover_url)
        console.print(
            f"[dim]Iterate on the look:  cd video && npm run studio  "
            f"(then load {run_dir / 'video.json'})[/]"
        )
        return

    # Otherwise, make the one remaining manual step -- dropping the file into
    # Instagram -- as short as possible.
    if script.caption_text:
        console.print(f"\n[bold]Instagram caption[/]\n{script.caption_text}")
        if publisher.copy_to_clipboard(script.caption_text):
            console.print("[dim]  (copied to the clipboard)[/]")
        console.print("[dim]  (also written to caption.txt)[/]")
    publisher.reveal(run_dir / "out.mp4")

    console.print(
        f"\n[bold]Post it from here:[/]  "
        f"python main.py --publish {run_dir.parent.name}/{run_dir.name}"
    )
    console.print(
        f"[dim]That uploads it and starts the {cfg.repo_cooldown_days}-day cooldown in one "
        f"step. If you posted it by hand instead: python main.py --posted {repo.full_name}[/]"
    )
    console.print(
        "[dim]Rendering alone starts no cooldown, so a video you reject costs you nothing.[/]"
    )
    console.print(
        f"[dim]Iterate on the look:  cd video && npm run studio  "
        f"(then load {run_dir / 'video.json'})[/]"
    )


def _render_one(
    cfg: Settings, repo: RepoCandidate, run_dir: Path, *, stop_after: Stage | None = None
) -> VideoScript | None:
    """Stages 2 to 5 for one repo, from an existing run dir holding repo.json.

    Shared by the single run and by `--batch`, so a batch cannot drift from
    what a hand-driven run produces. Returns the script once the video and its
    covers exist, or None if `--stop-after` ended it early.
    """

    def done(stage: Stage) -> bool:
        return stop_after is not None and ORDER.index(stage) >= ORDER.index(stop_after)

    # ---- 2. Script ------------------------------------------------------
    script_path = run_dir / "script.json"
    # Fetched before the script, which is written around whether there is a
    # clip to open on. Cached, so a resume does not fetch it again.
    clip, pictures = _product_media(cfg, repo, run_dir)
    if script_path.exists():
        script = VideoScript.model_validate_json(script_path.read_text())
        console.rule("[bold]2/5  Script [dim](cached)")
    else:
        console.rule("[bold]2/5  Writing the script with Claude Code")
        with console.status("Claude is researching and writing..."):
            script, envelope = write_script(
                repo,
                cfg,
                clip=_clip_use(clip),
                pictures=pictures,
                clip_words=_clip_words(repo, clip),
            )
        script_path.write_text(script.model_dump_json(indent=2))
        # Keep the envelope: it carries the web-search count and cost, which is
        # how you audit whether research actually happened.
        (run_dir / "claude_envelope.json").write_text(json.dumps(envelope, indent=2))
        # And what wrote it. Three posts a day go out while the prompt is being
        # edited, so without this "did the hook change work" cannot be answered
        # afterwards: the numbers attach to a video and nothing says which
        # version of the rules produced it.
        results_mod.write_recipe(run_dir, cfg)

    console.print(f'  [bold]"{script.hook}"[/]')
    console.print(f"  [dim]{script.word_count} words · {len(script.visual_cues)} cues[/]")
    if done(Stage.SCRIPT):
        return _finish(run_dir)

    # ---- 3. Audio -------------------------------------------------------
    audio_path = run_dir / f"voice{tts.audio_suffix(cfg)}"
    # A previous run may have used the other backend; reuse whatever is there.
    existing = next(
        (p for p in (audio_path, run_dir / "voice.mp3", run_dir / "voice.wav") if p.exists()),
        None,
    )
    # The voice reads the ask too. The caption carries it and so does the end
    # card, but the caption is behind a "more" tap and the card can be scrolled
    # past, so the one channel that reaches everyone who watches is the audio.
    # Strip any ask the model wrote itself before appending ours, or the voice
    # reads two of them back to back.
    spoken = gateway.strip_written_cta(script.spoken_script)
    # The cues quote that same ask, and an excerpt describing speech we just
    # stripped can never be found in the transcript, which costs the whole
    # video its word level scene timing rather than just that one cue.
    script = script.model_copy(
        update={"visual_cues": gateway.strip_cta_cues(script.visual_cues)}
    )
    cta_line = gateway.spoken_cta(cfg)
    if cta_line:
        spoken = f"{spoken.rstrip()} {cta_line}"

    if existing is None:
        console.rule("[bold]3/5  Synthesizing the voiceover")
        tts.synthesize(spoken, audio_path, cfg)
    else:
        audio_path = existing
        console.rule("[bold]3/5  Voiceover [dim](cached)")
    console.print(f"  [dim]{cfg.tts_backend} · {tts.voice_name(cfg)}[/]")

    duration = tts.audio_duration_seconds(audio_path)
    flag = "[green]" if 25 <= duration <= 50 else "[yellow]"
    console.print(f"  {flag}{duration:.1f}s[/]  (target 30-45s)")
    if done(Stage.AUDIO):
        return _finish(run_dir)

    # ---- 4. Captions ----------------------------------------------------
    captions_path = run_dir / "captions.json"
    if captions_path.exists():
        caps = [Caption.model_validate(c) for c in json.loads(captions_path.read_text())]
        console.rule("[bold]4/5  Captions [dim](cached)")
    else:
        console.rule("[bold]4/5  Aligning captions with Whisper")
        with console.status(f"Transcribing with {cfg.whisper_model}..."):
            caps = captions_mod.transcribe(audio_path, cfg, spoken)
        captions_path.write_text(
            json.dumps([json.loads(c.model_dump_json()) for c in caps], indent=2)
        )
    console.print(f"  [dim]{len(caps)} words aligned[/]")
    if done(Stage.CAPTIONS):
        return _finish(run_dir)

    # ---- 5. Render ------------------------------------------------------
    console.rule("[bold]5/5  Rendering")

    # public/ is a staging area, not a store. Each run stages into a directory
    # of its own and deletes it once its covers exist; the prune only clears
    # what a run that died left behind, and only once it is a day old, because
    # another process may be rendering from its files right now.
    run_key = renderer.staging_key(cfg.account, repo.slug)
    renderer.prune_staged_assets(cfg.video_dir, run_key)

    # Opening shot: the real GitHub page. Cached across re-runs, and entirely
    # optional -- a capture failure just means the video opens on a card.
    shot_path = run_dir / "repo.png"
    page_path = run_dir / "repo-page.png"
    # The aspect of the tall capture is the one thing that cannot be recovered
    # from the file by anything downstream without decoding it, so it is
    # written beside the image and cached with it.
    aspect_path = run_dir / "repo-page.json"
    if not shot_path.exists():
        with console.status("Capturing the GitHub page..."):
            capture = screenshot.capture_repo(repo.url, shot_path, page_path=page_path)
        if capture and capture.page_aspect:
            aspect_path.write_text(json.dumps({"aspect": capture.page_aspect}))
    screenshot_src = (
        renderer.stage_asset(shot_path, cfg.video_dir, run_key)
        if shot_path.exists()
        else None
    )
    page_aspect = None
    if aspect_path.exists():
        try:
            page_aspect = float(json.loads(aspect_path.read_text())["aspect"])
        except Exception:  # noqa: BLE001 - a bad cache is not a reason to fail a render
            page_aspect = None
    page_src = (
        renderer.stage_asset(page_path, cfg.video_dir, run_key)
        if page_path.exists() and page_aspect
        else None
    )
    console.print(
        f"  [dim]screenshot: {'captured' if screenshot_src else 'unavailable, opening on card'}"
        f"{', page scrolls' if page_src else ''}[/]"
    )

    sections = _readme_sections(cfg, repo, script, run_dir, run_key)
    star_series, demo, picture = _device_data(cfg, repo, script, run_dir, run_key, clip)

    audio_src = renderer.stage_asset(audio_path, cfg.video_dir, run_key)
    video_spec: VideoSpec = spec_mod.build_spec(
        repo, script, caps, duration, audio_src, cfg,
        screenshot_src=screenshot_src,
        page_src=page_src,
        page_aspect=page_aspect,
        sections=sections,
        star_series=star_series,
        demo=demo,
        picture=picture,
        open_on_clip=_clip_use(clip) == "opens",
        # The ask is audio no visual cue was written for, so the spec needs to
        # know its words to give it a scene of its own.
        spoken_cta=cta_line,
    )
    # The end card. Shown only when the voice actually read the ask, so the two
    # cannot disagree about whether there is one.
    video_spec = video_spec.model_copy(update={"showFollowCta": bool(cta_line)})
    renderer.write_spec(video_spec, run_dir / "video.json")

    out_path = run_dir / "out.mp4"
    with console.status("Remotion is rendering..."):
        try:
            renderer.render(video_spec, out_path, cfg)
        except renderer.RenderError as exc:
            if video_spec.format == "classic":
                raise
            # The ad format is new and runs armed, so a composition that falls
            # over on some script nobody foresaw costs that video its look,
            # never the night. The classic reel renders from the same audio,
            # captions and timings.
            log.warning("Ad render failed, rendering the classic reel instead: %s", exc)
            console.print("  [yellow]ad render failed; falling back to the classic reel[/]")
            video_spec = spec_mod.to_classic(video_spec)
            renderer.write_spec(video_spec, run_dir / "video.json")
            renderer.render(video_spec, out_path, cfg)

    # An MP4 now exists, which is the fact worth recording. Rendering still
    # starts no cooldown; this only stops tomorrow's discovery spending a
    # script, a voiceover and a render rebuilding it. `--unmark` takes it back.
    gateway.register_rendered(
        repo.full_name,
        cfg,
        run_folder=f"{run_dir.parent.name}/{run_dir.name}",
        # From the candidate that was ranked, so the panel can say why this repo
        # won rather than only that it did. Empty on a run started from a
        # `repo.json` written before the scorer recorded a breakdown.
        score=repo.score,
        score_breakdown=repo.score_breakdown,
    )

    with console.status("Rendering cover stills..."):
        covers = renderer.render_covers(video_spec, run_dir, cfg)
    # The video and both stills exist, so nothing reads this run's staging
    # again. A re-render stages afresh from the run folder.
    renderer.release_staged(cfg.video_dir, run_key)

    console.rule("[bold green]Done")
    console.print(f"  [bold]{out_path}[/]")
    console.print(f"  [dim]{video_spec.durationInFrames / video_spec.fps:.1f}s · "
                  f"{video_spec.width}x{video_spec.height}[/]")
    if covers:
        console.print(f"  [dim]covers: {', '.join(p.name for p in covers)}[/]")

    # The caption is written either way: --post needs it to send, and a run you
    # come back to tomorrow needs it because the clipboard is long gone.
    if script.caption_text:
        caption_out = gateway.add_caption_cta(script.caption_text.strip(), cfg)
        (run_dir / "caption.txt").write_text(caption_out.rstrip() + "\n")

    return script


def _readme_sections(
    cfg: Settings, repo: RepoCandidate, script: VideoScript, run_dir: Path, run_key: str
) -> dict[str, ReadmeSection]:
    """The README blocks the script's readme cues quote, captured and staged.

    Cached in the run folder like the hero, as `readme-sections.json` beside the
    images, so a resumed run does not visit GitHub again. Best effort: a quote
    the page does not hold is absent, and its cue shows the hero instead.
    """
    needles = [
        c.readme_text for c in script.visual_cues if c.kind == CueKind.README and c.readme_text
    ]
    if cfg.reel_format != "ad" or not needles:
        return {}
    index_path = run_dir / "readme-sections.json"
    try:
        index = json.loads(index_path.read_text()) if index_path.exists() else {}
    except ValueError:
        index = {}
    missing = [n for n in needles if n not in index]
    if missing:
        with console.status("Capturing README sections..."):
            found = screenshot.capture_sections(repo.url, missing, run_dir)
        for needle, sec in found.items():
            index[needle] = {"file": sec.path.name, "w": sec.w, "h": sec.h, "lines": sec.lines}
        # A needle that was looked for and not found is recorded too, so a
        # resume does not keep asking the page for text it does not hold.
        for needle in missing:
            index.setdefault(needle, None)
        index_path.write_text(json.dumps(index, indent=2))
    out: dict[str, ReadmeSection] = {}
    for needle in needles:
        entry = index.get(needle)
        if not entry or not (run_dir / entry["file"]).exists():
            continue
        src = renderer.stage_asset(run_dir / entry["file"], cfg.video_dir, run_key)
        out[needle] = ReadmeSection(src=src, w=entry["w"], h=entry["h"], lines=entry["lines"])
    console.print(f"  [dim]README sections: {len(out)} of {len(needles)}[/]")
    return out


def _clip_use(clip: dict | None) -> str:
    """How the video uses the clip: it "opens" it, comes "later", or "" for none.

    A `demo.json` from before openings were measured has no start, so an old
    run resumes the way it was written.
    """
    if not clip:
        return ""
    return "opens" if clip.get("start") is not None else "later"


def _clip_words(repo: RepoCandidate, clip: dict | None) -> str:
    """The README's own description of the clip, for a writer who cannot see it."""
    from pipeline import extras

    return extras.clip_words(repo.readme, (clip or {}).get("name", ""))


def _product_media(
    cfg: Settings, repo: RepoCandidate, run_dir: Path
) -> tuple[dict | None, list[dict[str, str]]]:
    """The README's clip, downloaded, and the names of its still pictures."""
    if cfg.reel_format != "ad":
        return None, []
    from pipeline import extras

    with console.status("Looking for the project's own clip..."):
        clip = extras.fetch_demo(
            repo.readme, repo.full_name, run_dir, cfg.video_dir, cfg.github_token
        )
    # The clip itself is not also a still picture of the product.
    source = (clip or {}).get("name")
    found = [p for p in extras.pictures(repo.readme, repo.full_name) if p["name"] != source]
    console.print(f"  [dim]clip: {_clip_use(clip) or 'none'}; pictures: {len(found)}[/]")
    return clip, found


def _device_data(
    cfg: Settings,
    repo: RepoCandidate,
    script: VideoScript,
    run_dir: Path,
    run_key: str,
    clip: dict | None,
) -> tuple[list[StarPoint], DemoClip | None, Picture | None]:
    """The real data behind the opening clip and the stars, demo and screen cues.

    Cached in the run folder like the README blocks. Any of them may come back
    empty, and `build_spec` then draws today's star count or the README hero.
    """
    if cfg.reel_format != "ad":
        return [], None, None
    from pipeline import extras

    series: list[StarPoint] = []
    if any(c.kind == CueKind.STARS for c in script.visual_cues):
        raw = extras.star_series(cfg.star_history_path, repo.full_name, repo.stars, run_dir)
        series = [StarPoint(**p) for p in raw]
    demo = None
    if clip:
        demo = DemoClip(
            src=renderer.stage_asset(run_dir / clip["file"], cfg.video_dir, run_key),
            w=clip["w"], h=clip["h"], seconds=clip["seconds"], start=clip.get("start") or 0.0,
        )
    picture = None
    wanted = next((c.picture for c in script.visual_cues if c.kind == CueKind.SCREEN), None)
    if wanted:
        meta = extras.fetch_picture(
            repo.readme, repo.full_name, wanted, run_dir, cfg.github_token
        )
        if meta:
            src = renderer.stage_asset(run_dir / meta["file"], cfg.video_dir, run_key)
            picture = Picture(src=src, w=meta["w"], h=meta["h"])
    console.print(
        f"  [dim]star curve: {len(series)} points; picture: {'found' if picture else 'none'}[/]"
    )
    return series, demo, picture


def _run_batch(
    cfg: Settings,
    count: int,
    *,
    stop_after: Stage | None,
    post: bool,
    cover_url: str | None,
    max_queue: int | None = None,
) -> list[Path]:
    """Render `count` distinct repos back to back. Returns the finished run folders.

    The queue is meant to sit about three days deep, so a night that produces
    nothing is absorbed rather than showing up as a gap on the feed. Rendering
    one a night against one slot a day leaves no such buffer, which is what a
    batch is for. Discovery runs once for the whole batch: nothing marks a repo
    as taken until it is published or queued, so ranking per video would pick
    the same winner every time.

    One repo failing does not stop the others. A batch is several days of
    posting, and losing all of it because the third script tripped the dash
    validator is worse than losing one.
    """
    # Asked before discovery, because the cheapest batch is the one that never
    # starts. A scheduled render with no ceiling fills the queue faster than
    # one slot a day drains it, and the back of a long line goes out stale.
    if max_queue is not None:
        pending = gateway.fetch_pending_count(cfg)
        if pending is None:
            console.print(
                "[yellow]Cannot read the gateway queue, so --max-queue cannot be honoured.[/] "
                "[dim]Refusing rather than guessing; a batch is expensive to undo.[/]"
            )
            return []
        if pending >= max_queue:
            console.print(
                f"[bold]Nothing to do.[/] {pending} posts already waiting "
                f"[dim](--max-queue {max_queue}). Approve or cancel some first.[/]"
            )
            return []
        # Never queue past the ceiling, however big a batch was asked for.
        count = min(count, max_queue - pending)
        console.print(f"[dim]{pending} waiting, room for {count}.[/]")

    console.rule(f"[bold]Finding the top {count} repositories")
    repos = scraper.find_trending_repos(cfg, count=count)
    if len(repos) < count:
        console.print(
            f"[yellow]Only {len(repos)} of {count} repos are available[/] "
            f"[dim](the rest are already covered; see --covered).[/]"
        )
    for i, repo in enumerate(repos, 1):
        console.print(f"  [dim]{i}.[/] [cyan]{repo.full_name}[/]  {repo.stars:,}★  "
                      f"[dim]{repo.description[:80]}[/]")

    done: list[tuple[RepoCandidate, Path]] = []
    failed: list[tuple[RepoCandidate, str]] = []

    for i, repo in enumerate(repos, 1):
        console.rule(f"[bold]Video {i}/{len(repos)}  {repo.full_name}")
        run_dir = cfg.run_dir(repo.slug)
        (run_dir / "repo.json").write_text(repo.model_dump_json(indent=2))
        try:
            script = _render_one(cfg, repo, run_dir, stop_after=stop_after)
        except claude_cli.ClaudeAuthError:
            # Every repo after this one would fail the same way, and a batch
            # that skips them all ends "ok, 0 rendered", which is how a lapsed
            # sign in went five nights without anyone being told.
            raise
        except Exception as exc:  # noqa: BLE001 -- one bad repo must not end the batch
            log.exception("Video %d failed", i)
            failed.append((repo, f"{type(exc).__name__}: {exc}"))
            continue
        if script is None:
            console.print(f"[dim]Stopped after {stop_after}; artifacts in {run_dir}[/]")
            continue
        done.append((repo, run_dir))
        if post:
            console.rule(f"[bold]Publishing {repo.full_name}")
            _publish_run(cfg, run_dir, cover_url=cover_url)

    console.rule("[bold green]Batch done" if not failed else "[bold yellow]Batch done")
    for repo, run_dir in done:
        console.print(f"  [green]✓[/] {repo.full_name}  [dim]{run_dir / 'out.mp4'}[/]")
    for repo, why in failed:
        console.print(f"  [red]✗[/] {repo.full_name}  [dim]{why}[/]")

    if done and not post:
        console.print("\n[bold]Queue them for the gateway's slots:[/]")
        for _, run_dir in done:
            console.print(
                f"  python main.py --enqueue {run_dir.parent.name}/{run_dir.name} --approve"
            )
        console.print(
            "[dim]Watch each one first. --enqueue starts the cooldown, because a queued "
            "post goes out days later with nobody here to catch it.[/]"
        )
    return [run_dir for _, run_dir in done]


# Today and yesterday. An unfinished render older than that is stale news, and
# posting a two week old "trending" repo is worse than dropping it.
_RECOVER_DAYS = 2


def _recover(cfg: Settings, *, approve: bool, max_queue: int | None) -> list[Path]:
    """Finish what a killed run left behind.

    The nightly renders inside a container that can go away mid-batch. On
    2026-08-14 the voice model took it past its 8 GiB limit and the OOM killer
    took the session with it, three stages into the third video; the script was
    on disk and paid for, the batch process was not. Nothing picks that up,
    because the thing that would have is what died.

    So this is a separate pass over what is already on disk. No discovery, no
    ranking, no Claude: it only runs the stages a half-finished folder still
    owes, and hands the result to the gateway. Run it after the batch, and
    again from somewhere that was not inside the batch.

    Narrow on purpose, because the build tree is full of videos that were never
    meant to ship:

    - `queued.json` or `published.json` means the run is committed already, and
      those are the same two guards `--enqueue` and `--publish` read.
    - A dot in the folder name (`.prev`, `.v2`) means a person moved it aside,
      which is the documented way to reject a render. `RepoCandidate.slug`
      turns every dot into a hyphen, so a dot can only have come from a human.
    - A repo already on the cooldown list shipped from some other folder. The
      receipt is per folder and cannot see a sibling, and the cooldown can.
    - No `script.json` means the run died before Claude answered. Writing one
      now is discovery's decision to spend, not recovery's, so it is reported
      and left.
    - **An episode folder is a run too**: `subject.json` and `episode.json`
      stand in for `repo.json` and the script, and a subject on the brand's
      cooldown is skipped as a covered repo is. Before this the sweep read only
      `repo.json`, so an episode whose enqueue failed stayed on disk for good.

    Returns the folders it queued.
    """
    if not cfg.build_dir.is_dir():
        console.print("[dim]Nothing built yet.[/]")
        return []

    # The ceiling matters more here than in a batch: recovery is the path that
    # runs when something already went wrong, and a pass that queues four days
    # of salvage into one slot a day is its own outage.
    room: int | None = None
    if max_queue is not None:
        pending = gateway.fetch_pending_count(cfg)
        if pending is None:
            console.print(
                "[yellow]Cannot read the gateway queue, so --max-queue cannot be honoured.[/] "
                "[dim]Refusing rather than guessing.[/]"
            )
            return []
        room = max_queue - pending
        if room <= 0:
            console.print(
                f"[bold]Nothing to do.[/] {pending} posts already waiting "
                f"[dim](--max-queue {max_queue}).[/]"
            )
            return []

    stamps = {
        (date.today() - timedelta(days=n)).isoformat() for n in range(_RECOVER_DAYS)
    }
    covered = {name for name, _ in scraper.covered_now(cfg)}
    # Read only once an episode folder is waiting, so a sweep over reels never
    # asks the gateway for a list it has no use for.
    people: set[str] | None = None

    pending_runs: list[Path] = []
    for day_dir in sorted(p for p in cfg.build_dir.iterdir() if p.name in stamps):
        for run_dir in sorted(p for p in day_dir.iterdir() if p.is_dir()):
            if "." in run_dir.name:
                continue
            if (run_dir / "queued.json").exists() or (run_dir / "published.json").exists():
                continue
            if not (run_dir / "repo.json").exists() and not _is_episode_run(run_dir):
                continue
            pending_runs.append(run_dir)

    if not pending_runs:
        console.print("[bold green]Nothing to recover.[/] [dim]Every recent run is committed.[/]")
        return []

    console.rule(f"[bold]Recovering {len(pending_runs)} unfinished run(s)")
    recovered: list[Path] = []
    skipped: list[tuple[Path, str]] = []

    for run_dir in pending_runs:
        rel = f"{run_dir.parent.name}/{run_dir.name}"
        repo, subject = None, None
        if (run_dir / "repo.json").exists():
            repo = RepoCandidate.model_validate_json((run_dir / "repo.json").read_text())
            label = repo.full_name
            if repo.full_name in covered:
                skipped.append((run_dir, "repo already on cooldown from another run"))
                continue
        else:
            subject = SubjectCandidate.model_validate_json((run_dir / "subject.json").read_text())
            label = subject.name
            if people is None:
                from pipeline import subjects

                people = subjects.covered_keys(cfg)
            if subject.key in people:
                skipped.append((run_dir, "subject already on cooldown from another run"))
                continue
        if room is not None and len(recovered) >= room:
            skipped.append((run_dir, "queue ceiling reached"))
            continue

        if not (run_dir / "out.mp4").exists():
            if repo is not None and not (run_dir / "script.json").exists():
                skipped.append((run_dir, "no script; would need a fresh Claude run"))
                continue
            console.rule(f"[dim]finishing {label}")
            try:
                if repo is not None:
                    finished = _render_one(cfg, repo, run_dir) is not None
                else:
                    script = EpisodeScript.model_validate_json(
                        (run_dir / "episode.json").read_text()
                    )
                    finished = _render_episode(cfg, run_dir, subject, script).exists()
            except typer.Exit:
                # `_render_episode` exits on a subject with no usable pictures,
                # and has said so.
                finished = False
            except Exception as exc:  # noqa: BLE001 -- one bad run must not end the sweep
                log.exception("Recovering %s failed", rel)
                skipped.append((run_dir, f"{type(exc).__name__}: {exc}"))
                continue
            if not finished:
                skipped.append((run_dir, "render produced nothing"))
                continue

        try:
            _enqueue_run(cfg, run_dir, approved=approve)
        except typer.Exit:
            # _enqueue_run already said why. A failure to hand it over leaves
            # the video on disk with no receipt, which is exactly the state
            # this pass exists to find, so the next one tries again.
            skipped.append((run_dir, "gateway would not take it"))
            continue
        recovered.append(run_dir)
        if repo is not None:
            covered.add(repo.full_name)
        else:
            people.add(subject.key)

    console.rule("[bold green]Recovery done" if not skipped else "[bold yellow]Recovery done")
    for run_dir in recovered:
        console.print(f"  [green]✓[/] {run_dir.parent.name}/{run_dir.name}  [dim]queued[/]")
    for run_dir, why in skipped:
        console.print(f"  [dim]·[/] {run_dir.parent.name}/{run_dir.name}  [dim]{why}[/]")
    return recovered


def _is_episode_run(run_dir: Path) -> bool:
    """A folder `--episode` wrote: a subject and its script, and no repo."""
    return (run_dir / "subject.json").exists() and (run_dir / "episode.json").exists()


def _queue_room(cfg: Settings, max_queue: int) -> int:
    """Room left under the ceiling, having said so. 0 when full or unreadable.

    Unreadable is 0 rather than room for the reason the batch gives: guessing
    wrong costs a paid script either way, and unknown must never invite one.
    """
    pending = gateway.fetch_pending_count(cfg)
    if pending is None:
        console.print(
            "[yellow]Cannot read the gateway queue, so the ceiling cannot be honoured.[/] "
            "[dim]Refusing rather than guessing.[/]"
        )
        return 0
    room = max_queue - pending
    if room <= 0:
        console.print(
            f"[bold]Nothing to do.[/] {pending} posts already waiting "
            f"[dim](ceiling {max_queue}).[/]"
        )
        return 0
    console.print(f"[dim]{pending} waiting, room for {room}.[/]")
    return room


def _all_accounts(*, plan: bool) -> None:
    """Tonight's work for every account in this checkout, one after another.

    One process and one schedule for every identity, where there used to be a
    prompt per account naming its flags. What each account does comes from its
    brand's settings on the gateway (`pipeline`, `batch`, `max_queue`), so a
    cadence change is a `--brand-settings push` rather than an edit to a
    schedule held outside git.

    **One account failing never stops the next**, and the exit status is
    non zero if any did, so the report still says so. `--plan` prints what
    each would do after reading its settings and its queue, and spends nothing.
    """
    names = available_accounts()
    if not names:
        console.print("[bold red]No accounts in this checkout.[/]")
        raise typer.Exit(1)

    summary: list[tuple[str, str]] = []
    for name in names:
        console.rule(f"[bold]{name}")
        try:
            line = _night_for(name, plan=plan)
        except typer.Exit as exc:
            line = "ok" if not exc.exit_code else f"failed: stopped with exit {exc.exit_code}"
        except Exception as exc:  # noqa: BLE001 -- one account must not end the night for the next
            log.exception("Account %s failed", name)
            line = f"failed: {type(exc).__name__}: {exc}"
        summary.append((name, line))

    console.rule("[bold]Every account")
    for name, line in summary:
        console.print(f"  {name}  {line}")
    if any(line.startswith("failed") for _, line in summary):
        raise typer.Exit(1)


def _night_for(name: str, *, plan: bool) -> str:
    """One account's night as its brand's settings describe it. Returns its summary line.

    A reel brand takes the star snapshot, renders a batch to the ceiling and
    recovers. An episode brand renders one episode if the queue has room and
    recovers, and recovery is what queues it, the same way a batch's reels are
    queued. The recover step runs whatever happened before it, because it is
    the step that saves a night that went wrong.

    A brand with no readable settings runs nothing rather than defaults, for
    the reason `_apply_brand` refuses a single run.
    """
    from config import apply_brand_settings

    cfg = select_account(name)
    if not cfg.brand:
        return "skipped: no BRAND= in its .env, so there are no settings to run on"
    row = gateway.fetch_brand_settings(cfg)
    if row is None:
        return f"failed: no settings for {cfg.brand} could be read from the gateway"
    settings = row["settings"]
    kind = settings.get("pipeline")
    if kind == "manual":
        return f"skipped: {cfg.brand} is made outside the nightly (pipeline manual)"
    if kind not in ("reel", "episode"):
        return f"failed: {cfg.brand} has pipeline {kind!r}, which is neither reel nor episode"
    apply_brand_settings(cfg, settings)
    batch = settings.get("batch") or 1
    max_queue = settings.get("max_queue")

    if plan:
        pending = gateway.fetch_pending_count(cfg)
        waiting = "queue unreadable" if pending is None else f"{pending} waiting"
        work = (
            f"snapshot, a batch of up to {batch}, recover"
            if kind == "reel"
            else "one episode if there is room, recover"
        )
        return f"plan: {cfg.brand} {kind}, {work}; ceiling {max_queue}, {waiting}"

    report_kind = "batch" if kind == "reel" else "episode"
    host = socket.gethostname()[:64]
    run_id = gateway.report_run(cfg, report_kind, host=host)

    trouble = ""
    rendered = 0
    try:
        if kind == "reel":
            rendered = _reel_night(cfg, batch=batch, max_queue=max_queue)
        else:
            rendered = _episode_night(cfg, max_queue=max_queue)
    except typer.Exit as exc:
        if exc.exit_code:
            trouble = f"{kind} stopped with exit {exc.exit_code}"
    except Exception as exc:  # noqa: BLE001 -- recovery and the next account still run
        log.exception("The %s night for %s failed", kind, name)
        trouble = f"{type(exc).__name__}: {exc}"

    try:
        recovered = _recover(cfg, approve=True, max_queue=max_queue)
    except Exception as exc:  # noqa: BLE001 -- the report still has to land
        log.exception("Recovery for %s failed", name)
        recovered = []
        trouble = trouble or f"recover {type(exc).__name__}: {exc}"

    outcome = "failed" if trouble else "ok"
    gateway.report_run(
        cfg,
        report_kind,
        outcome=outcome,
        run_id=run_id,
        results=[{"subject": d.name[:200], "outcome": "queued"} for d in recovered][:50],
        host=host,
    )
    line = f"{outcome}: {rendered} rendered, {len(recovered)} queued"
    return f"{line}; {trouble}" if trouble else line


def _reel_night(cfg: Settings, *, batch: int, max_queue: int | None) -> int:
    """Snapshot, then a batch to the ceiling. Returns how many rendered.

    The snapshot is first and unconditional, because velocity is most of the
    ranking score and a missed day cannot be backfilled.
    """
    _preflight(need_github=True, need_claude=False)
    count = scraper.snapshot_stars(cfg)
    console.print(f"[bold green]Snapshotted[/] {count} repos")
    try:
        if state := publisher.refresh_token_if_due(cfg):
            console.print(f"[dim]Instagram token renewed, {state.days_left:.0f} days left[/]")
    except publisher.PublishError as exc:
        console.print(f"[yellow]Instagram token not renewed:[/] {exc}")
    _preflight(need_github=True, need_claude=True)
    done = _run_batch(
        cfg, batch, stop_after=None, post=False, cover_url=None, max_queue=max_queue
    )
    return len(done)


def _episode_night(cfg: Settings, *, max_queue: int | None) -> int:
    """One ranked episode if the queue has room. Returns how many rendered."""
    _preflight(need_github=False, need_claude=True)
    if max_queue is not None and _queue_room(cfg, max_queue) <= 0:
        return 0
    _write_episode(cfg, None, render=True)
    return 1


def _show_covered(cfg: Settings) -> None:
    """Print every repo we have committed to a post about.

    The store has always existed as a filter; this makes it readable, because
    "have we done this one already" is a question you ask far more often than
    the scorer does.
    """
    from rich.table import Table

    rows = scraper.covered_repos(cfg)
    if not rows:
        console.print("[dim]Nothing covered yet.[/]")
        return

    today = datetime.now(UTC).date()
    table = Table(title=f"Covered repositories ({len(rows)})", header_style="bold")
    table.add_column("Repository", style="cyan", no_wrap=True)
    table.add_column("Covered")
    table.add_column("Status")

    for full_name, used_on in rows:
        age = (today - date.fromisoformat(used_on)).days
        left = cfg.repo_cooldown_days - age
        recovering_left = cfg.repo_cooldown_days + cfg.repo_cooldown_recovery_days - age
        if left > 0:
            status = f"[yellow]blocked, {left}d left[/]"
        elif recovering_left > 0:
            status = f"[yellow]recovering, {recovering_left}d to full score[/]"
        else:
            status = "[green]free again[/]"
        table.add_row(full_name, used_on, status)

    console.print(table)
    console.print(
        f"[dim]Blocked repos are dropped during discovery, before any README is fetched. "
        f"Recovering ones are eligible but scored down until the ramp finishes. "
        f"Cooldown is {cfg.repo_cooldown_days} days (REPO_COOLDOWN_DAYS), "
        f"recovery is {cfg.repo_cooldown_recovery_days} more "
        f"(REPO_COOLDOWN_RECOVERY_DAYS).[/]"
    )


def _show_destinations(cfg: Settings) -> None:
    """What this account can publish to, read from both ends at once.

    Setting up a destination is two facts in two places: an id in this
    account's `.env`, which is what the fan-out reads to decide whether to
    queue a row at all, and a registration on the gateway, which is what holds
    the credential and does the publishing. Either one alone is a destination
    that does nothing, and until this existed neither could be checked without
    a session cookie or a publish.

    The two failures it is built to name are both silent:

    - **An id here and no registration there** is a queued row nothing can
      publish. `--enqueue` does not check, because the queue route validates
      that the media exists and never that the account does, so the row sits
      until its slot fires days later and fails.
    - **A registration there and no id here** is a destination the fan-out
      skips without a word. That is deliberate, so a render still queues the
      platforms it can, and it means a forgotten line reads exactly like a
      night that meant to publish to three.

    Slots are counted rather than listed. The question here is whether a
    destination has a schedule at all, since one with none is registered,
    configured, and will never publish; which times it holds is the panel's
    question.
    """
    from rich.table import Table

    rows = gateway.fetch_accounts(cfg)

    # The four ids this account holds, in the order a new identity fills them:
    # a channel is one OAuth trip and an Instagram token is a Meta app.
    local = {
        "youtube": cfg.youtube_channel_id,
        "tiktok": cfg.tiktok_open_id,
        "facebook": cfg.facebook_page_id,
        "instagram": cfg.ig_user_id,
    }
    registered = {str(row.get("account_id", "")): row for row in (rows or [])}

    table = Table(title=f"Destinations for {cfg.account}", title_justify="left")
    table.add_column("Platform")
    table.add_column("Id in .env")
    table.add_column("Gateway")
    table.add_column("Brand")
    table.add_column("Slots", justify="right")

    for platform, account_id in local.items():
        if not account_id:
            table.add_row(platform, "[dim]not set[/]", "", "", "")
            continue
        row = registered.get(account_id)
        if rows is None:
            state, brand, slots = "[dim]unreachable[/]", "", ""
        elif row is None:
            state, brand, slots = "[bold red]not registered[/]", "", ""
        else:
            # A row whose second write never landed is the shape a half
            # finished registration leaves, and it is the one the scheduler
            # picks up and fails on. The routes write credentials first so this
            # cannot happen, which makes it worth showing rather than hiding.
            ok = "registered" if row.get("credentials") else "[bold red]no credentials[/]"
            if not row.get("active"):
                ok += " [yellow](paused)[/]"
            state = ok
            brand = str(row.get("brand") or "")
            slots = str(row.get("slots") or 0)
            if not row.get("slots"):
                slots = "[bold red]0[/]"
        table.add_row(platform, account_id, state, brand, slots)

    console.print(table)

    if rows is None:
        # Three causes and they are worth naming together, because the third is
        # the likely one and reads as the first. The gateway image deploys
        # itself and this checkout is pulled by hand, so the side that lags is
        # usually the one being asked, and a 404 from a deployment older than
        # this endpoint is indistinguishable here from a service that is down.
        console.print(
            "[yellow]The gateway did not answer, so only the left half is real.[/] "
            "[dim]It is down, GATEWAY_URL and GATEWAY_TOKEN are unset, or it is "
            "older than /api/accounts and needs a deploy.[/]"
        )
        return

    # The brand is what groups an identity's boards in the panel and what a
    # `brand=` slot line resolves against, and it is a label rather than a
    # foreign key: nothing checks it, a typo puts a board in a group of its own,
    # and it is invisible until somebody opens the panel. So the one comparison
    # worth making automatically is between what this account declares and what
    # the gateway stored.
    declared = cfg.brand.strip()
    stored = {str(registered[i].get("brand") or "") for i in local.values() if i in registered}
    if declared and stored - {declared}:
        console.print(
            f"[yellow]This account declares BRAND={declared} and the gateway has "
            f"{', '.join(sorted(repr(b) for b in stored))}.[/] "
            f"[dim]Re-run the consent trip for the odd one out, or correct BRAND=.[/]"
        )
    elif not declared and stored:
        console.print(
            f"[dim]No BRAND= set here; the gateway derived "
            f"{', '.join(sorted(repr(b) for b in stored))} from the handles. "
            f"Setting it is what lets one GATEWAY_SLOTS line cover every platform.[/]"
        )

    missing = [p for p, i in local.items() if not i]
    if missing:
        console.print(
            f"[dim]Not set up: {', '.join(missing)}. "
            f"`uv run python scripts/authorise.py <platform> --account {cfg.account}`[/]"
        )


def _show_history(cfg: Settings) -> None:
    """Every repo this account has touched, and how far it got.

    `--covered` answers "may discovery pick this", which is the scorer's
    question rather than the one a person asks. This answers "have we talked
    about this, and when did it go out", which needs three records that live in
    three places and have never been read together.

    The three are deliberately different strengths and stay distinguishable
    rather than being flattened into one date. Covered is a commitment and is
    the only one that blocks discovery, for `repo_cooldown_days`. Rendered is
    only "a video exists", so a repo can sit there having cost a script, a
    voiceover and a render and never have gone out. Posted is the last time a
    Reel about it actually published.

    **Made and Posted are separate columns because they are days apart.** The
    queue is meant to sit about three days deep, so a Reel published this
    morning was written from whatever the code said earlier in the week. Read
    together with Recipe, that is what makes "did the change work" answerable:
    rows are comparable when their recipes match and not when they do not, and
    the publish date says nothing about either.

    Publish dates come from the queue rather than from `/api/results`, which
    omits a post until it has a retention reading. A Reel that went out this
    afternoon has none, and reporting it as never posted would be wrong in
    exactly the window someone is most likely to be looking.

    Degrades the way everything else that reads the gateway does. With it
    unreachable this still prints the local store, which is the half that
    decides what happens tomorrow morning.
    """
    from rich.table import Table

    # Merged in memory, not written back. `data/used_repos.json` is one file on
    # one laptop and the nightly marks its repos on the render host, so reading
    # the local store alone reports a repo this account committed to days ago as
    # never covered. Discovery already folds the two together with
    # `_sync_covered`; a listing command has no business writing the store as a
    # side effect of being run, so it does the same merge and keeps it.
    #
    # The newest date wins on a conflict, matching `UsedRepos.merge`.
    covered = dict(scraper.covered_repos(cfg))
    for name, when in gateway.fetch_covered(cfg).items():
        day = when[:10]
        if day and (name not in covered or day > covered[name]):
            covered[name] = day
    rendered = gateway.fetch_rendered(cfg)
    readings = {
        row["repo_full_name"]: row
        for row in gateway.fetch_results(cfg)
        if row.get("repo_full_name")
    }

    # Last publish wins per repo. The cooldown stops two inside its window, but
    # `--unmark` and a re-post can put one either side of it.
    # Trial reposts are shown beside the first post rather than replacing it:
    # they went to non-followers only, so they are not "when it went out".
    posts: dict[str, dict] = {}
    trials: dict[str, str] = {}
    for row in gateway.fetch_queue(cfg) or []:
        name, when = row.get("repo_full_name"), row.get("published_at")
        if not name or not when:
            continue
        if row.get("trial"):
            trials[name] = max(trials.get(name, ""), when)
            continue
        if when > (posts.get(name, {}).get("published_at") or ""):
            posts[name] = row
    # A Reel put out with `--publish` never made a queue row, so the readings
    # are the only trace it left. Fewer columns is worth far more than absence.
    for name, row in readings.items():
        if name not in posts:
            posts[name] = row

    names = sorted(set(covered) | set(rendered) | set(posts))
    if not names:
        console.print("[dim]Nothing touched yet.[/]")
        return

    def _day(value: str | None) -> str:
        return (value or "")[:10]

    def _latest(name: str) -> str:
        return max(
            _day(covered.get(name)),
            _day(rendered.get(name)),
            _day((posts.get(name) or {}).get("published_at")),
        )

    names.sort(key=_latest, reverse=True)

    today = datetime.now(UTC).date()
    table = Table(title=f"Repositories touched ({len(names)})", header_style="bold")
    table.add_column("Repository", style="cyan", no_wrap=True, overflow="ellipsis")
    table.add_column("Made")
    table.add_column("Posted")
    table.add_column("Views", justify="right")
    table.add_column("Skip", justify="right")
    table.add_column("Recipe", style="dim")
    table.add_column("Status")

    posted_count = 0
    for name in names:
        post = posts.get(name) or {}
        reading = readings.get(name) or {}
        published = _day(post.get("published_at"))
        if published:
            posted_count += 1

        used_on = covered.get(name)
        if used_on:
            left = cfg.repo_cooldown_days - (today - date.fromisoformat(used_on)).days
            status = f"[yellow]{left}d left[/]" if left > 0 else "[green]free again[/]"
        elif name in rendered:
            # Rendered and never committed to, so nothing blocks it and a video
            # may be sitting on a disk having cost a full run.
            status = "[dim]not committed[/]"
        else:
            status = ""

        # The commit half only. The digest after it separates two runs from one
        # checkout with a prompt edited in between, which matters to `--results`
        # and is more than a column this wide can carry.
        recipe = str(post.get("recipe") or reading.get("recipe") or "").split(".")[0]
        skip, views = reading.get("skip_rate"), reading.get("views")
        if name in trials:
            published += f" [dim]+ trial {_day(trials[name])}[/]"
        table.add_row(
            name,
            _day(post.get("created_at") or rendered.get(name)),
            published,
            f"{int(views):,}" if views else "",
            f"{float(skip):.1f}%" if skip else "",
            recipe or ("[dim]before[/]" if published else ""),
            status,
        )

    console.print(table)

    stranded = sum(1 for n in names if n in rendered and n not in posts)
    console.print(
        f"[dim]{posted_count} of {len(names)} have published. {stranded} have a render "
        f"and no post, which is a draft, a queued post waiting for its slot, or one "
        f"that failed quietly.\n"
        f"Made is when the video reached the queue, Posted is when its slot fired, and "
        f"the gap between them is how deep the queue was. Two rows are only comparable "
        f"when their recipes match.[/]"
    )


def _trial_repost(cfg: Settings, count: int, *, dry: bool = False) -> None:
    """Queue the account's best past Reels again, as Instagram Trial Reels.

    A trial goes only to non-followers and Instagram graduates it to the profile
    if it performs, so a proven video reaches people who never saw it without
    showing followers a repeat. The gateway publishes trials on `kind=trial`
    slots only (docs/gateway.md).

    Picked by `pipeline/trial.py`: settled Instagram posts at least 30 days old,
    ranked on average watch time and saves per thousand views, never tried
    before. The video is uploaded again from its run folder, because the gateway
    keeps its own copy for a week; no render folder, no trial.

    **Not a commitment.** No cooldown starts and no `queued.json` is written:
    the repo was committed when it first went out. `trial.json` in the run
    folder is the receipt, and the gateway's queue is the other half of the
    "tried before" check.
    """
    if not cfg.ig_user_id:
        console.print(
            "[bold red]No IG_USER_ID for this account.[/] [dim]Trials are Instagram only.[/]"
        )
        raise typer.Exit(1)
    queue = gateway.fetch_queue(cfg, whole=True)
    if queue is None:
        console.print(
            "[yellow]Cannot read the whole gateway queue.[/] "
            "[dim]Refusing rather than queueing a trial twice.[/]"
        )
        raise typer.Exit(1)
    room = trial_mod.MAX_WAITING - trial_mod.waiting(queue)
    if room <= 0 and not dry:
        console.print(
            f"[bold]Nothing to do.[/] {trial_mod.MAX_WAITING} trials already waiting."
        )
        return

    results = gateway.fetch_results(cfg, include_trials=True, limit=trial_mod.RESULTS_LIMIT)
    runs = results_mod.run_dirs_by_repo(cfg.build_dir)
    exclude = trial_mod.tried(results, queue)
    exclude |= {repo for repo, run in runs.items() if (run / "trial.json").exists()}
    # No render to upload means no trial: left out before ranking, so it does
    # not take a place a video that can go would have had.
    exclude |= {
        repo for repo in (str(r.get("repo_full_name") or "") for r in results)
        if repo not in runs or not (runs[repo] / "out.mp4").exists()
    }
    picks = trial_mod.pick(
        results, now=datetime.now(UTC), exclude=exclude, count=count if dry else min(count, room)
    )
    if not picks:
        console.print("[dim]No past post qualifies for a trial yet.[/]")
        return

    for row in picks:
        repo = str(row["repo_full_name"])
        run_dir = runs[repo]
        watch = float(row.get("avg_watch_ms") or 0) / 1000
        console.print(
            f"[cyan]{repo}[/] {int(row.get('views') or 0):,} views, {watch:.1f}s watch, "
            f"{trial_mod.saves_per_1k(row):.1f} saves/1k [dim]({run_dir.parent.name})[/]"
        )
        if dry:
            continue
        video_url = gateway.upload_media(run_dir / "out.mp4", run_dir.name, cfg)
        if not video_url:
            console.print("[bold red]Upload failed[/] [dim](is the gateway reachable?)[/]")
            raise typer.Exit(1)
        cover_path = run_dir / "cover.png"
        cover_url = (
            gateway.upload_media(cover_path, run_dir.name, cfg) if cover_path.exists() else None
        )
        caption_path = run_dir / "caption.txt"
        result = gateway.enqueue(
            video_url.rsplit("/", 1)[-1],
            f"https://github.com/{repo}",
            cfg,
            caption=caption_path.read_text().strip() if caption_path.exists() else "",
            cover_name=cover_url.rsplit("/", 1)[-1] if cover_url else None,
            repo_full_name=repo,
            approved=True,
            recipe=str(row.get("recipe") or ""),
            hook=str(row.get("hook") or ""),
            trial=True,
        )
        if result is None:
            console.print("[bold red]The gateway would not take it.[/] [dim]Nothing was queued.[/]")
            raise typer.Exit(1)
        (run_dir / "trial.json").write_text(
            json.dumps(
                {"id": result.get("id"), "queued_at": datetime.now(UTC).isoformat(),
                 "first_media_id": row.get("media_id")},
                indent=2,
            )
        )
        console.print(f"  [green]queued as trial #{result.get('id')}[/]")


def _show_trial_cohort(cfg: Settings) -> None:
    """Each trial repost next to its own first post.

    The question is whether a trial reaches people the first post did not, so
    the comparison is per video rather than per group: same video, same
    caption, one audience of followers and their reach, one of non-followers.
    """
    from rich.table import Table

    rows = gateway.fetch_results(cfg, include_trials=True, limit=trial_mod.RESULTS_LIMIT)
    firsts: dict[str, dict] = {}
    for r in rows:
        repo = str(r.get("repo_full_name") or "")
        newer = (r.get("published_at") or "") > (firsts.get(repo, {}).get("published_at") or "")
        if repo and not r.get("trial") and newer:
            firsts[repo] = r
    trials = [r for r in rows if r.get("trial")]
    if not trials:
        console.print("[dim]No trial has a reading yet.[/]")
        return
    table = Table(title=f"Trials against their first post ({len(trials)})", header_style="bold")
    for column in ("Repository", "Trial out", "Views", "First views", "Watch", "First watch",
                   "Saves/1k", "First saves/1k"):
        table.add_column(column, justify="left" if column == "Repository" else "right")
    for t in sorted(trials, key=lambda r: r.get("published_at") or ""):
        f = firsts.get(str(t.get("repo_full_name") or ""), {})

        def views(r: dict) -> str:
            return f"{int(r['views']):,}" if r.get("views") else ""

        def watch(r: dict) -> str:
            return f"{float(r['avg_watch_ms']) / 1000:.1f}s" if r.get("avg_watch_ms") else ""

        def saves(r: dict) -> str:
            return f"{trial_mod.saves_per_1k(r):.1f}" if r else ""

        table.add_row(
            str(t.get("repo_full_name") or ""), str(t.get("published_at") or "")[:10],
            views(t), views(f), watch(t), watch(f), saves(t), saves(f),
        )
    console.print(table)
    console.print(
        "[dim]A trial is shown to non-followers only. Its readings settle like any post's, "
        "in about three days.[/]"
    )


def _show_cohorts(cfg: Settings, dimension: str) -> None:
    """Group the published Reels by something and compare the groups.

    Every number in `IDEAS.md` was computed by hand in a session and pasted in,
    and `CLAUDE.md` already names what that costs: a fact about the numbers goes
    stale silently and the only symptom is worse decisions. This recomputes.

    Two dimensions, because they are the two questions the account keeps asking
    and neither could be answered from anything the pipeline printed.

    `recipe` is "did the change work". Rows are comparable when their recipes
    match and not when they do not, and until the recipe travelled with the
    video there was no way to group by it. Publish dates cannot stand in: the
    queue runs days deep, so eight changes landing in one evening are
    indistinguishable from the four videos already queued when they landed.

    `slot` is "does it matter when it goes out". The slot a post lands in is
    decided by queue position rather than by anything about the video, so the
    groups are close to randomly assigned with respect to content, which is
    rare enough here to be worth using.

    **Read the breakouts column, not the median.** Eight of the first 58 posts
    carried a third of all views, so the median describes the post that failed
    and the tail is where everything actually is. Two cohorts can have identical
    medians and completely different value.

    Posts that have not finished arriving are held back rather than shown with
    an age column and a warning. A Reel reaches about 99 percent of its final
    views by its third daily reading, so a cohort holding yesterday's post is
    not reporting a worse slot, it is reporting a younger post. The count that
    was dropped is printed, because a table that silently lost four posts reads
    as one that covered everything.
    """
    from rich.table import Table

    # A post reaches about 99 percent of its final views by its third daily
    # reading and 56 percent by its first, measured on this account's own
    # history and shown on the panel's Insights page. Counting one that has not
    # finished arriving does not report a worse slot, it reports a younger post.
    #
    # The number is duplicated from `gateway/analysis.py` rather than imported,
    # because the pipeline holds no gateway code and the gateway holds no
    # pipeline code. Both read it from the same `readings` field, so the two
    # views hold back the same posts, which is the property worth having.
    settled_after = 3
    everything = [r for r in gateway.fetch_results(cfg) if r.get("skip_rate")]
    # A gateway too old to send `readings` sends nothing rather than zero, and
    # no history is not evidence that a post is unsettled.
    rows = [
        r for r in everything
        if r.get("readings") is None or int(r["readings"]) >= settled_after
    ]
    held_back = len(everything) - len(rows)
    if not rows:
        console.print(
            "[dim]No results yet. Either the gateway is unreachable, or no post has a "
            "retention reading, which takes a few hours after publishing.[/]"
        )
        return

    def _slot(row: dict) -> str:
        """The hour a post went out, not the minute.

        The scheduler jitters each slot by an offset derived from the slot id
        and the date, so no two posts share a publish time and grouping on the
        exact stamp gives 43 cohorts of one. The hour is the slot. A slot that
        straddles an hour boundary splits into two rows, which is visible and
        honest; clustering nearby times would be guessing at the schedule from
        its output.
        """
        stamp = row.get("published_at") or ""
        with contextlib.suppress(ValueError):
            return f"{datetime.fromisoformat(stamp).astimezone(UTC):%H}:00 UTC"
        return "unknown"

    def _recipe(row: dict) -> str:
        return str(row.get("recipe") or "") or "before recipes"

    key = {"slot": _slot, "recipe": _recipe}.get(dimension)
    if key is None:
        console.print(
            f"[bold red]No such dimension:[/] {dimension} [dim](recipe or slot)[/]"
        )
        raise typer.Exit(1)

    cohorts: dict[str, list[dict]] = {}
    for row in rows:
        cohorts.setdefault(key(row), []).append(row)

    table = Table(
        title=f"Cohorts by {dimension} ({len(rows)} posts with readings)",
        header_style="bold",
    )
    table.add_column(dimension.title(), style="cyan", no_wrap=True)
    table.add_column("n", justify="right")
    table.add_column("Skip", justify="right")
    table.add_column("Views", justify="right")
    table.add_column("Best", justify="right")
    table.add_column("Over 500", justify="right")
    table.add_column("Under 60%", justify="right")

    # Slots read in time order, because the question is about the shape of the
    # day. Recipes have no meaningful order, so the biggest cohort leads.
    order = (
        (lambda kv: kv[0]) if dimension == "slot" else (lambda kv: (-len(kv[1]), kv[0]))
    )
    for name, group in sorted(cohorts.items(), key=order):
        skips = [float(r["skip_rate"]) for r in group]
        views = [int(r.get("views") or 0) for r in group]
        # The threshold the whole file is judged against: under it, median views
        # jumped several fold. Counted rather than averaged, because it is a
        # question about how often a post clears a bar.
        good = sum(1 for s in skips if s < 60)
        big = sum(1 for v in views if v > 500)
        table.add_row(
            name,
            str(len(group)),
            f"{median(skips):.1f}%",
            f"{median(views):,.0f}",
            f"{max(views):,}",
            f"{big} ({100 * big / len(group):.0f}%)",
            f"{good} ({100 * good / len(group):.0f}%)",
        )

    console.print(table)
    console.print(
        "[dim]Skip is the share who scrolled past inside the first three seconds. "
        "Under 60% is the threshold below which median views jumped several fold, "
        "and Over 500 is how often a post actually reached anybody.\n"
        + (
            f"{held_back} post(s) held back, having fewer than {settled_after} readings "
            "and so not finished arriving.\n"
            if held_back
            else ""
        )
        + "n is small here, so treat a gap of a few points as noise.[/]"
    )


def _show_results(cfg: Settings) -> None:
    """What the published Reels did, worst opening last.

    The same data the scriptwriter is now given, for the person deciding what
    to change next. Sorted by skip rate rather than by date, because the
    question is which opening worked rather than what happened when.
    """
    from rich.table import Table

    posts = results_mod.past_posts(cfg, limit=50)
    if not posts:
        console.print(
            "[dim]No results yet. Either the gateway is unreachable, or no post "
            "has a retention reading, which takes a few hours after publishing.[/]"
        )
        return

    table = Table(title=f"Published Reels ({len(posts)})", header_style="bold")
    table.add_column("Skip", justify="right")
    table.add_column("Watch", justify="right")
    table.add_column("Views", justify="right")
    table.add_column("Hook", style="cyan")
    table.add_column("Recipe", style="dim")

    for post in posts:
        # 30 to 40 percent is the published average for this format. Colour is
        # against that rather than against the account's own spread, which
        # would make the least bad of a bad set look green.
        colour = "green" if post.skip_rate < 50 else "yellow" if post.skip_rate < 70 else "red"
        table.add_row(
            f"[{colour}]{post.skip_rate:.1f}%[/]",
            f"{post.avg_watch_s:.1f}s",
            f"{post.views:,}",
            post.hook,
            post.recipe or "before recipes",
        )

    console.print(table)
    console.print(
        "[dim]Skip is the share who scrolled past inside the first three seconds, so it "
        "scores the hook alone. Educational Reels average 30 to 40 percent.\n"
        "Recipe is the checkout and settings that wrote the script. Two rows with "
        "different recipes are not comparable.[/]"
    )


def _backfill(cfg: Settings, *, apply: bool) -> None:
    """Bring a Reel posted outside the pipeline into the feedback loop.

    Lists by default and registers only with `--yes`, because it reads the whole
    account and matches on text that has been through a phone keyboard. Seeing
    which run folder it believes made which post costs one command; finding out
    afterwards that it registered a `.v2` draft costs the loop its credibility.
    """
    from rich.table import Table

    try:
        found = backfill_mod.plan(cfg)
    except publisher.PublishError as exc:
        console.print(f"[bold red]Could not read the account's media:[/] {exc}")
        raise typer.Exit(1) from exc

    if found.ambiguous:
        console.print(
            f"[yellow]{len(found.ambiguous)} caption(s) are claimed by more than one run "
            "folder and were skipped.[/] [dim]Rename or move aside the folders that did "
            "not ship.[/]"
        )
    if found.unmatched:
        console.print(
            f"[dim]{len(found.unmatched)} live post(s) match no run folder: "
            f"{', '.join(m.get('id', '?') for m in found.unmatched)}. A caption edited "
            "after posting will land here.[/]"
        )
    if not found.matched:
        console.print("[dim]Nothing to backfill.[/]")
        return

    table = Table(title=f"Matched ({len(found.matched)})", header_style="bold")
    table.add_column("Published")
    table.add_column("Repo", style="cyan")
    table.add_column("Run", style="dim")
    table.add_column("Hook")

    for match in found.matched:
        table.add_row(
            match.published_at.strftime("%Y-%m-%d %H:%M"),
            match.repo_full_name,
            f"{match.run.parent.name}/{match.run.name}",
            match.hook,
        )
    console.print(table)

    if not apply:
        console.print(
            "[dim]Nothing was registered. Re-run with --yes once the pairings above "
            "look right. Registering is for measurement only and never replies to a "
            "comment.[/]"
        )
        return

    done = backfill_mod.apply(cfg, found.matched)
    console.print(
        f"[bold green]Registered[/] {len(done)} of {len(found.matched)} "
        "[dim](numbers arrive on the gateway's next insights sweep, within six hours)[/]"
    )


def _publish_run(cfg: Settings, run_dir: Path, *, cover_url: str | None = None) -> None:
    """Upload a finished run and start its cooldown.

    Shared by `--post` and `--publish` so there is exactly one definition of
    what posting means, including the part that is easy to forget: the cooldown
    starts here and nowhere else.
    """
    if not run_dir.is_dir():
        console.print(f"[bold red]No such build dir:[/] {run_dir}")
        raise typer.Exit(1)

    video_path = run_dir / "out.mp4"
    if not video_path.exists():
        console.print(f"[bold red]No video in {run_dir}[/] [dim](expected out.mp4)[/]")
        raise typer.Exit(1)

    # A second --publish on the same folder would post the same Reel twice, and
    # unattended is exactly where that mistake goes unnoticed.
    receipt_path = run_dir / "published.json"
    if receipt_path.exists():
        prior = json.loads(receipt_path.read_text())
        console.print(
            f"[yellow]Already published[/] on {prior.get('published_at', '?')} "
            f"({prior.get('permalink') or prior.get('media_id')}).\n"
            f"[dim]Delete {receipt_path} to publish it again.[/]"
        )
        return

    repo_path = run_dir / "repo.json"
    repo = RepoCandidate.model_validate_json(repo_path.read_text()) if repo_path.exists() else None

    caption_path = run_dir / "caption.txt"
    caption = caption_path.read_text().strip() if caption_path.exists() else ""
    if not caption:
        console.print("[yellow]No caption.txt in this run; posting without a caption.[/]")

    # Meta fetches both of these from its own servers while the container is
    # created, so they have to be public before the publish, not after.
    if cover_url is None:
        with console.status("Hosting the cover..."):
            cover_url = gateway.upload_cover(run_dir / "cover.png", run_dir.name, cfg)
        if cover_url:
            console.print(f"[dim]Cover hosted at {cover_url}[/]")

    with console.status("Hosting the video..."):
        video_url = gateway.upload_media(video_path, run_dir.name, cfg)
    if not video_url:
        # Unlike the cover, there is no fallback. Meta will not take the bytes.
        console.print(
            "[bold red]Cannot publish[/] the video has nowhere public to live.\n"
            "[dim]Meta fetches the MP4 rather than accepting an upload on this API path. "
            "Set GATEWAY_URL and GATEWAY_TOKEN, or host it yourself.[/]"
        )
        raise typer.Exit(1)
    console.print(f"[dim]Video hosted at {video_url}[/]")

    try:
        with console.status("Waiting for Instagram to fetch and process..."):
            result = publisher.publish_reel(
                video_path, caption, cfg, video_url=video_url, cover_url=cover_url
            )
    except publisher.PublishError as exc:
        console.print(f"[bold red]Publish failed[/]\n{exc}")
        raise typer.Exit(1) from exc

    receipt_path.write_text(
        json.dumps(
            {
                "media_id": result.media_id,
                "permalink": result.permalink,
                "published_at": datetime.now(UTC).isoformat(),
                "repo": repo.full_name if repo else None,
            },
            indent=2,
        )
        + "\n"
    )

    console.print(f"[bold green]Published[/] {result.permalink or result.media_id}")

    if repo:
        # Only now does a media id exist, which is why this cannot happen
        # earlier. A failure here costs the keyword mechanic on one post and is
        # recoverable by hand for the seven days Meta allows a reply to a
        # comment.
        keyword = gateway.keyword_for(repo.full_name, cfg)
        if gateway.register_post(result.media_id, repo.url, cfg, keyword=keyword):
            console.print(f"[dim]Gateway is watching for comments matching '{keyword}'.[/]")
        scraper.mark_featured(cfg, repo.full_name)
        console.print(
            f"[dim]{repo.full_name} is on cooldown for {cfg.repo_cooldown_days} days.[/]"
        )
    else:
        console.print(
            "[yellow]No repo.json in this run, so no cooldown was started.[/] "
            "[dim]Run --posted <owner/repo> by hand.[/]"
        )


def _write_episode(cfg: Settings, subject_name: str | None, *, render: bool = False) -> Path:
    """Pick tonight's subject, write the episode, and leave it in a run folder.

    The stage between discovery and a render for the second niche, and it stops
    where the render does: there is no shot kit that consumes one of these yet,
    so this writes `subject.json` and `episode.json` and says what is missing
    rather than pretending a video is one command away.

    The run folder is the same `build/<account>/<date>/<slug>/` every other
    stage reads, so when the kit exists it has somewhere to read from and
    `--adopt` has somewhere to put a hand render meanwhile.
    """
    from pipeline import episodes, subjects

    console.print("[dim]Finding tonight's subject...[/]")
    if subject_name:
        subject = subjects.lookup(subject_name)
        if subject is None:
            console.print(
                f"[bold red]Could not confirm {subject_name!r}[/] "
                "[dim](not a person on Wikidata, or too recent to quote freely)[/]"
            )
            raise typer.Exit(1)
    else:
        ranked = subjects.discover(cfg, ai=cfg.claude_research, covered=subjects.covered_keys(cfg))
        if not ranked:
            console.print("[bold red]Nothing ranked.[/] [dim]The catalogue is unreachable.[/]")
            raise typer.Exit(1)
        subject = ranked[0]

    console.print(f"[bold green]Tonight:[/] {subject.name} [dim]({subject.description})[/]")
    script = episodes.write(cfg, subject)

    run_dir = cfg.build_dir / date.today().isoformat() / subject.slug
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "subject.json").write_text(subject.model_dump_json(indent=2) + "\n")
    (run_dir / "episode.json").write_text(script.model_dump_json(indent=2) + "\n")
    if script.caption_text:
        (run_dir / "caption.txt").write_text(script.caption_text.strip() + "\n")

    console.print(f"\n[bold]{script.hook}[/]")
    for line in script.lines:
        console.print(f"  [dim]{line}[/]")
    console.print(f"\n[dim]Source: {script.source}[/]")
    console.print(f"[dim]{script.word_count} words across {len(script.lines)} lines[/]")
    console.print(f"\n[bold green]Written[/] to {run_dir}")
    if not render:
        console.print("[dim]Add --render to speak it and cut it.[/]")
        return run_dir

    _render_episode(cfg, run_dir, subject, script)
    return run_dir


def _render_episode(cfg: Settings, run_dir: Path, subject, script) -> Path:
    """Stage the pictures, speak the lines, and render the episode.

    The three stages after the script, in the order they depend on each other.
    Each writes into the run folder, so an interrupted run resumes from
    whatever is already on disk rather than paying for the script again, which
    is the rule every stage of account 1's pipeline already follows.
    """
    from pipeline import artefacts as artefacts_mod
    from pipeline import episodespec, renderer, tts

    # Staged per run, and deleted once the cover exists, so a resumed episode
    # has to put its pictures back rather than trusting `artefacts.json`. The
    # prune only removes other runs' directories once they are a day old.
    run_key = renderer.staging_key(cfg.account, subject.slug)
    renderer.prune_staged_assets(cfg.video_dir, run_key)
    keep_dir = run_dir / "artefacts"

    staged_path = run_dir / "artefacts.json"
    staged = None
    if staged_path.exists():
        staged = artefacts_mod.restage(
            json.loads(staged_path.read_text()), cfg.video_dir, run_key=run_key, keep_dir=keep_dir
        )
        if staged is None:
            console.print("[dim]Kept pictures are missing; staging them again.[/]")
    if staged is None:
        with console.status("Staging the pictures..."):
            staged = artefacts_mod.stage(
                subject, cfg.video_dir, run_key=run_key, keep_dir=keep_dir, prefer=script.source
            )
    staged_path.write_text(json.dumps(staged, indent=2) + "\n")
    if not staged:
        console.print(
            "[bold red]No usable artefacts.[/] [dim]Every picture Commons holds for "
            "this subject is either under copyright or too small to fill a frame.[/]"
        )
        raise typer.Exit(1)
    console.print(f"[dim]{len(staged)} artefacts staged[/]")

    timing_path = run_dir / "timing.json"
    voice_dir = run_dir / "voice"
    if timing_path.exists() and (voice_dir / "voice.wav").exists():
        timing = json.loads(timing_path.read_text())
    else:
        with console.status(f"Speaking {len(script.lines)} lines..."):
            timing = tts.speak_lines(script.lines, voice_dir, cfg)
        timing_path.write_text(json.dumps(timing, indent=2) + "\n")
    console.print(f"[dim]{timing['seconds']:.1f}s of voiceover[/]")

    audio_src = renderer.stage_asset(voice_dir / "voice.wav", cfg.video_dir, run_key)

    spec = episodespec.build(script, subject, staged, timing, cfg, audio_src=audio_src)
    (run_dir / "spec.json").write_text(spec.model_dump_json(indent=2) + "\n")

    out_path = run_dir / "out.mp4"
    with console.status(f"Rendering {spec.durationInFrames} frames..."):
        renderer.render_episode(spec, out_path, cfg)
    console.print(f"[bold green]Rendered[/] {out_path}")

    if renderer.render_episode_cover(spec, run_dir / "cover.png", cfg):
        console.print("[dim]Cover still written[/]")
    # The video and its cover exist. The pictures stay in `artefacts/` in the
    # run folder, which is what a resumed render restages from.
    renderer.release_staged(cfg.video_dir, run_key)

    # **The queue reads `script.json`, not `episode.json`.** Everything after a
    # render is written about account 1's script: `_enqueue_run` takes the hook
    # from there and the YouTube leg refuses a row without one, so an episode
    # that skipped this would queue on Instagram with no hook for the feedback
    # loop and silently not queue on YouTube at all. Writing both is what makes
    # a generated episode an ordinary run folder.
    (run_dir / "script.json").write_text(
        VideoScript(
            hook=script.hook,
            spoken_script=" ".join(script.lines),
            visual_cues=[],
            caption_text=script.caption_text,
        ).model_dump_json(indent=2)
        + "\n"
    )
    console.print(
        f"[dim]Queue it with --account {cfg.account} "
        f"--enqueue {run_dir.parent.name}/{run_dir.name} --approve[/]"
    )
    return out_path


def _adopt_video(cfg: Settings, video: Path, *, hook: str, slug: str | None) -> Path:
    """Put a hand rendered video into the run folder shape everything else reads.

    The pipeline writes `build/<account>/<date>/<slug>/` and every stage after
    the render reads that folder rather than the thing that produced it. A
    second account's episodes are hand rendered from `video/src/spinoff/` until
    discovery and scripting cover that niche, so without this they can only be
    uploaded from a phone, and none of the queue, the fan-out, the slots, the
    panel or the insights sweep sees them at all. With it, a hand render is an
    ordinary run and `--enqueue` takes it from there.

    **The sidecars are read from beside the video** rather than passed as four
    more flags, because they are already written beside it: `cover.png`,
    `caption.txt`, and `lines.json` when the spoken lines were kept. The hook is
    the one thing with no natural file, and it is what the feedback loop reads
    back into the next prompt, so it is a required argument rather than a
    default nobody would notice was empty.

    This writes a folder and nothing else. It does not upload, queue, or start
    a cooldown, so running it twice costs a directory.
    """
    if not video.is_file():
        console.print(f"[bold red]No such video:[/] {video}")
        raise typer.Exit(1)
    if video.suffix.lower() != ".mp4":
        console.print(f"[bold red]Expected an .mp4:[/] {video.name}")
        raise typer.Exit(1)

    name = slug or video.stem
    name = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    run_dir = cfg.build_dir / date.today().isoformat() / name
    if (run_dir / "out.mp4").exists():
        console.print(
            f"[yellow]{run_dir} already holds a video.[/] "
            "[dim]Pass a different --slug, or move the folder aside.[/]"
        )
        raise typer.Exit(1)
    run_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(video, run_dir / "out.mp4")

    cover = video.with_name("cover.png")
    if cover.is_file():
        shutil.copy2(cover, run_dir / "cover.png")
    else:
        console.print(
            "[yellow]No cover.png beside the video.[/] "
            "[dim]The row will show a black player in the panel.[/]"
        )

    caption_src = video.with_name("caption.txt")
    caption = caption_src.read_text().strip() if caption_src.is_file() else ""
    if caption:
        (run_dir / "caption.txt").write_text(caption + "\n")
    else:
        console.print(
            "[yellow]No caption.txt beside the video.[/] "
            "[dim]It will publish with an empty description.[/]"
        )

    lines_src = video.with_name("lines.json")
    spoken = ""
    if lines_src.is_file():
        parsed = json.loads(lines_src.read_text())
        spoken = " ".join(parsed["lines"] if isinstance(parsed, dict) else parsed)

    # An empty `visual_cues` rather than a description of the shots. The field
    # is what the renderer is told to draw, and this video is already rendered,
    # so anything written here would be a record of shots nothing will read.
    script = VideoScript(
        hook=hook, spoken_script=spoken, visual_cues=[], caption_text=caption
    )
    (run_dir / "script.json").write_text(script.model_dump_json(indent=2) + "\n")

    console.print(f"[bold green]Adopted[/] {video.name} [dim]as {run_dir}[/]")
    console.print(
        f"[dim]Queue it with --account {cfg.account} "
        f"--enqueue {run_dir.parent.name}/{run_dir.name} --approve[/]"
    )
    return run_dir


def _parse_pin(at: str | None) -> datetime | None:
    """`--at` as an aware time.

    A bare time is this machine's local time, which is the clock the person
    typing it reads; the gateway compares it with its own clock in UTC.
    """
    if not at:
        return None
    try:
        when = datetime.fromisoformat(at)
    except ValueError:
        console.print(f"[bold red]--at is not a time:[/] {at} [dim](try 2026-12-13T07:30)[/]")
        raise typer.Exit(1) from None
    return when if when.tzinfo else when.astimezone()


def _enqueue_run(
    cfg: Settings, run_dir: Path, *, approved: bool, pin: datetime | None = None
) -> None:
    """Hand a finished run to the gateway and start its cooldown.

    The unattended counterpart to `_publish_run`. The gateway publishes it on
    the next due slot, so the laptop is only needed for the render.

    **The cooldown starts here, not at publish.** `_publish_run` could mark the
    repo because it was standing there when the media id appeared; nothing on
    this machine is standing there when a queued post goes out days later.
    Queueing a repo is committing it, so that is the moment, and `--unmark`
    undoes it if the post is cancelled. This is the one place where posting and
    the cooldown deliberately came apart.
    """
    if not run_dir.is_dir():
        console.print(f"[bold red]No such build dir:[/] {run_dir}")
        raise typer.Exit(1)

    video_path = run_dir / "out.mp4"
    if not video_path.exists():
        console.print(f"[bold red]No video in {run_dir}[/] [dim](expected out.mp4)[/]")
        raise typer.Exit(1)

    if not cfg.gateway_url or not cfg.gateway_token:
        console.print(
            "[bold red]No gateway configured.[/]\n"
            "[dim]Set GATEWAY_URL and GATEWAY_TOKEN, or use --post to publish from here.[/]"
        )
        raise typer.Exit(1)

    # Same guard as --publish, for the same reason: unattended is exactly where
    # posting the same Reel twice goes unnoticed.
    receipt_path = run_dir / "published.json"
    if receipt_path.exists():
        prior = json.loads(receipt_path.read_text())
        console.print(
            f"[yellow]Already published[/] on {prior.get('published_at', '?')}. "
            f"[dim]Delete {receipt_path} to queue it anyway.[/]"
        )
        return

    queue_receipt = run_dir / "queued.json"
    if queue_receipt.exists():
        prior = json.loads(queue_receipt.read_text())
        console.print(
            f"[yellow]Already queued[/] as #{prior.get('id')} on "
            f"{prior.get('queued_at', '?')}.\n"
            f"[dim]Cancel it in the admin UI, or delete {queue_receipt} to queue it again.[/]"
        )
        return

    repo_path = run_dir / "repo.json"
    repo = RepoCandidate.model_validate_json(repo_path.read_text()) if repo_path.exists() else None
    caption_path = run_dir / "caption.txt"
    caption = caption_path.read_text().strip() if caption_path.exists() else ""

    with console.status("Uploading the video..."):
        video_url = gateway.upload_media(video_path, run_dir.name, cfg)
    if not video_url:
        console.print("[bold red]Upload failed[/] [dim](is the gateway reachable?)[/]")
        raise typer.Exit(1)

    with console.status("Uploading the cover..."):
        cover_url = gateway.upload_media(run_dir / "cover.png", run_dir.name, cfg)

    # Read from the folder rather than recomputed, because this can run days
    # after the render and `--recover` runs later still.
    recipe = results_mod.read_recipe(run_dir)
    # The hook goes with it, so the feedback loop reads the opening that was on
    # this video rather than looking one up in a build folder that may belong to
    # a different render on a different machine.
    hook_path = run_dir / "script.json"
    hook = (
        VideoScript.model_validate_json(hook_path.read_text()).hook
        if hook_path.exists()
        else ""
    )

    keyword = gateway.keyword_for(repo.full_name, cfg) if repo else cfg.gateway_keyword
    # **Instagram is a destination, not the one that has to work.** It was
    # unconditional here while one account existed and it was the only place
    # that account posted. A second account reaches YouTube first, because a
    # channel is one OAuth trip and an Instagram token is a Meta app, so
    # requiring the Reel row would strand a finished video over a destination
    # that is not registered yet. The other three legs have always been written
    # this way; this makes the first one match them.
    result = None
    if cfg.ig_user_id:
        result = gateway.enqueue(
            video_url.rsplit("/", 1)[-1],
            repo.url if repo else "",
            cfg,
            caption=caption,
            keyword=keyword,
            cover_name=cover_url.rsplit("/", 1)[-1] if cover_url else None,
            repo_full_name=repo.full_name if repo else None,
            approved=approved,
            recipe=recipe,
            hook=hook,
            trial=cfg.ig_trial,
            slot_override=pin,
        )
        if result is None:
            console.print(
                "[bold red]The gateway would not take it.[/] "
                "[dim]Nothing was queued and no cooldown was started.[/]"
            )
            raise typer.Exit(1)
    else:
        console.print(
            "[yellow]No IG_USER_ID for this account, so no Reel row.[/] "
            "[dim]Queueing whichever destinations are configured.[/]"
        )

    youtube_result = _enqueue_youtube(
        cfg,
        run_dir,
        video_name=video_url.rsplit("/", 1)[-1],
        link=repo.url if repo else "",
        caption=caption,
        cover_name=cover_url.rsplit("/", 1)[-1] if cover_url else None,
        repo_full_name=repo.full_name if repo else None,
        approved=approved,
        recipe=recipe,
        hook=hook,
        pin=pin,
    )

    tiktok_result = _enqueue_tiktok(
        cfg,
        run_dir,
        video_name=video_url.rsplit("/", 1)[-1],
        link=repo.url if repo else "",
        caption=caption,
        cover_name=cover_url.rsplit("/", 1)[-1] if cover_url else None,
        repo_full_name=repo.full_name if repo else None,
        approved=approved,
        recipe=recipe,
        hook=hook,
        pin=pin,
    )

    facebook_result = _enqueue_facebook(
        cfg,
        run_dir,
        video_name=video_url.rsplit("/", 1)[-1],
        link=repo.url if repo else "",
        caption=caption,
        cover_name=cover_url.rsplit("/", 1)[-1] if cover_url else None,
        repo_full_name=repo.full_name if repo else None,
        approved=approved,
        recipe=recipe,
        hook=hook,
        pin=pin,
    )

    # One row is enough to call this queued; none is a failure, and it is a
    # failure that has to be seen here rather than as a silent no-op, since
    # every leg above shrugs on its own.
    if not any((result, youtube_result, tiktok_result, facebook_result)):
        console.print(
            "[bold red]No destination took it.[/] "
            "[dim]Nothing was queued and no cooldown was started.[/]"
        )
        raise typer.Exit(1)

    queue_receipt.write_text(
        json.dumps(
            {
                "id": result.get("id") if result else None,
                "state": result.get("state") if result else None,
                "youtube_id": youtube_result.get("id") if youtube_result else None,
                "tiktok_id": tiktok_result.get("id") if tiktok_result else None,
                "facebook_id": facebook_result.get("id") if facebook_result else None,
                "queued_at": datetime.now(UTC).isoformat(),
                "repo": repo.full_name if repo else None,
            },
            indent=2,
        )
        + "\n"
    )

    if result:
        console.print(
            f"[bold green]Queued[/] as #{result.get('id')} [dim]({result.get('detail')})[/]"
        )
    if not approved:
        console.print("[dim]Approve it in the admin UI, or re-run with --approve.[/]")

    if repo:
        scraper.mark_featured(cfg, repo.full_name)
        console.print(
            f"[dim]{repo.full_name} is on cooldown for {cfg.repo_cooldown_days} days. "
            f"Cancelling the post means running --unmark {repo.full_name}.[/]"
        )
    elif (run_dir / "subject.json").exists():
        # An episode's cooldown lives only on the gateway: there is no local
        # store for people, and the table is what `subjects.covered_keys` reads.
        subject = SubjectCandidate.model_validate_json((run_dir / "subject.json").read_text())
        if gateway.record_covered(cfg, subject.key, source="episode"):
            console.print(
                f"[dim]{subject.name} is on cooldown for {cfg.subject_cooldown_days} days. "
                f"Cancelling the post means running --unmark {subject.key}.[/]"
            )
        else:
            console.print(
                f"[yellow]{subject.name} was queued but not put on cooldown[/] "
                "[dim](the gateway did not take it, so the next episode may pick them again)[/]"
            )
    else:
        console.print(
            "[yellow]No repo.json in this run, so no cooldown was started.[/] "
            "[dim]Run --posted <owner/repo> by hand.[/]"
        )


def _enqueue_youtube(
    cfg: Settings,
    run_dir: Path,
    *,
    video_name: str,
    link: str,
    caption: str,
    cover_name: str | None = None,
    repo_full_name: str | None,
    approved: bool,
    recipe: str = "",
    hook: str = "",
    pin: datetime | None = None,
) -> dict | None:
    """Queue the same render on the YouTube channel, if one is configured.

    **The same file every other destination gets.** It used to be a second
    render, `out-no-cta.mp4`, that stopped before the ask, because "follow"
    points a YouTube viewer at a button that surface calls subscribing. That
    was dropped on 2026-08-28: one video goes to all four, the ask included.
    The wording is still wrong on this surface and is accepted for now, which
    is a decision about the ending of the video rather than about the fan-out,
    and it is meant to be settled once the queue standing behind it has drained.

    `/api/media` names files by their own digest, so four rows pointing at one
    MP4 is one upload.

    **Best effort, and loudly so.** The Reel is the primary surface and its row
    is already committed by the time this runs, so a YouTube failure must not
    fail the command or strand the Instagram post. But a channel that quietly
    stops receiving videos looks exactly like a channel nobody is posting to,
    which is why this says what went wrong rather than returning None in
    silence.
    """
    if not cfg.youtube_channel_id:
        return None

    script_path = run_dir / "script.json"
    if not script_path.exists():
        console.print(
            "[yellow]No script.json, so no YouTube title.[/] "
            "[dim]The Reel is queued; the Short is not.[/]"
        )
        return None
    title = VideoScript.model_validate_json(script_path.read_text()).hook
    title = gateway.youtube_title(title, repo_full_name)

    result = gateway.enqueue(
        video_name,
        link,
        cfg,
        caption=gateway.youtube_description(caption, link),
        # The same still the Reel row got, uploaded once and named by its own
        # digest, so this costs no second upload. Neither platform fetches it:
        # YouTube takes pushed bytes and TikTok pulls the video itself. It is
        # the panel that reads it, where a row without one is a black player
        # and looks like a video that failed to render.
        cover_name=cover_name,
        repo_full_name=repo_full_name,
        approved=approved,
        account=cfg.youtube_channel_id,
        title=title,
        recipe=recipe,
        hook=hook,
        slot_override=pin,
    )
    if result is None:
        console.print(
            "[yellow]The gateway would not take the YouTube row.[/] "
            "[dim]The Reel is queued and the cooldown has started, so re-running "
            "--enqueue will not retry it. Queue it by hand in the admin UI.[/]"
        )
        return None

    console.print(
        f"[bold green]Queued on YouTube[/] as #{result.get('id')} "
        f"[dim]({result.get('detail')})[/]"
    )
    return result


def _enqueue_tiktok(
    cfg: Settings,
    run_dir: Path,
    *,
    video_name: str,
    link: str,
    caption: str,
    cover_name: str | None = None,
    repo_full_name: str | None,
    approved: bool,
    recipe: str = "",
    hook: str = "",
    pin: datetime | None = None,
) -> dict | None:
    """Queue the same render on TikTok, if an open id is configured.

    **TikTok gets `out.mp4`, the same file every other destination gets.**
    That is now true of all four rather than of three, so it costs no argument
    here: TikTok is a feed like Instagram's, the word is the same word, and the
    ask is the account's current call to action there too. `/api/media` has
    already stored that file by digest and will not store it twice.

    **Best effort, and loudly so**, exactly like the YouTube fan-out. The Reel
    is the primary surface and its row is committed by the time this runs, so a
    TikTok failure must not fail the command or strand the Instagram post. But a
    destination that quietly stops receiving videos looks exactly like one
    nobody is posting to.
    """
    if not cfg.tiktok_open_id:
        return None

    script_path = run_dir / "script.json"
    title = (
        VideoScript.model_validate_json(script_path.read_text()).hook
        if script_path.exists()
        else ""
    )

    result = gateway.enqueue(
        video_name,
        link,
        cfg,
        caption=gateway.tiktok_title(caption, link),
        # See the YouTube row above: one upload, three rows, and the panel is
        # what reads it.
        cover_name=cover_name,
        repo_full_name=repo_full_name,
        approved=approved,
        account=cfg.tiktok_open_id,
        # TikTok has one caption field, so the queue's `title` is not a second
        # place for copy. It carries the hook so the Queue page can show it,
        # which is the one review this account has, and the publisher reads
        # `title` first and falls back to `caption`.
        title=title,
        recipe=recipe,
        hook=hook,
        slot_override=pin,
    )
    if result is None:
        console.print(
            "[yellow]The gateway would not take the TikTok row.[/] "
            "[dim]The Reel is queued and the cooldown has started, so re-running "
            "--enqueue will not retry it. Queue it by hand in the admin UI.[/]"
        )
        return None

    console.print(
        f"[bold green]Queued on TikTok[/] as #{result.get('id')} "
        f"[dim]({result.get('detail')})[/]"
    )
    return result


def _enqueue_facebook(
    cfg: Settings,
    run_dir: Path,
    *,
    video_name: str,
    link: str,
    caption: str,
    cover_name: str | None = None,
    repo_full_name: str | None,
    approved: bool,
    recipe: str = "",
    hook: str = "",
    pin: datetime | None = None,
) -> dict | None:
    """Queue the same render on a Facebook Page, if one is configured.

    **Facebook gets `out.mp4` and the Instagram caption unchanged**, and that
    is a decision rather than whichever variable was nearest. Every destination
    now takes the same MP4; the copy is what still differs, and YouTube gets a
    rewritten description because a follow ask reads wrong on a surface that
    calls it subscribing, while TikTok folds the same ask into its own single
    field. A Page has followers, the word is the same word, and the caption is
    already written for a Meta feed, so this is the one destination where the
    Instagram copy ports verbatim and no third shape is needed.

    That is also why there is no `facebook_description` in `pipeline/gateway.py`
    next to the other two. A function that returns its argument is a place for
    the two to drift apart later for no reason.

    **Best effort, and loudly so**, exactly like the other two fan-outs. The
    Reel is the primary surface and its row is committed by the time this runs,
    so a Facebook failure must not fail the command or strand the Instagram
    post. But a destination that quietly stops receiving videos looks exactly
    like one nobody is posting to.
    """
    if not cfg.facebook_page_id:
        return None

    result = gateway.enqueue(
        video_name,
        link,
        cfg,
        caption=caption,
        # The same still every other row got, uploaded once and named by its
        # own digest, so this costs no second upload. Meta fetches the video
        # itself on this path and never reads the cover; it is the panel that
        # does, where a row without one is a black player and looks like a
        # video that failed to render.
        cover_name=cover_name,
        repo_full_name=repo_full_name,
        approved=approved,
        account=cfg.facebook_page_id,
        recipe=recipe,
        hook=hook,
        slot_override=pin,
    )
    if result is None:
        console.print(
            "[yellow]The gateway would not take the Facebook row.[/] "
            "[dim]The Reel is queued and the cooldown has started, so re-running "
            "--enqueue will not retry it. Queue it by hand in the admin UI.[/]"
        )
        return None

    console.print(
        f"[bold green]Queued on Facebook[/] as #{result.get('id')} "
        f"[dim]({result.get('detail')})[/]"
    )
    return result


def _apply_brand(
    cfg: Settings, *, batch: int | None, max_queue: int | None
) -> tuple[int | None, int | None]:
    """Read this brand's settings off the gateway before any per brand work.

    Skipped when the account has no `BRAND=` or no gateway is configured, so a
    host that has not been set up for this behaves exactly as before.

    **A failed read refuses the run.** No row, an unreachable gateway and a
    malformed answer all mean the same thing here: this identity's numbers are
    not known, and rendering on defaults is how a second identity would
    quietly take the first one's end card, voice knobs and ceiling.

    `.env` wins for any field it sets, and a flag wins over the brand. Only
    `max_queue` is filled from the brand when no flag gave one. `batch` is
    never filled here: its absence is what makes a run a single run rather
    than a batch, and the loop that runs every brand reads it itself.
    """
    from config import apply_brand_settings

    if not cfg.brand or not (cfg.gateway_url and cfg.gateway_token):
        return batch, max_queue
    row = gateway.fetch_brand_settings(cfg)
    if row is None:
        console.print(
            f"[bold red]Setup problem[/]\nNo settings for brand {cfg.brand} could be read "
            "from the gateway, so this run would render on defaults. Seed them with\n"
            f"  python main.py --account {cfg.account} --brand-settings push\n"
            "or check that the gateway is reachable."
        )
        raise typer.Exit(1)
    settings = row["settings"]
    applied = apply_brand_settings(cfg, settings)
    if max_queue is None and isinstance(settings.get("max_queue"), int):
        max_queue = settings["max_queue"]
        applied.append("max_queue")
    log.info(
        "Brand %s settings v%s applied: %s", cfg.brand, row.get("version"),
        ", ".join(applied) or "nothing the .env or flags had not already set",
    )
    return batch, max_queue


def _brand_settings(
    cfg: Settings,
    action: str,
    *,
    batch: int | None,
    max_queue: int | None,
    pipeline: str | None,
) -> None:
    """Show or seed this brand's settings on the gateway.

    `push` builds the row from what this account states rather than from
    defaults: every allowlisted field its `.env` sets explicitly, plus
    `--pipeline`, `--batch` and `--max-queue` when given, on top of whatever
    the row already holds. It reads the current version first and writes
    pinned to it, so a push can never silently overwrite an edit made
    somewhere else since.

    `--pipeline` is a flag rather than a `PIPELINE=` line in the account's
    `.env`, because seeding a brand should not need an edit under `accounts/`.
    """
    from config import BRAND_SETTING_FIELDS

    if not cfg.brand:
        console.print(
            "[bold red]Setup problem[/]\nThis account has no BRAND= in its .env, and brand "
            "settings are keyed on it."
        )
        raise typer.Exit(1)

    current = gateway.fetch_brand_settings(cfg)
    if action == "show":
        if current is None:
            console.print(f"[yellow]No settings on the gateway for {cfg.brand}[/] "
                          "[dim](or the gateway could not be reached)[/]")
            raise typer.Exit(1)
        console.print_json(data=current)
        return
    if action != "push":
        console.print(f"[bold red]--brand-settings takes show or push, not {action!r}[/]")
        raise typer.Exit(2)

    settings: dict = dict(current["settings"]) if current else {}
    for field in BRAND_SETTING_FIELDS:
        if field in cfg.model_fields_set:
            settings[field] = getattr(cfg, field)
    if pipeline:
        settings["pipeline"] = pipeline
    if batch is not None:
        settings["batch"] = batch
    if max_queue is not None:
        settings["max_queue"] = max_queue

    try:
        written = gateway.put_brand_settings(
            cfg, settings, if_version=current["version"] if current else 0
        )
    except RuntimeError as exc:
        console.print(f"[bold red]Not written[/]\n{exc}")
        raise typer.Exit(1) from exc
    console.print(f"[bold green]{cfg.brand} settings at version {written['version']}[/]")
    console.print_json(data=written["settings"])


def _covered_push(cfg: Settings) -> None:
    """Copy this account's `used_repos.json` onto the gateway's cooldown table.

    One-shot, for the render host whose store holds `--posted` repos the
    gateway never saw. The gateway keeps the newest date for anything it
    already covers, so running this twice, or after the queue already
    backfilled a repo, changes nothing that matters.
    """
    if not cfg.brand:
        console.print("[bold red]Setup problem[/]\nThis account has no BRAND= in its .env.")
        raise typer.Exit(1)
    entries = scraper.covered_repos(cfg)
    failed = [
        repo
        for repo, day in entries
        if not gateway.record_covered(
            cfg, f"repo:{repo}", committed_at=f"{day}T00:00:00+00:00", source="import"
        )
    ]
    console.print(
        f"[bold]{len(entries) - len(failed)} of {len(entries)}[/] repos from "
        f"{cfg.used_repos_path.name} recorded on the gateway for {cfg.brand}"
    )
    if failed:
        console.print(f"[yellow]Not recorded:[/] {', '.join(failed)}")
        raise typer.Exit(1)


def _new_account(name: str) -> None:
    """Create an empty profile, and say what is left to do by hand.

    No `--yes`: it makes four directories and a file of comments and cannot
    lose anything.

    What it deliberately does not do is fill anything in. Every line of the
    template is commented out, because a profile with a blank `IG_USER_ID`
    looks configured and fails at the first publish, where one with nothing set
    fails at `require_instagram` and says what is missing.
    """
    home, made = migrate.create(name)
    if made:
        console.print(f"[bold green]Created accounts/{name}/[/]")
        for path in made:
            console.print(f"  [green]+[/] {path.relative_to(ROOT)}")
    else:
        console.print(f"[yellow]accounts/{name}/ already exists.[/] [dim]Nothing changed.[/]")

    console.print(
        f"\n[dim]Left to do by hand, because none of it can be guessed:\n"
        f"  - fill in accounts/{name}/.env\n"
        f"  - record accounts/{name}/ref/voice.wav, 25 seconds, from\n"
        f"    tools/chatterbox/ref/RECORD-THIS.txt. Sharing account 1's voice is\n"
        f"    the strongest link there is between two accounts meant to look\n"
        f"    unrelated.\n"
        f"  - put the avatar at accounts/{name}/brand/avatar.png\n"
        f"  - add a section for it to PROFILE.md, copying the template at the\n"
        f"    bottom and overriding only what differs.\n"
        f"Then: python main.py --account {name} --candidates[/]"
    )


def _finish(run_dir: Path | None) -> None:
    if run_dir:
        console.print(f"\n[dim]Artifacts in {run_dir}[/]")


if __name__ == "__main__":
    app()
