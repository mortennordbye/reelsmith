# The feedback loop

This text moved here from `CLAUDE.md`. The rules an agent must follow stay in `CLAUDE.md`.

The scriptwriter is shown what this account's own hooks scored, so a script is
written with hindsight rather than from scratch every time. `pipeline/results.py`
does the join and `_results_block` in `pipeline/scriptwriter.py` renders it.

- **The join is on `repo_full_name`, because it is all the two sides share.**
  The gateway knows the media id and the numbers and has never seen a hook; the
  run folder holds the hook and never learns its media id, because a queued post
  is published days later by a service somewhere else. The 30 day cooldown is
  what makes the repo name unique enough to join on.
- **A repo has several run folders and only one of them shipped.** Moving a run
  aside is the documented way to force a regeneration, so `.prev` and `.v2`
  siblings are normal. `_runs_by_repo` ranks them: an unsuffixed name first,
  since `RepoCandidate.slug` turns every dot into a hyphen and a dot can only
  come from a human; then a publish receipt; then the later date. Taking the
  last folder in sorted order instead reported a rejected draft as the hook that
  scored 79.5 percent, which nothing downstream could have caught.
- **The block states the benchmark next to the list, and derives its verdict on
  the list from it.** The format averages 30 to 40 percent. When the loop was
  built every hook here skipped 64 to 80, so the top of a sorted list was still
  a bad hook and the prompt had to say so or the model copied it. That sentence
  was hardcoded, and by 53 posts the best had reached 45.8 percent, at which
  point it was telling the model to disregard the one hook that worked. The
  verdict now switches on the actual best score in the block. Do not write it
  back down as prose; a fact about the numbers goes stale silently and the only
  symptom is worse scripts.
- **A post that skipped the pipeline joins on its caption instead.**
  `main.py --backfill` lists the account's live Reels against the run folders
  and `--yes` registers the ones it matched. The join is the first paragraph of
  the caption, because the gateway appends the comment ask above the hashtags on
  one publish path and not the other, so the body is the only part written once.
  A body two run folders claim matches neither, for the same reason
  `_runs_by_repo` ranks them.
- **A backfilled post is registered to be measured, never to be answered.**
  `poll_comments=False`, because registering is also what arms the comment
  poller and the post is days old by then. The flag is decided when the row is
  inserted and a re-registration never changes it, so running the backfill twice
  cannot disarm a live post. A gateway older than schema v8 drops the field
  silently and arms the poller anyway, which is why the reply says "measuring"
  rather than "watching" and the pipeline reads it.
- Failure is an empty list everywhere. A gateway that is down costs a run its
  hindsight, which is what every run had before this existed.

### The recipe is what makes a change answerable

Every run is fingerprinted by `recipe()` in `pipeline/results.py` as the git
commit plus a digest of `SYSTEM_PROMPT` and the knobs, written to `recipe.json`
in the run folder. Two runs with the same fingerprint are comparable and two
with different ones are not, which is the whole claim.

- **It travels with the video, because it cannot be reconstructed later.** The
  recipe is written on whichever machine rendered and the numbers land on the
  gateway, so the only join was the repo name against a local build folder.
  That is wrong rather than merely absent once two machines render: the Mac
  holds `build/2026-08-08/ultraworkers-claw-code/`, a script that was never
  rendered, and the pod built and queued that repo on 2026-08-17, so the local
  join hands the loop an 11 day old hook and calls it the one that scored. It
  is sent at `--enqueue`, stored on `queued_posts`, and returned by
  `/api/results`, which wins over the local guess in `past_posts`.
- **Read from the folder at enqueue, never recomputed.** `--enqueue` can run
  days after the render and `--recover` sweeps two days of folders, so
  recomputing would stamp the video with the checkout that queued it.
- **Dates cannot stand in for it.** The queue is meant to sit three days deep,
  so a Reel published this morning was written from whatever the code said
  earlier in the week. Eight changes landing in one evening on 2026-08-17 were
  indistinguishable from the four videos already queued when they landed, and
  reading publish dates said five posts had run through them when one had.
- Empty means "before recipes" and is comparable to nothing, which is the
  honest answer. A Reel put out with `--publish` leaves no queue row at all.

**The hook travels for the same reason, and it mattered more.** The loop looked
the hook up by repo name in a local build folder, so on a machine that did not
render the video it read an opening that was never on one: the Mac's stale
`claw-code` script had the loop reporting "Anthropic shipped its coding agent's
source by mistake" as the hook that scored 63.6 percent. A wrong recipe misleads
somebody reading a table; a wrong hook is fed into the prompt that writes
tomorrow. It also decides whether a post counts at all, since a row with no hook
is skipped, and that silently dropped the thirteen Reels rendered on the pod.

**Saves and shares reach `/api/results` too.** They have been collected since the
insights sweep existed and were never sent, so every analysis in `IDEAS.md`
optimised the metric that happened to be exposed. They are carried on `PastPost`
as `None` when absent rather than 0, because a zero share count reads as a video
nobody passed on and "not measured" is a different claim. Deliberately **not**
wired into `SYSTEM_PROMPT` yet: that would change what scripts get written while
eight earlier changes are still unattributed.

`skip_rate` is the metric the loop turns on: the share who scrolled past inside
the first three seconds, so it scores the opening alone. It arrives from
`REELS_METRICS` in `gateway/graph.py`, which are Reels-only and therefore
requested separately, because Meta fails a whole insights call when one metric
does not apply to the media type.
