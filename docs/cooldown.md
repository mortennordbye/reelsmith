# The cooldown list

This text moved here from `CLAUDE.md`. The rules an agent must follow stay in `CLAUDE.md`.

### Depth is what the list costs discovery

Search is sorted by stars descending, so the repos featured in the last 30 days
are the highest starred things the queries match and they sit in front of
everything else every night. A fixed window of *results* is therefore not a
fixed number of *candidates*, and on 17 and 18 August 2026 it was zero of them
twice in a row: 60 repos on cooldown, 54 of them inside the top 150 by stars,
and the batch died at ranking with `No candidate repositories survived
filtering`. The pool was never thin, the two queries matched about 9,900 repos
that morning. The window into it was.

- **Discovery pages until it has candidates, not until it has results.**
  `CANDIDATE_TARGET` (50) is survivors per query and `CANDIDATE_SEARCH_CAP`
  (400) is how deep it may page to find them, so the window widens by exactly
  as much as the cooldown list grows and costs nothing on a night when it does
  not have to. `iter_repositories` is a generator for that reason: a page
  nobody asks for is a search request never spent.
- **The target is per query, not per run.** One counter shared between them
  would let a productive first query satisfy the whole run and leave the second
  unread, which is the difference between breakouts and established projects.
- **The snapshot reads to the cap, not to the target**, because it cannot know
  how deep discovery will go tonight. Reading only the shallow slice would hand
  measured velocity to the repos most likely to be on cooldown and the cold
  start proxy to everything discovery had to dig for.
- **The old error message named the wrong lever.** `MIN_STARS_BREAKOUT` and
  `BREAKOUT_WINDOW_DAYS` widen the query, which does nothing when the top of
  the result set is what is being lost. It points at the cap and the cooldown
  length now.
- GitHub refuses to read one query past 1000 results whatever `total_count`
  says, so the cap has a ceiling of its own. Getting past that needs a
  different query, not another page.

### Rendered is a second, weaker list

`GET /api/rendered` is the repos a video already exists for, and it is
deliberately not part of `/api/covered`. A commitment is irreversible and starts
a 30 day cooldown; a render is neither, and folding the two together would merge
"I built this and have not watched it yet" into the cooldown store and block
the repo for a month. So `fetch_rendered` is read next to `fetch_covered` before
the first Search call and its repos are dropped for that run only, never written
down.

- **It exists because rendering is invisible everywhere else.** Nothing marks a
  repo until publish or enqueue, so a video sitting unqueued on the laptop does
  not stop discovery ranking its repo again the next morning.
  `firecrawl/anydoc` was built twice on consecutive days that way, the second
  time by a batch that had just been told to avoid duplicates.
- **A table of its own, not another `queued_posts` state.** A render has no
  uploaded media, no slot, no keyword and no link, so it would be a queue row
  with all of those null, and the scheduler, `_prune_media` and
  `live_media_names` would each need to learn to skip it. Every row in the
  queue is publishable, and that invariant is worth more than the shared table.
- **`--unmark` deletes it**, in the same breath as clearing the cooldown, since
  a rejected video usually has both and clearing one leaves the repo invisible
  with nothing local left to explain why. Rendering staying free to throw away
  is the rule the whole build step is designed around.
- The first `rendered_at` survives a re-render, because a repeat is the thing
  the table exists to prevent and the honest date is the one that already made
  the repo redundant.
