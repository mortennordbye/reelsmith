# reelsmith

Automated short videos about trending dev and AI tooling, published to
Instagram, YouTube, TikTok and Facebook. Python orchestration, Remotion rendering, plus a
self-hosted gateway holding the queue that publishes them. See `README.md` for
architecture and `gateway/README.md` for the service.

**If `PROFILE.md` exists, read it before writing anything a viewer will see.**
It is gitignored and therefore absent from a fresh clone. It holds the account
identity and the editorial register every script, caption and DM has to match.
Without it you can still work on the code, but do not write copy.

**If `IDEAS.md` exists, read it before proposing a change to the video.** It is
gitignored, so a fresh clone does not have it. It ranks what to try next and,
more usefully, records what was already rejected and why, argued from the
account's own view counts and skip rates. Three separate proposals here have
been for things the pipeline already had. The panel that maintains it is
`.claude/skills/reel-council`.

**If `HANDOVER.md` exists, read it before doing anything else.** It means a
session ended mid-thread, and it records uncommitted work and open decisions
that are not visible from the code. Delete it once its open items are resolved.

The audience is working software engineers. They can read code, and they have
seen a thousand generated videos. Most of what follows exists because some
detail gives generated content away, and once a viewer clocks one tell they stop
watching and start pattern matching.

## Text

The editorial rules live in `PROFILE.md`. Two of them are enforced in code, so
they are stated here as well, because otherwise the validator looks like a bug:

- **No colons and no dashes of any kind** in `hook` or `spoken_script`. A
  validator in `pipeline/models.py` rejects every dash variant including en
  dash, em dash and non-breaking hyphen. It rejects rather than strips, because
  deleting a hyphen turns "seven-word" into "sevenword". The rejection goes back
  to Claude with the specific error and up to two corrections are allowed before
  the run fails (`_MAX_SCRIPT_ATTEMPTS` in `pipeline/scriptwriter.py`).
  `gateway/copy.py` applies the same check to the DM templates.
- **No hype vocabulary and no emoji.** Enforced in the prompt rather than the
  parser, so it needs review rather than trusting a green test.

Write "92k stars" rather than "92k-star", and split a colon into two sentences.
`SYSTEM_PROMPT` in `pipeline/scriptwriter.py` is the full contract.

## Voice

`TTS_BACKEND=chatterbox`, a cloned voice. Which voice and why is in
`PROFILE.md`; the reference recording is gitignored and a fresh checkout has
neither it nor the venv, so re-record from
`tools/chatterbox/ref/RECORD-THIS.txt` or set `TTS_BACKEND=kokoro`.

Engine is Chatterbox, picked over F5-TTS and XTTS-v2 on licence: MIT for both
code and weights, where F5-TTS ships CC-BY-NC weights and XTTS-v2 is
non-commercial CPML. It clones zero-shot, so the whole input is one 25 second
recording.

Three things about it are load bearing:

- **It runs in a subprocess, not this interpreter.** Chatterbox wants torch,
  transformers and `setuptools<81`; the pipeline venv is Python 3.14 on numpy
  2.5 with a setuptools that dropped `pkg_resources`. Merging them means
  downgrading a working pipeline to suit a voice. `pipeline/tts.py` shells out
  to `tools/chatterbox/.venv` and they talk over JSON, the same trade as
  shelling out to the Claude CLI. The failure this avoids is silent:
  `perth/__init__.py` swallows the `pkg_resources` ImportError and leaves
  `PerthImplicitWatermarker` as None, so the only symptom is `TypeError:
  'NoneType' object is not callable` at model load.
- **Output is normalised to -3 dBFS in the worker.** Chatterbox renders hot and
  routinely clips past 1.0 where Kokoro sits at 0.63. Without it the voiceover
  distorts and jumps in loudness whenever the backend changes.
- **`exaggeration` and `cfg_weight` were picked by ear** from a four-preset
  sweep. They interact. Re-audition with `clone.py --sweep` rather than
  guessing.

Kokoro (`am_michael`) remains the fallback and is what shipped before this.

**The torch device is chosen by platform, not pinned.** `mps` on Darwin and
`cpu` everywhere else, in `config.py`. The wrong one does not degrade, it
fails: asking for `mps` on Linux raises `Storage device not recognized: mps` at
model load, three stages into a run that has already paid for a script.
Measured at about 35 seconds of compute per 25 seconds of audio on `mps`, and
about ten minutes for the same clip on six CPU cores, which is the single
slowest thing about rendering off a Mac.

## Visuals

No grid background. No particle fields. No circuit lines. The faint tech-grid
overlay appears in every AI explainer template, so it reads as "template" before
the viewer processes a word. `Background.tsx` uses a soft light wash, a vignette
and film grain instead; the grain matters because it breaks up the
mathematically flat gradients that make CG backgrounds look synthetic.

PNG frames, not JPEG. Remotion's JPEG default compresses every frame before
H.264 sees it, so you encode artifacts on top of artifacts, which shows as mush
around glyph edges on syntax-highlighted text.

Palette is GitHub-dark-adjacent on purpose (`video/src/theme.ts`). This audience
stares at that exact colour scheme all day, so it reads as native rather than as
"a video about code".

Ligatures are off in `CodeBlock.tsx`. JetBrains Mono fuses operators into single
glyphs, which is pleasant in an editor and wrong on screen: `<!--` rendered as
an arrow and `-->` as a long dash, so an HTML comment stopped looking like one.
The viewer has about two seconds to recognise a snippet and it has to match what
they would type. Anything else that renders code needs the same treatment
(`fontVariantLigatures: "none"` plus `fontFeatureSettings: '"liga" 0, "calt" 0'`).

### The ad format, which is what the nightly makes since 2026-09-26

`REEL_FORMAT=ad` is the default and `REEL_FORMAT=classic` is everything below
this section. It was chosen by Morten after three hand built prototypes, on the
explicit grounds that the account has not broken out and `PROFILE.md` and
`IDEAS.md` are hypotheses to test rather than rules. It deliberately uses
several things `IDEAS.md` lists as saturated (per word caption colour, counting
figures, a typing command). Measure it with `--cohorts recipe`, where
`reel_format` is part of the fingerprint, before arguing either way.

The shape: the README hero under the hook, then one **device** per beat of the
script, chosen by the scriptwriter from a fixed menu (`statement`, `poster`,
`verdict`, `compare`, `bars`, `command`, `files`, `readme`, and since
2026-10-09 `diff`, `meter`, `stars`, `demo`, `hud` and `glass`, plus the
classic kinds drawn in the same style), then an end card with the repo's numbers and
the brand's `endcard_handle`. `video/src/ad/AdReel.tsx` draws it;
`VideoScript._check_ad_cues` refuses a cue that would not fit a phone; the menu
is `_AD_CUES` in `pipeline/scriptwriter.py`.

Five things about it are load bearing:

- **It runs armed, so it fails safe rather than loud.** An `AdReel` render that
  fails falls back to the classic `Reel` from the same audio, captions and
  timings (`spec.to_classic`), and a readme cue whose README block cannot be
  found shows the hero instead. Neither costs the night.
- **The first beat plays under the hook, and the intro ends where the second
  beat is spoken.** A fixed four second intro ended mid sentence, and the
  minimum scene length then pushed every later scene back in turn: in the first
  render every device was a second and a half behind the words it illustrates,
  which in a format built on devices landing on their words is the whole look
  broken. `AD_INTRO_MIN_SECONDS` and `AD_INTRO_MAX_SECONDS` bound it.
- **A readme cue captures one README block at 3x, not the whole page.**
  `screenshot.capture_sections` finds the smallest block holding the quoted
  text and records each line's box, which is what lets the scene light the line
  the voice is on. The whole README at 4x was 2632 by 12544 pixels decoded on
  every frame; a block is a few hundred kilobytes. Cached in the run folder as
  `readme-sections.json`.
- **The info scenes are set like print.** Flat ground, hairline rules, light
  and regular weights, colour only as small marks, values that roll in place.
  Glass cards, glow, pills and outlined giant numerals were tried in the
  prototypes and read as generated at a glance. Do not add them back.
- **Illustrations are allowed, invented numbers are not.** A verdict or a
  compare may show a representative case the README describes; every figure
  must be real. That is the trade Morten chose for an unreviewed format.

**`stars` and `demo` draw data the pipeline fetches, never the model**
(`pipeline/extras.py`), and each degrades to a plain star count or the README
hero when the data is missing. Two things about them are not obvious:

- **GitHub no longer lists stargazers.** The REST list answers 404 with any
  token and GraphQL reports a total of zero (checked 2026-10-09), so the
  star-history.com sampling trick is gone. The curve is this account's own
  nightly snapshots from `star_history.json`, which only covers the nights the
  repo was a candidate.
- **A README video is a `user-attachments` link that 404s outside a browser.**
  The README rendered through the API carries the same asset as a signed
  `private-user-images` URL, which is what gets downloaded. When the host has
  no system ffmpeg, Remotion's bundled one converts it; it needs its own
  directory on the loader path and has no `fps` filter.

**The project's own clip opens the video when it has one, since 2026-12-25**,
and the project page follows on the beat that first names the tool
(`_page_beat` in `pipeline/spec.py`). The clip rides on the opening
`screenshot` scene as `demo`, so the cover, the hook and the classic fallback
still read that scene's page image. It is fetched before the script is written,
because the script is told whether there is one, and which README pictures a
`screen` cue may name. Two things about the fetch are not obvious: a `.webp` is
a clip or a still and only its header says which, and ffmpeg cannot decode a
moving one, so Pillow does; and `start` skips a blank or title-only beginning,
since the clip now holds the second that decides.

Two things the first real render (antirez/ds4) got wrong, both fixed and both
easy to reintroduce: **the ask always splits the timeline in this format**,
because the end card starts there, and a last beat under the minimum scene
length had cost the video its end card; and **a statement whose title is not
the sentence being spoken lands on a stagger and keeps its caption**, where it
had held a blank sheet of paper for two seconds waiting for words the voice
said late or never.

**In the classic format the shot is the README, full bleed and scrolling.** It was a browser card
floating in the middle of the frame, which left roughly a third of a 9:16 frame
empty above and below it. That was not a composition choice, it is what a 16:10
screenshot leaves behind when it is dropped into a vertical frame, and in a
format where the frame is the entire product it was a third of the product spent
on nothing. `capture_repo` now takes two images in one visit: the hero, capped
at `HERO_MAX_HEIGHT`, which is what `cover.png` is built from, and the whole
README at `PAGE_MAX_HEIGHT`, which `ReadmePage.tsx` scrolls.

Three things about it are load bearing:

- **The motion is the page moving, not an effect applied to a still.** Motion
  graphics are cheap to automate, which is why every generated channel has them
  and why they read as generated. A page scrolling is the artifact doing the
  only thing a page does. Do not "improve" this by adding easing, parallax or a
  push-in on top of it.
- **`pageAspect` is carried, never measured.** The renderer needs the image's
  aspect to know how far it may scroll, and measuring an image inside a frame
  render is how one frame ends up different from its neighbour for no visible
  reason. `spec.py` refuses a page with no aspect rather than guessing, so it is
  both fields or neither.
- **The scroll is bounded by speed as well as by the page**, at 96px a second.
  Proportional scrolling would make a long README scroll faster in a short
  scene, which is backwards: how fast a page can be read does not depend on how
  much of it there is.

Two things it deliberately did not change. **The cover still uses the hero**,
because a still that scrolls is a still and the cover rule below is written
about the hero; `Cover.tsx` does not pass a page and that is the reason. And
**the framed `BrowserFrame` is still the fallback**, for a README too short to
scroll, a capture that failed, and any spec written before `pageSrc` existed.

**Nothing that has to be recognised may sit above `safeTop`.** It is the
counterpart to `captionBand` and it existed as a bare `paddingTop: 300` in
`SceneRenderer` for as long as every scene was a card floating in the middle of
the frame. A full-bleed shot has no padding to hide behind: the browser chrome
sat at y=0 and read as a window sliced off by the top of the screen, which is a
rendering fault rather than a design. Instagram puts the back arrow and account
name there, TikTok its Following tabs, and a notched phone loses more again.
The window is inset below it with its top two corners rounded, which is what
makes the inset read as deliberate.

**The bottom dims to 0.93 rather than painting out.** Solid background below the
caption left a dead band between the last readable line and the words, which is
the same wasted frame the full-bleed shot exists to recover, moved to the other
end.

**Every run stages into `video/public/staged/<account>/<slug>/`**, since
2026-09-12, and deletes that directory once its covers exist. Remotion symlinks
`video/public` into its bundle rather than copying it, so the old rule, where a
run pruned every other slug's files on its way in, deleted files out from under
a render already in flight in another process. The prune now removes only run
directories and old flat files that are a day old (`STAGING_TTL_S`), which is
far past any render. `staged/` is a directory of its own so the prune never has
to guess whether a directory somebody made by hand is a run.
`STAGED_ASSET_RE` and `PROTECTED_PREFIXES` survive only for the flat
`<slug>-voice.wav` files the layout before this left at the root; `repo-page.png`
is named there because the slug pattern is greedy over hyphens.

## Cover stills

**The cover is the README hero. Nothing may cover it.** That screenshot is the
best-looking thing the maintainer designed and it is what makes the post look
like a real project rather than a generated card. Text goes in the empty band
below the browser frame, never centred over the hero. Centring was tried and it
buried the one element the cover exists to show.

Every run writes three files beyond `out.mp4`:

| File | What it is |
|---|---|
| `cover.png` | README hero, hook set below the frame. The one to upload. |
| `cover-clean.png` | README hero alone, no text, to design over by hand. |
| `caption.txt` | The post description, because the clipboard does not survive. |

`video/src/Cover.tsx` is the composition, registered in `Root.tsx` next to
`Reel` and rendered with `remotion still` from `renderer.render_covers`. It
reuses `SceneRenderer` and `theme.ts`, so a cover can never drift from the video
it fronts.

Two constraints that are easy to break:

- **Never render the cover at frame 0.** Scenes animate in from their own frame
  0, so a single-frame composition captures the hero at zero opacity and you get
  an empty background. The composition keeps the opening scene's real duration
  and the renderer asks for `COVER_FRAME` (90), past the entrance spring and
  inside the 7 second hold.
- **Instagram crops covers to a centred 4:5** (1080x1350, y 285 to 1635 in a
  1080x1920 frame) for the profile grid. Text must finish above 1635.

Cover rendering is best effort. It logs and returns what it managed, because a
failed still must never fail a run that already produced a video.

## Publishing

`publisher.publish_reel` uploads to Instagram directly: a resumable container,
the MP4 as raw bytes to `rupload.facebook.com`, a poll while Meta transcodes,
then `media_publish`. No object storage and no App Review, both of which this
repo spent a while believing were required. Setup is
`docs/instagram-api-setup.md`.

Four things here are load bearing:

- **Committing to a post is what starts a cooldown.** Not rendering, not
  uploading, not a failed publish. There are exactly two places that call
  `mark_featured`: `_publish_run`, at the moment a media id exists, and
  `_enqueue_run`, at the moment a video is handed to the gateway's schedule.
  The second exists because nothing on this machine is present when a queued
  post goes out days later, and queueing a repo is committing it. `--unmark`
  undoes it if the post is cancelled.
- **`published.json` is a duplicate guard, not a log.** `--publish` refuses a
  folder that already has one. Unattended is exactly where posting the same
  Reel twice goes unnoticed, and the receipt is cheaper than noticing.
  `queued.json` is the same guard for `--enqueue`, and both are checked by
  both, so a run cannot be published one way and queued the other.
- **The publish path raises where the cover path logs.** A half-finished
  upload is worth stopping on. That is the opposite of `render_covers` and
  `copy_to_clipboard`, and the difference is deliberate.
- **The token is in `data/ig_token.json`, refreshed by the `--snapshot` job.**
  Long-lived tokens last 60 days, are refreshed rather than reissued, and an
  expired one cannot be refreshed at all. That makes a job whose stated purpose
  is star velocity also the thing keeping posting alive, so do not "simplify"
  the refresh out of it without moving it somewhere that runs as often.

  **That is true on the laptop and a silent no-op on the render host**, which is
  the machine `--snapshot` actually runs on nightly. The render host has no
  `ig_token.json` and no `IG_ACCESS_TOKEN`, because it enqueues rather than
  publishes, so `refresh_token_if_due` cannot load a token and returns `None`
  rather than failing, and the caller swallows the error besides. Nothing
  anywhere refreshes the laptop's token automatically; the gateway refreshes its
  own separately, which is why posting has never noticed. So `main.py
  --refresh-token` on the laptop is a manual job with a 60 day clock on it, and
  the only thing that will remind you is reading the expiry out of
  `accounts/<name>/data/ig_token.json`. Checked 2026-08-27: last refreshed
  2026-07-31, expires 2026-09-29.

`--cover-url` is the seam for a hosted cover. Meta cURLs that URL, so it cannot
be a local path. Without it the thumbnail comes from `thumb_offset` at
`COVER_FRAME`, which is the same moment `cover.png` renders, so the fallback
loses the hook band and nothing else.

Before you change publishing, destinations, accounts, consent, the public pages or the nightly run, read `docs/publishing.md`.

## The gateway

`gateway/` is a separate FastAPI service, not a pipeline stage. It turns
"comment SEND and I will DM you the link" into something that happens, and it
holds the scheduled queue that publishes a batch of Reels over the following
days. It imports nothing from `pipeline/` or `config.py`, which is what keeps
its container image free of the models and the voice. Its own README carries
the three Meta rules it exists to obey.

**Nothing advertises the keyword any more, so the DM half is dormant.** The
video, the end card and the caption asked for a comment for the first 53 posts
and drew two, both from people who unfollowed once the link arrived. It could
not have gone otherwise: what the DM trades is a public GitHub URL, findable
faster than a comment can be typed, and gating that behind a follow selects
exactly the follower who leaves with it. All three channels now ask for a
follow instead (`SPOKEN_CTA` and `CAPTION_CTA` in `pipeline/gateway.py`).

The mechanic is left wired rather than deleted: `keyword_for` still runs,
`register_post` still arms the poller, and the comment and DM paths are
untouched. Nobody can guess an unadvertised keyword, so treat it as off. Putting
it back is a change to those two constants and the end card, and it should take
numbers beating a follow ask, not a hunch.

Two things about the queue are load bearing and easy to undo by accident:

- **Media retention is keyed on the queue, not on age.** `_prune_media` sweeps
  by mtime, and a post scheduled eight days out is older than the TTL by the
  time its turn comes. `db.live_media_names` is the exemption list, and without
  it the back of a ten post queue is deleted before it publishes and fails with
  a 404 from Meta's fetcher a week after the upload that caused it.
- **The slot jitter is derived from the slot id and the local date, never
  rolled.** A random offset is re-rolled on every restart, which lets one
  evening's slot fire twice. This is also why the config sync keeps the id of
  an unchanged slot rather than recreating the row.
- **Keep gateway deploys out of the slot windows.** Since 2026-09-10 there are
  two: every brand fires at 08:10 Europe/Oslo and `thenightlybuild` again at
  12:10, each with fifteen minutes of jitter either side, so 07:50 to 08:30
  and 11:50 to 12:30 Oslo. The render host's own windows, 01:50 to 03:15 and
  04:55 to 05:30, matter too, since a rollout there fails the batch's gateway
  writes. It was one window from 2026-08-27, when every platform moved to
  08:10. A rollout landing
  inside it restarts the pod mid publish, and the claim the row is holding is
  deliberately never swept back automatically, because Meta may already have
  accepted the post. The result is a row stuck in `claimed` with no failure,
  which `CLAIM_STALE_AFTER` makes visible after an hour but nothing undoes for
  you.

Before you change per brand state on the gateway or the admin panel, read `docs/gateway.md`.

## Alerting

Before you change gateway metrics, failure paths or alert rules, read `docs/alerting.md`.

## The cooldown list, on both sides

`accounts/<name>/data/used_repos.json` is what discovery reads, and it is one
JSON file on one laptop, outside git and outside every backup here. It is per
account because a 30 day cooldown is a fact about one audience, and a second
account pointed at the same file inherits every repo the first ever covered. `GET /api/covered` hands the
same list back from the gateway, whose volume gets `VACUUM INTO` every six
hours. `_sync_covered` in `pipeline/scraper.py` folds it in before the first
Search call, so a repo recovered this way costs no query slot and no README
fetch on its way to being dropped.

- **It merges, it never replaces.** `main.py --posted` marks a repo the account
  published by hand and the gateway is never told, which is how
  `DietrichGebert/ponytail` got into the local store. Replacing would un-cover
  exactly the posts that exist nowhere else. The newest date wins on a
  conflict, because the cooldown counts from the last time the audience saw the
  repo. The earliest won until 2026-12-25, and a second cooldown never started:
  the sync put the first date back. Trial reposts are left out of the list.
- **Committed, not published.** `db.covered_repos` cannot reuse
  `published_media`, which filters to `state = published` and would omit every
  post still in the line. The cooldown starts at enqueue, so a draft counts as
  much as a Reel from three weeks ago. `cancelled` is the one state left out,
  since cancelling is the moment `--unmark` is meant to run.
- Failure is an empty dict, like the results loop. A gateway that is down, or
  one older than this endpoint, leaves discovery behaving exactly as before.

Before you change discovery depth or the rendered list, read `docs/cooldown.md`.

## The feedback loop

Before you change the results join, the scriptwriter's results block, `--backfill` or the recipe fingerprint, read `docs/feedback-loop.md`.

## Dependencies

Upkeep is meant to cost no attention. `.github/dependabot.yml` watches all five
ecosystems: the pipeline's pins, the gateway's pins, `video/`, the workflows,
and the base image. Patch and minor updates are grouped into one PR per
ecosystem per week; `dependabot-automerge.yml` turns on auto-merge for every
update, majors too. The required checks are the gate.

- **Dependabot does not do routine Python updates, and must not be given
  them back.** Both `requirements.txt` files are `uv pip compile` output, where
  a pin can exist only because another package demands exactly it. Dependabot
  edits one line and never re-solves, so it offered pydantic-core 2.47.0
  against a pydantic pinning `==2.46.4`, and rfc3986 2.0.0 against a csvw
  pinning `<2`. Both were unsatisfiable and neither was an upgrade that
  existed. `open-pull-requests-limit: 0` on the two pip entries turns off
  routine PRs while keeping security ones, and
  `recompile-python-deps.yml` re-solves the whole set weekly instead.
- **That workflow dispatches `ci.yml` at its own PR on purpose.** A PR opened
  with `GITHUB_TOKEN` does not trigger workflows, so the required checks would
  never appear and the PR would sit blocked forever. `workflow_dispatch` is the
  documented exception the token may still trigger, and its check runs attach
  to the head commit, which is what the ruleset reads. Setting a
  `DEPS_PR_TOKEN` secret makes the dispatch redundant rather than wrong.
- **The ruleset is the safety, not the workflow.** Auto-merge only asks GitHub
  to merge *when the required checks pass*. `main` requires the CI check, and
  removing that requirement would turn every one of these into an instant
  unverified merge. The two are a pair, so do not simplify one without the
  other.
- **Both `FROM` lines are pinned by tag and digest**, and the docker ecosystem
  is what keeps the digest current. A digest pin with nothing updating it
  freezes the image on a base that has since been patched, which is worse than
  not pinning at all.
- **`gateway/requirements.in` is the intent, `gateway/requirements.txt` is the
  compiled pin set** and the only thing the Dockerfile installs. Edit the `.in`
  and recompile; editing the `.txt` by hand is undone by the next run.
- **TypeScript is capped below 7 on purpose.** The native port does not expose
  `typescript.sys`, which `@remotion/bundler`'s esbuild loader reads, so the
  project typechecks clean on 7 and then fails to bundle at all. The Dependabot
  `ignore` entry is what holds it at 6.0.x. This is also why CI bundles as well
  as typechecks: `tsc` alone is green on the broken combination.
- **`uvicorn[standard]` is deliberately not used.** It pulls websockets,
  watchfiles and pyyaml, none of which the gateway imports, and `uvloop` plus
  `httptools` are named directly instead. That is ~9 MB off an image that goes
  to a public registry.

## Working on this repo

- **`git pull` before starting anything.** This checkout is not the only thing
  committing to it. The 02:00 and 05:00 sessions run on the Linux host against
  their own clone, and anything they push is not here until you fetch it.
  Starting from a stale `main` means a conflict at the end of the work rather
  than at the start, or worse, quietly reverting a fix that already landed.
  Dependabot and the weekly recompile job push here too, so a checkout left
  alone for a few days is behind by default.
- `pipeline/models.py` holds the only interface between stages. Change a field
  there and mirror it in `video/src/schema.ts`.
- Stages re-use artifacts already on disk. To force a regeneration, move the run
  folder aside rather than deleting it.
- `pytest` and `ruff check` before considering a change done. Neither is in the
  venv on a render host: `pod-setup.sh` installs `requirements.txt`, which is
  the runtime set, and adding unpinned test tooling to a compiled pin set is
  how the CUDA torch got in. Run them alongside it instead, with
  `uvx ruff check .` and `uv run --with pytest pytest`. The gateway suite needs
  `fastapi` and `aiosqlite`, which the pipeline venv deliberately lacks, so on
  a render host it is `pytest --ignore-glob="tests/test_gateway_*"`; CI runs
  the whole thing.
- Rendering does not start the repo cooldown. `main.py --posted <owner/repo>`
  does, and it is deliberately manual so a rejected video costs nothing. A
  finished render does tell the gateway it happened, which is a weaker thing
  and is undone by `--unmark`; see "Rendered is a second, weaker list" in `docs/cooldown.md`.
- **A batch ranks once, not once per video.** `--batch N` fills the gateway's
  slots for the next few days from one sitting. It cannot rank per video, because the
  cooldown only starts at publish or enqueue, so a freshly rendered repo is
  still the top candidate and every run in the batch would pick it again.
  `--covered` prints the store; covered repos are dropped during discovery,
  before enrichment, so they cost no README fetch on their way to losing.
- **It runs on a Linux host too, not only the Mac.** `scripts/pod-setup.sh`
  builds both venvs and the node deps and is idempotent, so it is the answer to
  "how do I get this running somewhere else" rather than a list of commands in
  someone's terminal history. The private half arrives on a mount rather than
  in git, and the script links it into place. `data` has to be a *directory*
  symlink: `StarHistory.save()` renames a temp file over the target, and that
  rename replaces a file symlink with a real file, so per-file links silently
  send writes to local disk instead of the share.
- **A drifted venv shows up as a missing browser, not as a version error.**
  Playwright resolves a chromium build number pinned to its own version, so a
  venv one release behind `requirements.txt` asks for build 1228 while the host
  holds the 1234 the pinned version wants, and refuses to launch a chromium it
  did not pin. `capture_repo` treats that as optional and logs it, `renderer`
  falls back to the repo card, and the run finishes green having dropped the
  README hero, which is the whole reason the cover exists. Every Linux render
  did that unnoticed until a cover was looked at. Two guards, because the
  symptom pointed nowhere near the cause: `pod-setup.sh` installs the browser
  as a step of its own, and `pod-setup.sh --check` asks playwright which path
  it wants rather than whether some chromium exists.
- **`--history` is the view across all three records.** `--covered` answers
  "may discovery pick this", which is the scorer's question. `--history` joins
  the cooldown store, `GET /api/rendered` and the queue's publish dates, so it
  answers "have we talked about this and when did it go out". It merges the
  gateway's covered list in memory rather than writing it back, since a listing
  command has no business editing the account's cooldown store, and it takes
  publish
  dates from the queue rather than `/api/results`, which omits a post until it
  has a retention reading and would report this afternoon's Reel as never
  posted. Made and Posted are separate columns because the gap between them is
  the queue depth.
- **`--destinations` is the view across both ends of a destination.** An id in
  the account's `.env` is what makes the fan-out queue a row for a platform,
  and a registration on the gateway is what publishes it; either alone does
  nothing and both failures are silent. It is also what answers "did that
  consent trip happen", which had no answer at all before `GET /api/accounts`
  existed: registration was four write routes and every reader was scoped to
  one account id, so the only ways to ask were the panel and publishing.
- **`--cohorts recipe|slot` compares groups instead of listing posts.** It is
  the payoff of the recipe: rows are comparable when their recipes match. The
  `slot` dimension buckets by the hour, because the scheduler jitters each slot
  by an offset derived from its id and the date, so grouping on the exact stamp
  gave 43 cohorts of one out of 58 posts. **Read the breakouts column, not the
  median**, since eight of the first 58 posts carried a third of all views, so
  the median describes the post that failed.
- **The evening slot underperforms and this is the strongest signal in the
  numbers so far.** Measured 2026-08-19, n=58, and the three main slots have the
  same median age so nothing is confounded by time. 06:00 UTC takes 63.6 percent
  median skip with 27 percent of posts over 500 views, 10:00 UTC takes 65.5 and
  22 percent, and 17:00 UTC takes 76.3 percent with 6 percent over 500. Paired
  within the same day, the evening post is worse on 13 of 19 days by a median
  6.3 points, which is a sign test p of 0.08 and therefore suggestive rather
  than settled. The medians hide it: all three sit near 150 views, and the whole
  difference is in the tail. Slot assignment comes from queue position rather
  than from anything about the video, so the groups are close to randomly
  assigned with respect to content, which is rare enough here to be worth using.
  Re-run `--cohorts slot` rather than trusting these numbers; they are here to
  say what to look at, not to be the answer. **This one was acted on**: the
  cadence went to one post a day on 2026-08-27 and the slot that survived is
  08:10 Europe/Oslo, which is the 06:00 UTC group above. So it is a finding
  already spent rather than an open one, and there is no evening slot left to
  compare anything against.
- **`--trial-repost N` posts past winners again as Instagram Trial Reels**,
  since 2026-12-11. A trial goes to non-followers only, on the gateway's
  `kind=trial` slot, and Instagram graduates it if it performs
  (docs/gateway.md). Picked by `pipeline/trial.py`: settled posts at least 30
  days old, ranked on watch time and saves per 1k, never tried before; the
  video is uploaded again from its run folder, so it runs where the renders
  are. It starts no cooldown. **Trial readings are kept out of every results
  join** (`fetch_results` drops them unless asked), because they come from a
  different audience and the join is by repo, so a trial would replace its own
  first post's numbers. `--cohorts trial` compares each trial with its first
  post, `--dry` shows the picks without queueing.
- **`scripts/pod-setup.sh --check` reporting DRIFT is not cosmetic.** It is a
  flag on that script rather than on `main.py`, unlike every other flag in this
  list. The venv it names is the one
  that renders tonight, and the failure above is what drift actually looked
  like from the outside: a warning in a log nobody reads, on a run that exits
  zero. Re-run `pod-setup.sh` when it says so; it rebuilds on mismatch.
- **A scheduled render needs a ceiling.** `--max-queue N` asks the gateway how
  many posts are already waiting and skips the batch when the line is at least
  that long, because one slot a day drains slower than a nightly job fills.
  An unreachable gateway is refusal, not zero: the two are opposite answers and
  guessing wrong costs a batch. `--recover` honours the same ceiling and makes
  the same refusal, because it runs after something has already gone wrong.
- **This repo is public.** `PROFILE.md`, `PLAN.md`, `.env`, `accounts/` and the
  voice recording are gitignored and hold the private half. Before adding a
  file, decide which half it belongs to. `scripts/backup-secrets.sh` backs up
  the private half, driven by the `# backup:start` block in `.gitignore`.
- **The laptop and the render host read the same share, and
  `scripts/sync-private.sh` is what moves anything between them.**
  `/mnt/reelsmith` on the render host is
  `nas.local.bigd.no:/volume1/shared-data` at subPath `media/reelsmith`, and
  this laptop mounts that share over SMB the way `backup-secrets.sh` already
  does. There was never a network gap between them, only two names for the same
  bytes and no command that said so, which is how the copy on the share reached
  eighteen days stale while the nightly wrote copy against it.
- **It reaches that share three ways and takes the first that answers**, since
  2026-08-27. `--via pod` runs `kubectl exec` against the verksted pod, which
  has the share mounted already, so it needs no NAS password and works off the
  LAN; `--via dir` uses a mount you made yourself through `NAS_DIR`; `--via
  smb` is the original `mount_smbfs` route and is the only one that survives
  the pod being down. The log line says which it took. This is not
  belt-and-braces: SMB auth started failing with `server rejected the
  connection: Authentication error` while the share itself was fine and the
  render host was reading it throughout, and a sync that works only while one
  password is remembered fails on exactly the day it is needed, which is the
  same shape as the eighteen day old copy above. The pod route moves bytes as
  base64 through `sh -c` rather than `kubectl cp`, which shells out to tar and
  reports a partial copy as success.
- **Everything is written beside its target and then read back and compared.**
  One verify loop covers both directions, because "do the two sides agree" is
  the same question either way, and a truncated write is silent without it.
  Nothing is ever deleted, so a failed verify is a re-run.
- **The account `.env` is projected onto the share, not copied.** It is the
  one file in scope that is partly host specific, in the way the root `.env` is
  refused for. This laptop's copy holds `IG_ACCESS_TOKEN` and three `YOUTUBE_*`
  credentials because it can publish directly; the render host enqueues, the
  gateway publishes and holds its own, and that host's `data/` has never had an
  `ig_token.json`. `ENV_PROJECTED_KEYS` in the script is what crosses, and it
  is an **allowlist rather than a list of secrets to strip**, because a
  security boundary is worth having only if it fails closed: a key nobody
  considered stays here rather than travelling because it did not look like a
  secret. The keys left behind are printed, so a new id nobody allowlisted
  reads as a line rather than as a destination the render host quietly skips.
  `tests/test_sync_private.py` asserts on the absence of the secrets, because a
  leak here fails nothing and looks exactly like a successful sync.
- **`--pull` refuses that file, and this was a live footgun.** The far copy is
  a projection and holds strictly less, so pulling it over the authored one
  destroys four credentials on the only machine that has them. The refusal is
  that one file, not the mode; `PROFILE.md` and the voice still come back.
- **The private half splits by who writes it, and that split is the whole
  safety property.** `PROFILE.md`, `accounts/*/.env` and `accounts/*/ref/*` are
  authored here and pushed. `accounts/*/data/*.json` is written by the render
  host nightly and is **refused**, not skipped: its `used_repos.json` and
  `star_history.json` are the live ones, and pushing from here hands the
  nightly a cooldown list missing a month of repos. Those two are not meant to
  be file-synced at all, because `_sync_covered` folds `GET /api/covered` in
  before every discovery run and the gateway is what reconciles them. The root
  `.env` is refused as host specific, and the thinking documents because they
  are written on both sides.
