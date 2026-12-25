"""Step 2 -- turn a repository into a 30-45s script.

This shells out to the Claude Code CLI in headless mode rather than calling the
paid Anthropic API. Claude Code authenticates with the existing subscription,
so there is no ANTHROPIC_API_KEY anywhere in this project.

    claude -p "<prompt>" --json-schema '<schema>' --output-format json

The response envelope carries a top-level `structured_output` key that is
already parsed into an object, alongside `is_error` / `subtype` / usage stats.

Two things to know before editing this file:

  * Never add --bare. Its own help text says auth becomes *strictly*
    ANTHROPIC_API_KEY or apiKeyHelper, with OAuth never read. It would
    silently reintroduce the paid-API dependency we are avoiding.

  * Each invocation loads Claude Code's full harness (~35k cached prompt
    tokens), so this makes exactly ONE call per run and asks for the whole
    script at once. Do not split this into a call per scene.
"""

from __future__ import annotations

import inspect
import json
import logging
import time
from typing import Any

from pydantic import ValidationError

from config import Settings
from pipeline import claude as claude_cli
from pipeline import results
from pipeline.models import RepoCandidate, VideoScript
from pipeline.results import PROMPT_BEST, PastPost

log = logging.getLogger(__name__)

# One generation plus two corrections. Past that the model is not going to get
# there and the run should fail loudly rather than keep spending.
_MAX_SCRIPT_ATTEMPTS = 3
# The CLI dying is usually the network rather than the request. Retried with a
# short backoff, because the alternative is what happened on 2026-08-01: a
# dropped connection five minutes into the daily run threw the whole thing
# away, and the day produced no video at all.
_MAX_CLI_ATTEMPTS = 3
_CLI_BACKOFF_S = 20


class ScriptGenerationError(RuntimeError):
    """Claude Code failed to produce a usable script."""


class TransientScriptError(ScriptGenerationError):
    """The CLI failed in a way that another attempt might survive.

    A non-zero exit is nearly always the connection rather than the prompt: a
    bad prompt comes back as a valid envelope carrying a bad answer, which the
    validator handles separately. So this is retried and a validation failure
    is not.
    """


SYSTEM_PROMPT = """\
You write scripts for short-form vertical videos aimed at working software \
engineers, IT consultants, and AI practitioners. Your audience is technical: \
they can read code, they know what an API is, and they resent being talked \
down to.

But technical is not the same as already familiar. Assume the viewer has never \
heard of this specific project, does not work in its ecosystem, and does not \
know its jargon. A backend engineer scrolling past a frontend tool should still \
understand what it is for. So: expand every acronym and term of art the first \
time you use it, in the sentence itself rather than as an aside. Never put an \
unexplained acronym in the hook. Write so that someone outside the niche \
follows it and someone inside it does not feel patronised. Those are the same \
script when you lead with the problem instead of the vocabulary.

Rules you never break:
- No hype words: "game-changer", "revolutionary", "insane", "mind-blowing", \
"you won't believe". No emoji. No hashtags in the spoken script.
- Lead with what the thing actually does, not with how excited you are.
- Be concrete and specific. "Cuts cold-start from 900ms to 40ms" beats \
"incredibly fast".
- Assume the viewer is scrolling. The first line has to earn the second.
- Never invent facts, benchmarks, version numbers, or quotes. If you are not \
certain of a number, leave it out entirely.

Energy is not the same as hype, and this is the distinction that matters most.
Hype is empty adjectives. Energy is pace and momentum, and it comes from
sentence construction:

- Keep sentences SHORT. Average under twelve words. A three-word sentence is a
  weapon -- use a few.
- Vary the length hard. Long, then short. That contrast is what creates punch;
  a run of same-length sentences flattens into drone no matter who reads it.
- Open on a verb or a concrete noun. Never "This is a tool that..." or
  "The project aims to...". Cut every throat-clearing phrase.
- Active voice, strong verbs. "It replaces pip" not "pip can be replaced by it".
- Address the viewer as "you" where it fits naturally.
- No subordinate-clause pile-ups. One idea per sentence.

A useful test: read it aloud at speed. If you run out of breath or lose the
thread mid-sentence, it is too long for short-form.
"""


def _results_block(past: list[PastPost]) -> str:
    """The account's own hooks and what they scored, for the prompt.

    Two decisions in here are load bearing and easy to undo by accident.

    **The benchmark is stated next to the list, and the verdict on the list is
    derived from it.** When this was written every published hook skipped
    between 64 and 80 percent against a 30 to 40 percent average for the format,
    so the best line in the block was still a bad one, and saying so stopped the
    model copying the least bad of seven failures. By 53 posts the best had
    reached 45.8 percent, which is near the benchmark rather than far below it,
    and the sentence had quietly become an instruction to ignore the account's
    own best work. So the verdict now switches on the actual best score instead
    of being written down. Do not hardcode it again.

    **It asks for a shape that is not in the list**, rather than naming the
    shape it should use. Five of the first seven opened "Your coding agent" and
    then a complaint, which is what a rule like "open on the problem" produces
    when it is read as a template. Handing over a new template would buy the
    same thing again in a different costume.

    That held while the evidence was one outlier in seven posts. At 53 posts it
    stopped holding: skip rate and views correlate at -0.70, the ten hooks under
    60 percent skip took a median 813 views against 133 for the twenty-one over
    70, and the ten share a describable property. So `SYSTEM_PROMPT` now names
    it, under "Name something the viewer already runs". This block still refuses
    to hand over a template, because the failure it was written against is real
    and asking the model to beat the list is what keeps the shapes moving. The
    rule in the prompt is about what the hook is *about*; this block is about
    what it must not *look* like. Keep them doing those two different jobs.
    """
    if not past:
        return ""
    lines = "\n".join(f"  {p.line}" for p in past)
    # The top of the list only, because the bottom is there as the bad example.
    best = min(p.skip_rate for p in past[:PROMPT_BEST])
    # Whether the top of the list is worth learning from is a fact about the
    # numbers, so it is derived rather than written down. The prose used to say
    # "read the whole list as underperforming", which was true when every hook
    # sat between 64 and 80 percent and false by the time the best reached 45.8.
    # Left hardcoded it would eventually tell the model to disregard its own
    # best work, which is the opposite of what this block is for.
    verdict = (
        "The top of this list is at or near that benchmark, so treat the best "
        "lines as evidence of what works here and the worst as evidence of what "
        "does not."
        if best <= 50
        else "Read the whole list as underperforming rather than reading the top "
        "of it as something to copy."
    )
    return f"""
## What this account's own videos did

Each line is one video: its views, the share of viewers who scrolled past inside
the first three seconds (lower is better), the average time watched, how many
viewers per thousand saved it, how many per thousand sent it to somebody, and
its hook. The furthest travelled come first and the ones that went nowhere last.

{lines}

Educational videos in this format average 30 to 40 percent skip. {verdict}

**Read all of them, and do not optimise the skip rate alone.** The videos that
passed 500 views lost fewer people in the opening, held them longer, and were
saved and sent more. A hook that wins three seconds and loses the next twenty
went nowhere, and so did a good script nobody stayed to hear.

**Sends are where this account is weakest**, about 5 per thousand against 30
saves. People keep these videos and do not pass them on. A video gets sent when
the viewer thinks of one particular person while watching it: the colleague who
still pays for this, the friend with that graphics card, the team that had this
outage. Find that person in the repository and write to what they would say.

Two things to take from the list. Do not write a variation on any shape above: a
viewer meets these in sequence and a repeated formula is visible by the third
one. And look at what separates the better numbers from the worse, then beat
both.
"""


def _media_block(clip: str, pictures: list[dict[str, str]], clip_words: str = "") -> str:
    """What the pipeline can show of this project, so the script asks for it.

    The script used to ask for a demo blind: 109 of 334 READMEs held one and
    27 of 220 videos showed it. `clip` is "opens", "later" for one that starts
    too empty to open on, or "" for none.
    """
    if clip == "opens":
        lines = [
            "**The project's own clip was found, and it opens the video under the hook.**",
            "Give the beat that first says the project's name a `screenshot` cue. It shows",
            "the project page, so the viewer sees what the tool does and then where to get",
            "it. Say the name in the second or third beat. The beat right after the opening",
            "is never a `demo`. One later `demo` cue carries the clip on, for the sentence",
            "that says how it is used.",
            "The hook is read over this clip, so it must not name a product, a game or a",
            "case the clip does not show.",
        ]
    elif clip:
        lines = [
            "The project has a clip of its own. Use one `demo` cue, early, for the sentence",
            "that says what the tool does.",
        ]
    else:
        lines = ["The README has no clip that can be shown, so do not use a `demo` cue."]
    if clip and clip_words:
        lines.append(f"The README describes the clip as: {clip_words}")
    if pictures:
        lines += [
            "",
            "These are the README's own pictures. When one shows the product, use a `screen`",
            "cue with its exact file name in `picture`. You know only the name and the text",
            "beside it, so do not describe what else is in it.",
            "",
            *(f"- {p['name']}" + (f" ({p['alt']})" if p["alt"] else "") for p in pictures),
        ]
    else:
        lines += ["", "The README has no pictures for a `screen` cue, so do not use one."]
    return "\n## What can be shown\n" + "\n".join(lines) + "\n"


def _build_prompt(
    repo: RepoCandidate,
    cfg: Settings,
    past: list[PastPost] | None = None,
    *,
    clip: str = "",
    pictures: list[dict[str, str]] | None = None,
    clip_words: str = "",
) -> str:
    facts = [
        f"Repository: {repo.full_name}",
        f"URL: {repo.url}",
        f"Description: {repo.description or '(none provided)'}",
        f"Stars: {repo.stars:,}",
        f"Primary language: {repo.language or 'unknown'}",
        f"License: {repo.license_spdx or 'unknown'}",
    ]
    if repo.velocity_is_measured and repo.stars_gained_today:
        facts.append(f"Stars gained in the last day: ~{repo.stars_gained_today:,}")
    if repo.topics:
        facts.append(f"Topics: {', '.join(repo.topics[:12])}")
    if repo.hn_points:
        facts.append(f"On Hacker News right now with {repo.hn_points} points ({repo.hn_url})")

    research_note = (
        "Before writing, use web search to check what this project actually does, "
        "what problem it solves, and how it compares to the obvious alternative. "
        "Do not rely on the README alone -- READMEs oversell. If your research "
        "contradicts the README, trust your research.\n"
        if cfg.claude_research
        else "Work only from the facts and README below.\n"
    )

    return f"""{research_note}
Write a script for a {cfg.max_script_words}-words-or-fewer vertical video about \
this trending repository.
{_results_block(past or [])}
## Facts
{chr(10).join(facts)}

## README (may be truncated)
{repo.readme or '(no README available)'}
{_media_block(clip, pictures or [], clip_words) if cfg.reel_format == "ad" else ""}
## What to produce

hook
    The text overlay for the first 3 seconds. Under {cfg.max_hook_chars} \
characters -- this is validated, and a longer hook fails the run. It must make
    a specific claim or pose a real question -- not "This tool is amazing". No
    trailing period.

    It must be understandable to someone who has never heard of this project or
    its ecosystem. No unexplained acronyms or terms of art. "92k stars for a
    rewrite of YAGNI" fails, because a viewer who does not know the acronym is
    told nothing at all.

    **Apply this test before you settle on it: would the hook still be true if
    it were about a different project in the same category?** If yes, rewrite
    it. "Your coding agent builds the wrong thing, fast" is true of every
    coding agent ever shipped, so it tells the viewer nothing about this one
    and it is the same sentence they scrolled past yesterday. "744 billion
    parameters on a 25 gigabyte machine" can only be about one project.

    That is the difference between a hook and a category complaint, and it is
    the single thing most worth getting right: the first three seconds decide
    whether the video is watched at all, and nothing later recovers a viewer
    who has already gone.

    Lead with the most specific true thing you found. A number, a command, a
    named behaviour, a constraint. If your research turned up nothing specific
    enough to survive the test above, that is a finding about the project
    rather than a licence to write a general hook.

    **Say what the viewer gets, and why this project is the one that gets it
    for them.** Two short sentences, or a question and its answer. The first
    half is about the viewer's own work, so a developer reads it as being about
    them. The second half is what only this project does, which is what keeps
    it from being a slogan, and it is the half the test above applies to.

      Trust your agent's results. A different model checks them
      Feeding PDFs to your AI? Know what this does to them
      Make your coding agent plan before it writes a line

    This replaced "name something the viewer already runs, and say what changed
    about it" on 2026-09-26, as a deliberate experiment: the account has not
    broken out, and that rule had been tried. Where the project IS something
    the viewer already depends on, recognition still buys the first half
    second, so say its name: "TensorFlow is removing the part that runs on
    phones" kept 49 percent of viewers past three seconds against a median of
    27. Recognition on its own does not do it, though. "Claude, Codex and
    Copilot in one VS Code sidebar" named three things the viewer knows and
    lost 80 percent of them, because nothing in it was about what the viewer
    would get.

    **When the project replaces or changes something on the viewer's own
    computer or phone, name that thing and give the one real figure that shows
    the difference**, such as its size, its memory, its speed or its price
    before and after. This is the shape of the most watched post here. Only a
    figure the project or your research states, never one you worked out or
    guessed, and when it is the project's own benchmark the voiceover says so.
    With no such figure, name the thing and what the viewer can now do with it.

    Also return `hook_emphasis`: one to three words of the hook, the ones that
    carry the payoff, which are set in the accent colour.

    No colons and no hyphens or dashes anywhere in the hook. This is validated
    and a violation fails the run. Rewrite around them: "92k stars" not
    "92k-star", "seven words" not "seven-word", and split a colon into two
    sentences or drop it. Hyphenated compounds almost always have a plain
    equivalent that reads better on screen.

spoken_script
    The voiceover, UNDER {cfg.max_script_words} WORDS. This is a hard limit: it
    becomes roughly 25 to 32 seconds of audio in this voice, and going over
    means the video runs long. Structure it as: the problem the viewer has ->
    **what changes for them if they use this** -> one concrete detail a
    developer would care about -> what to do next. Write for the ear. No
    semicolons, no parentheses, and expand symbols ("about 20 percent", not
    "~20%").

    **Say what it does for the viewer's own work, and say it in the first
    third.** This is the beat the script used to leave implied, and it is the
    difference between a video somebody watches and a video somebody keeps.

    Nobody saves a description of a repository. They save the
    thing they expect to need on Tuesday.

    **Say who it is for as a situation and not as a job title.** "Anyone on your
    team who still reboots into Windows for one app" makes the viewer think of a
    name, and that is the person they send it to. "Developers and data
    scientists" makes them think of nobody. Do not ask them to share it.

    So name the change to their week. Not "it caches embeddings" but "you stop
    paying to re-embed the same corpus every deploy". Not "it has a CLI" but
    "you can run it in CI without a browser". Concrete, first person to their
    situation, and early enough that a viewer deciding at second five has
    already heard it.

    **Do not turn this into a benefit claim.** "This will make you a better
    engineer", "a must have for every developer", "level up your workflow" are
    the register this account exists against, and the same rule that bans hype
    vocabulary bans them. The test is whether the sentence names a specific
    thing that is true of this project and would stop being true of a
    competitor. If it survives being said about any tool in the category, it is
    a slogan and not a payoff. The whole video is one honest sentence about a
    real repository; this is the sentence that says who it is honest *for*.

    **Never restate the hook.** The hook is already on screen, read in under a
    second, and the viewer is still there because of it. Saying it again in the
    first spoken sentence spends the three seconds that decide whether they stay
    on an idea they already have. The first line must move to the NEXT beat: the
    consequence, the cost, the number. If the hook is "Your agent codes before
    it understands you", open on "Twenty minutes later you delete all of it",
    not on "Your coding agent starts writing before it understands the ask".

    Open on the PROBLEM, not on the project, and make it THIS project's
    problem rather than the category's. The same test as the hook applies: a
    frustration that every tool in this space claims to solve is not a reason
    to keep watching, because the viewer has heard it. Name the specific
    version of it that this project exists for. The first two sentences must
    describe a frustration the viewer has actually felt, in plain language,
    before the project is named. "Your coding agent builds a custom date picker
    when the browser already has one" earns attention. "Ponytail is a skill
    that applies a decision ladder" does not, because nobody cares what a thing
    is until they know why it exists.

    Then answer, in this order and explicitly: what does it change, why would I
    use it, and who is it for. A viewer should be able to say "I would use this
    when X" after watching. Naming a feature is not the same as explaining what
    it solves.

    Do not assume familiarity with the project's ecosystem or vocabulary. If a
    term like YAGNI, RAG or MCP is load bearing, say what it means in the same
    breath ("the rule that you should not build what you do not yet need")
    rather than using it bare.

    No colons and no hyphens or dashes anywhere in the spoken script either.
    This is validated and a violation fails the run. They are invisible to a
    listener, and the captions burned onto the video are generated from this
    text, so a hyphen that helps nobody aloud still clutters the screen.

    This is read aloud by a synthetic voice, which flattens whatever prosody
    your punctuation implies. It cannot rescue a limp sentence, so the momentum
    has to be built into the words. Apply the energy rules above hard here --
    short sentences, varied length, verb-first openings. If two consecutive
    sentences have a similar shape, rewrite one.

{_cues_block(cfg)}caption_text
    The Instagram caption: two or three sentences, then 5-8 relevant hashtags.

    **The first line must open on a concrete fact, never a definition.** Only
    the first line shows before the "more" tap, so "X is a tool that does Y"
    spends it telling the reader nothing they cannot see from the video. Lead
    with the number, the command, or the specific behaviour, and let the
    definition follow in the second sentence.

      no    Ponytail is a rules file that makes your coding agent stop.
      no    Grok Build is SpaceXAI's terminal coding agent.
      yes   Colibri keeps about ten gigabytes of a 744 gigabyte index on disk.
      yes   /grill-me interviews you before your agent writes a line.

    The first two are real captions from this account that reached about 150
    accounts each. The third is a real one that reached 1173.
"""


def _cues_block(cfg: Settings) -> str:
    """The visual_cues section of the prompt, for the reel format in use."""
    return _AD_CUES if cfg.reel_format == "ad" else _classic_cues()


def _classic_cues() -> str:
    """The cue menu for `REEL_FORMAT=classic`, unchanged from before the ad format."""
    return """visual_cues
    5 to 8 ordered beats describing what is on screen. Each cue's
    spoken_excerpt must be the portion of spoken_script playing during that
    beat -- concatenated in order they should reconstruct the whole script,
    because the renderer uses them to allocate screen time. Available kinds:

      repo_card  title=repo name, subtitle=one-line description
      code       code=a SHORT snippet (max 12 lines, max 60 chars per line --
                 it must be legible on a phone), code_language=the language
      terminal   code=the tool being run, code_language="bash"
      stat       stat_value=a short number/figure, stat_label=what it measures
      bullets    bullets=2 to 4 lines, each 6 words or fewer
      diagram    diagram_nodes=2 to 5 named steps of this project's own
                 pipeline, in order, each under 28 characters. Opt in: ask for
                 it only when the README documents a real flow worth drawing.
                 Every node must be a component THIS project names. Generic
                 boxes are rejected by the parser and fail the run, because
                 "Input, Tool, Output" is a slide with arrows on it and would
                 be true of every project in the category. If there is no
                 documented pipeline, use code or terminal instead. That is
                 the expected answer most of the time.

    **Every word of spoken_script is burned onto the video as captions**, synced
    to the voice, along the bottom of the frame. The viewer is already reading
    what they are hearing. So any `title`, `bullets` or `stat_label` that
    restates the narration puts the same words on screen twice, and the screen
    is the scarcest thing in the video.

    Cue text must add something the sentence being spoken does not:

      say "slash grill me interviews you first"   show the command itself
      say "it drags on interface work"            show a labelled bullet, "interface work"
      say "small markdown files"                  show the file tree, or a snippet
      say "built for solo devs"                   show nothing, or the repo card

    `title` is a label, not a sentence, and it is optional. Two or three words
    naming what the viewer is looking at. Leave it out rather than paraphrase
    the voiceover into it. `bullets` are keywords and fragments, never the
    script's own sentences rewritten.

    When a beat has nothing to show that the words do not already carry, prefer
    `code`, `terminal` or `repo_card`, which show a thing rather than describe
    one.

    **Use `bullets` and `stat` sparingly: at most two of either across the
    whole script, and never two of them in a row.** A title over three bullets
    on a dark background, and a giant number with a small label under it, are
    the two most recognisable motifs in automated short form video, and this
    audience has seen a thousand of them. They are cheap for a generator to
    produce, which is exactly why every generator produces them.

    Be honest about the evidence here, because it is not a retention finding.
    Across 55 posts whose scene composition could be joined to their numbers,
    the share of `bullets` and `stat` cues had no relationship to views
    (Spearman +0.00) and if anything a slightly positive one to watch time. So
    this rule is not claiming those cues lose viewers. It is a positioning
    rule: they are what makes a video read as machine made to somebody who
    stops watching the moment they decide it is. Do not reinstate them as a
    default on the grounds that the numbers do not forbid it -- the numbers were
    checked, and they are silent rather than supportive.

    Keep each spoken_excerpt to about 15 words. A cue's screen time comes from
    how long its excerpt takes to say, so a 40 word excerpt becomes a ten second
    static hold, and a static hold is where a viewer scrolls. More cues with
    shorter excerpts is the same script with more cuts in it.

    Use at least one `code` or `terminal` cue -- this audience wants to see the
    actual interface. Only cite a `stat` you are confident is real.

    **Show the install or entry command where there is a real one**, in a
    `terminal` or `code` cue, and let the voiceover name it in passing rather
    than dictating it. A viewer who can see the exact line has a reason to save
    the video and send it to somebody, and saves and shares are what decide
    whether the next one reaches anybody.

    This rule used to be its exact opposite: no install command anywhere, so
    that the DM had something to trade for a comment. Across the first 53 posts
    that trade drew two comments and retained no followers, while the videos
    reached a median of 153 accounts. Withholding the one line a developer would
    have screenshotted, to protect an offer that is a public URL anybody can
    search in less time than it takes to comment, is a bad trade in both
    directions. Do not reinstate it without numbers saying so.

"""


# The cue menu for the ad format. Each device is a component in video/src/ad/
# and a validator in `VideoScript._check_ad_cues`; the limits quoted here are
# the ones those validators enforce.
_AD_CUES = """visual_cues
    5 to 8 ordered beats, one device each. Each cue's spoken_excerpt must be
    the portion of spoken_script playing during that beat, and concatenated in
    order they must reconstruct the whole script, because screen time comes
    from them. Keep each to one or two sentences, about 15 words.

    The video opens under the hook, on the project's own clip when it has a
    good one and on its README hero when it has not. The pipeline adds that,
    and the FIRST cue plays under it: its device is never drawn, so make it a
    repo_card whose spoken_excerpt is the opening line of the script, and keep
    that line short. After it, every beat is one of these devices. Together
    they are meant to look like a considered product film about this repository
    rather than a slide deck, so for each beat pick the device that SHOWS what
    its sentence says:

      statement  title = one short line, at most 32 characters, set huge on
                 paper with a hard cut. For the sentence that lands a point on
                 its own ("Nobody checked", "That is MarkItDown"). At most twice.
      poster     bullets = 2 to 4 single words, at most 11 characters each,
                 stacked huge. Each lands when the voice says it, so take them
                 from the spoken_excerpt, in spoken order. For a list the voice
                 names: roles, formats, stages.
      verdict    items = 2 or 3 of {label, note, ok}. A check (ok true) or a
                 cross (ok false) is drawn on each as it is said. For "X works,
                 Y does not".
      compare    items = 2 to 4 rows of {label, note, ok}, with ok true on the
                 row that wins. For an honest comparison with a named
                 alternative, including one where the alternative wins.
      bars       items = 2 to 4 of {label, note, value}, drawn to scale. note
                 is the figure as the viewer should read it ("about 10x",
                 "2,577 lines"); value is the number, in the same unit across
                 the items. Real numbers only.
      command    code = the one command a viewer would type, one line, at most
                 60 characters. items = up to 3 facts of {label, note} shown
                 under it ("Model", "none").
      files      items = 2 to 4 of {label, note}: a path or file name, and what
                 is in it. Dropped in as index cards. For what the tool writes.
                 It does poorly here, so only when no other device fits.
      readme     readme_text = a short phrase copied exactly from the README's
                 text: one list item, one line of a code block, or a sentence.
                 The pipeline captures the block that holds it and lights its
                 lines as the voice names them. Use it where the README itself
                 says the thing best: its list of supported inputs, its
                 commands. At most once.
      stat       stat_value and stat_label: one real figure, set large and thin.
      diff       code = 2 to 8 lines, each starting with "-" (removed), "+"
                 (added) or a space (unchanged), at most 44 characters. For
                 "today you write this, with the tool you write that". Show
                 only an API or config the README documents. It does poorly
                 here, so only when no other device fits.
      meter      items = exactly 1 of {label, note, value, max}: one real ratio
                 on a rail, value read against max in the same unit ("8.5
                 percent of the tokens", "175 of 1000 MB"). For one claim
                 with its scale, where bars would need a second value.
      stars      no fields. The project's real star count over the nights
                 this account has tracked it, drawn from the pipeline's own
                 snapshots. For a sentence about how fast it is growing right
                 now. At most once.
      demo       no fields. The README's own demo GIF or video, playing in a
                 window. For the sentence that says what it looks like in use.
                 "What can be shown" says whether there is one. At most once.
      screen     picture = the file name of one of the README's own pictures,
                 from the list in "What can be shown", set large. For the
                 sentence that says what the viewer will have on their screen.
                 At most once.
      screenshot no fields. The project page as GitHub shows it. For the beat
                 that names the project, when the video opened on its clip.
      hud        items = 2 to 4 of {label, note}: short readouts ("Runtime",
                 "single binary") in a bracketed frame over the README hero.
                 For the facts that describe the project at a glance.
      glass      items = 2 or 3 of {label, note}: frosted cards over the
                 blurred README hero, each landing as it is said. For two or
                 three parallel features.

    code, terminal, bullets, diagram and repo_card are still accepted and drawn
    in the same style, but prefer the devices above.

    Use at least three different devices, never the same device twice in a
    row, and at least one of command, readme, demo or screen, so a
    developer sees the real interface. Prefer a device that shows a real number
    (bars, compare, meter, stars) wherever the research found one.

    Every cue may carry `emphasis`: one to three words from its spoken_excerpt
    to light in the accent colour as the voice reaches them. The words that
    carry the point, not the filler.

    Illustrations are allowed. An item may show what the tool would report in a
    representative case, such as which model fills which role, as long as it is
    consistent with what the README and your research say the tool does. Never
    invent a number: every value, figure and count must be real.

    Every word of spoken_script is burned onto the video as captions, synced to
    the voice. Device text should add what the sentence does not say: the exact
    command, the file names, the figures, the verdict. Never the sentence again.

"""


def prompt_source() -> str:
    """Every piece of prompt text this module can send, as source text.

    `results.recipe` fingerprints a run so that "did the hook change work" has
    an answer, and the digest half of that fingerprint is there to cover what
    git cannot see: an uncommitted edit mid-session, and a checkout where
    `git rev-parse` finds nothing at all. It hashed `SYSTEM_PROMPT` alone,
    which is the smaller half. The research rule, the hook specification, the
    caption rules and the benchmark the results block argues from all live in
    the two functions below, and none of it moved the digest, so two runs with
    different hook rules and the same dirty tree were reported as comparable.

    The source rather than the rendered text, deliberately. `_results_block`
    renders this account's own numbers, which change every night without any
    rule changing, and a fingerprint that moved on its inputs would put every
    run in a cohort of one. The source is the rule; the numbers are the data.

    **Anything added to this module that reaches the model belongs in this
    list.** The repair prompt inside `write_script` deliberately does not: it
    fires only after a validator rejection and asks for a minimal fix to an
    answer the rules above already produced, so folding it in would move the
    digest on an edit to a logging line.
    """
    parts = [SYSTEM_PROMPT]
    parts.append(_AD_CUES)
    for fn in (_results_block, _media_block, _build_prompt, _classic_cues):
        try:
            parts.append(inspect.getsource(fn))
        except (OSError, TypeError):
            # No source on disk, which a checkout always has and a frozen
            # build does not. Say so in the digest rather than quietly
            # narrowing what it covers, so the run is marked incomparable
            # instead of being compared against runs that were fingerprinted
            # properly.
            log.warning("No source for %s; the recipe cannot cover it.", fn.__name__)
            parts.append(f"<unavailable:{fn.__name__}>")
    return "\n".join(parts)


def _run_claude(prompt: str, schema: dict[str, Any], cfg: Settings) -> dict[str, Any]:
    """The shared runner, with this module's own errors on the way out.

    The invocation moved to `pipeline/claude.py` when subject discovery became
    its second caller. The exception types stay here, because everything that
    catches them is talking about a script rather than about a CLI.
    """
    try:
        return claude_cli.run(prompt, schema, cfg, system=SYSTEM_PROMPT)
    except claude_cli.ClaudeAuthError:
        raise
    except claude_cli.TransientClaudeError as exc:
        raise TransientScriptError(str(exc)) from exc
    except claude_cli.ClaudeError as exc:
        raise ScriptGenerationError(str(exc)) from exc


def _run_claude_with_retry(
    prompt: str, schema: dict[str, Any], cfg: Settings
) -> dict[str, Any]:
    """`_run_claude`, but a dropped connection does not cost the day.

    Separate from the validation retry below on purpose. That one hands the
    model its own rejected answer and asks for a fix; this one simply tries the
    same call again, because there is nothing to correct.
    """
    for attempt in range(1, _MAX_CLI_ATTEMPTS + 1):
        try:
            return _run_claude(prompt, schema, cfg)
        except TransientScriptError as exc:
            if attempt == _MAX_CLI_ATTEMPTS:
                raise
            log.warning(
                "Claude Code failed (attempt %d/%d), retrying in %ds: %s",
                attempt, _MAX_CLI_ATTEMPTS, _CLI_BACKOFF_S, str(exc).splitlines()[0],
            )
            time.sleep(_CLI_BACKOFF_S)
    raise AssertionError("unreachable")  # pragma: no cover


def web_search_count(envelope: dict[str, Any]) -> int:
    """How many web searches the run actually made.

    Read from `modelUsage`, not from `usage.server_tool_use`. A web search is
    carried out by a cheaper model on the run's behalf, so the count is
    attributed to that model rather than to the one writing the script, and the
    top level `server_tool_use.web_search_requests` sits at 0 no matter how
    much research happened.

    This matters because the count is the only evidence that
    `CLAUDE_RESEARCH=true` bought anything, and both CLAUDE.md and PROFILE.md
    point at it as the way to audit exactly that. Reading the wrong field made
    every run since the first look like it had researched nothing.
    """
    return sum(
        model.get("webSearchRequests", 0)
        for model in (envelope.get("modelUsage") or {}).values()
        if isinstance(model, dict)
    )


def write_script(
    repo: RepoCandidate,
    cfg: Settings,
    *,
    clip: str = "",
    pictures: list[dict[str, str]] | None = None,
    clip_words: str = "",
) -> tuple[VideoScript, dict[str, Any]]:
    """Generate the script. Returns (script, raw_envelope) so callers can
    persist the envelope for auditing -- it carries the web-search count and
    cost, which is how you verify research actually happened."""
    # Generated from the model so the prompt contract and parser cannot drift.
    schema = VideoScript.model_json_schema()
    # What the last few videos scored. Best effort by design: a gateway that is
    # down costs this run its hindsight, which is what every run before had.
    past = results.prompt_posts(cfg)
    if past:
        log.info(
            "Carrying %d past results into the prompt, %d to %d views",
            len(past), past[0].views, past[-1].views,
        )
    first = prompt = _build_prompt(
        repo, cfg, past, clip=clip, pictures=pictures, clip_words=clip_words
    )

    # The constraints the model most often trips on -- hook length, and the ban
    # on colons and dashes -- are pydantic validators, which JSON Schema cannot
    # express, so the CLI cannot enforce them for us. Handing the failure back
    # and asking for a fix costs one extra call; failing the run throws away the
    # whole generation over a hyphen.
    envelope: dict[str, Any] = {}
    script: VideoScript | None = None
    for attempt in range(_MAX_SCRIPT_ATTEMPTS):
        envelope = _run_claude_with_retry(prompt, schema, cfg)

        payload = envelope.get("structured_output")
        if payload is None:
            raise ScriptGenerationError(
                "Claude Code returned no structured_output. This usually means the "
                "installed CLI predates --json-schema support; check `claude --version`."
            )

        try:
            script = VideoScript.model_validate(payload)
            break
        except ValidationError as exc:
            if attempt == _MAX_SCRIPT_ATTEMPTS - 1:
                raise ScriptGenerationError(
                    f"Script still invalid after {_MAX_SCRIPT_ATTEMPTS} attempts: {exc}"
                ) from exc
            log.warning(
                "Script failed validation (attempt %d/%d), asking for a fix: %s",
                attempt + 1, _MAX_SCRIPT_ATTEMPTS,
                "; ".join(e["msg"] for e in exc.errors()),
            )
            prompt = (
                f"{first}\n\n"
                f"## Your previous answer was rejected\n\n"
                f"{json.dumps(payload, indent=2)}\n\n"
                f"It failed validation:\n\n"
                + "\n".join(
                    f"- {'.'.join(str(p) for p in e['loc'])}: {e['msg']}"
                    for e in exc.errors()
                )
                + "\n\nProduce a corrected version. Fix only what was rejected; "
                "keep everything else as close to the original as you can."
            )

    assert script is not None  # loop either breaks with a script or raises

    if script.word_count > cfg.max_script_words:
        # Worth surfacing but not worth failing over -- the TTS step reports
        # real duration anyway, and a slight overrun is usually fine.
        log.warning(
            "Script is %d words (budget %d); the video may run long.",
            script.word_count, cfg.max_script_words,
        )

    searches = web_search_count(envelope)
    log.info(
        "Script ready: %d words, %d cues, %d web searches, $%.4f",
        script.word_count, len(script.visual_cues), searches,
        envelope.get("total_cost_usd", 0.0),
    )
    return script, envelope
