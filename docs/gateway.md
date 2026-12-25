# The gateway

This text moved here from `CLAUDE.md`. The rules an agent must follow stay in `CLAUDE.md`.

### Per brand state lives on the gateway, since 2026-09-12

Four gateway changes (schemas 22 to 24) moved what used to be split between an
account's `.env`, a scheduled prompt and a JSON file on the render host's share
onto the one service with backups. The pipeline half that reads them is #139,
merged 2026-09-13.

- **A run with `BRAND=` and a gateway reads its brand's settings before any
  render, queue or publish work, and refuses if it cannot.** `_apply_brand` in
  `main.py`. A 404, an unreachable gateway and a malformed row all mean the
  identity's numbers are unknown, and rendering on defaults is how a second
  identity quietly takes the first one's end card and ceiling. `.env` still
  wins for a key it sets, and a flag wins over the brand. `max_queue` is filled
  from the brand when no flag gave one; `batch` never is, because its absence
  is what makes a run a single run.
- **`--brand-settings show|push` and `--covered-push`** are the two commands.
  Push writes pinned to the version it read. `--covered-push` copies
  `used_repos.json` into the table once, which the render host's copy needed
  because it holds `--posted` repos the gateway never saw.
- **An episode's subject is committed at enqueue as `person:<qid>`** and read
  back through `subjects` on `GET /api/covered?brand=` (#141).
  `SubjectCandidate.key` was `wikidata:<qid>` and episode discovery compared it
  against `(repo, date)` pairs, so no episode subject was ever skipped. People
  have no local store; the gateway is the only record.
- **The queue ceiling counts one destination, never the brand.** Every other
  read sends `brand` beside `account_id`; `fetch_pending_count` deliberately
  sends only the account id, since a brand wide count multiplies by the number
  of platforms against a ceiling calibrated on one feed.

- **Every state backup is copied off the state volume.** `/state/backups` sits
  on a PVC that reclaims with Delete, so `GATEWAY_BACKUP_OFFSITE_DIR=/offsite`
  copies each `VACUUM INTO` file to a statically bound, `Retain` volume on the
  shared-data NAS share (`reelsmith-offsite-backups`, homelab #949 and #950),
  mounted with `subPath: gateway-backups`. That copy existing is what made the
  migrations below safe to ship.
- **The reelsmith namespace is Pod Security `restricted`, and an inline `nfs`
  volume is refused.** Homelab #947 tried one, the Recreate rollout deleted the
  old pod and could not create the new one, and the gateway was down for six
  minutes until #948 reverted it. A server dry run of the Deployment accepts
  the refused shape, so it is not a check; a server dry run of a Pod built from
  the pod template is. A PVC passes whatever backs it.
- **`brands` holds an allowlist of non-secret settings per identity** (`pipeline`,
  `batch`, `max_queue`, end card, voice knobs, `episode_crf`). One bearer token
  writes every brand, so any other key is a 422, and a write needs the version
  it read (409 otherwise). An unseeded brand is a 404, never an empty row,
  because the render host is meant to refuse a run it cannot read settings for.
  `pipeline` is `reel`, `episode` or `manual`. A `manual` brand (dumbrenders,
  since 2026-12-20) is in the render host's checkout only so it can queue the
  videos it makes elsewhere; `--all-accounts` skips it by name rather than
  reporting a failure every night.
  Seeded on 2026-09-12: thenightlybuild reel, batch 3, queue 6; thewholequote
  episode, batch 1, queue 3.
- **`covered_subjects` is the cooldown per brand, keyed on a subject**:
  `repo:<owner>/<name>` or `person:<wikidata id>`, so an episode's subject can
  finally be put on cooldown. Merged, newest date wins. People stay covered
  for `SUBJECT_COOLDOWN_DAYS` (365), repos for `REPO_COOLDOWN_DAYS` (30). Backfilled from the
  queue through `accounts.brand` without changing it. `GET /api/covered` keeps
  its shape and folds the table in, so an older render host sees more rather
  than something different.
- **`?brand=` on covered, rendered, queue and results answers for every
  destination an identity holds.** Sent alongside `account_id`, the brand
  wins: that is what lets a render host send both, so a gateway older than
  this still scopes by account. A brand naming no account reads nothing,
  never everything.
- **`runs` is the render host saying a night happened.** `POST /api/runs`
  opens a run and a second report with its id closes it, so a host that died
  mid batch stays visibly `running`. `reelsmith_last_run_timestamp{brand}`
  exists for every brand at zero; the alert rule on it is a homelab PR not yet
  written, and nothing reports runs until the nightly loop does.
- **Nothing here touches `accounts.brand`.** Every migration and route above was
  checked against the account snapshot after its deploy.

### The panel is organised by brand, and the loud look is a layer

Rebuilt on 2026-09-11 from an audit of the live panel at two identities on
seven destinations (`notes/ui-audit-2026-09-11.md`, private). It was eight tabs
of data types, each stacking a board per destination: a 32,000 pixel Posts
page, the same video four times on the queue, and a header switcher that cut
off the eighth brand. The shape now:

- **Portfolio pages** are `/admin/` (Today), `/admin/calendar`,
  `/admin/destinations`, `/admin/system` and `/admin/search`, one row per brand
  or per destination, which is what stays a page at fifty identities.
- **Brand pages** are `/admin/b/<brand>/` and its `schedule`, `library`,
  `performance`, `subjects` and `setup`. The brand is in the path so a link
  built with `url_for` cannot drop it, and a destination is a `?platform=`
  filter inside it.
- **A video is a row and a destination is a chip.** Queue rows sharing
  `video_name` are one render, so Schedule and Library group on it. The row's
  Approve, Hold and Cancel post to `/admin/b/<brand>/videos/<action>`, which
  applies the single-row rule to each id and ignores ids belonging to another
  brand. Arming a whole video skips a failed row that has a container, because
  retrying that one is a decision made after reading the failure.
- **`gateway/panel.py` holds what a page is about**, and each route in
  `admin.py` is one call and a template. What a platform supports is
  `panel.CAPS` rather than `if platform ==` in templates: Health once showed
  the DM switch on YouTube because it missed a rule two other templates kept.
- **Today's inbox and the sidebar counts are one calculation.** `panel.shell`
  builds every destination's issues from grouped queries on every page, so the
  number beside Today and the rows on it cannot disagree. One problem shared
  by several brands is one row naming them.
- **The render heartbeat is the newest `rendered_at` per brand**, flagged past
  30 hours only when that brand's runway is under two days, because a full
  queue rendering nothing is the `--max-queue` ceiling working.
- **A render with no account belongs to the first identity registered.**
  Discovery still reads blank rows for everyone through `rendered_repos_list`;
  the panel passes `include_unowned=False` for every other brand, which is what
  stopped a repository the second brand never touched appearing as its render.
- **Media is shown only while the file exists.** `_prune_media` deletes it
  after publish by design, and the Library page drew a player for every row
  anyway: 173 of 191 media URLs returned 404 on one load.
- **The old URLs redirect.** `/admin/queue`, `/posts`, `/insights`, `/repos`,
  `/slots` and `/health` land inside the brand a `?brand=` or `?account=`
  named, narrowed to that platform, or on the nearest portfolio page.
- **System labels its counters as the process's.** They reset at a restart,
  and Health led with "4 published" on a service holding 150 posts.
  `app.state.started_at` is what the page says they count from.
- **Every problem says what it means and how to fix it.** An issue's `rest` is
  the fix, and a destination's own health (`Destination.connection`) is shown
  apart from its posts' problems, because "Failed" as the state of a whole
  destination read as a broken account when one post from nine days earlier
  had failed. The Instagram token warning only fires once the gateway's own
  refresh at `token_refresh_margin_days` has evidently failed.
- **An Instagram container Meta reports ERROR or EXPIRED is provably not
  live.** Meta never publishes one and `media_publish` is only called after
  FINISHED. The scheduler still stops on it rather than re-arming, because a
  file Meta could not process usually fails again, but the panel reads
  `panel.upload_is_dead` from the failure text, clears the dead id and offers
  Retry now without the duplicate warning. Every other failure with a
  container keeps that warning.

The loud look is SLOPENGINE in a gold frame, the room photograph behind it, the
manager on Today and one quip per page. **The plain look is what the panel is
designed against**; loud may only swap the tokens on `body` and show
decoration, never move anything. A first visit still gets loud. **The public
pages are deliberately untouched**, because four platforms hold those URLs on
file and a reviewer reads them; `public_base.html` and its four templates
share nothing with `base.html`.

- **The accent is gold because cyan would collide with TikTok.** The Room's
  wordmark is neon cyan, and making that the functional accent would have put
  links, the nav underline and the primary button one step from the TikTok
  badge's teal. Gold is off all four platform hues. The four platform colours
  themselves are unchanged by the retheme, which is the point of having written
  down why they were picked.
- **The panel's images ship in `gateway/assets/` and are served behind the
  login.** `/admin/assets/{name}` is on `router`, so it inherits the same auth
  as everything else, and the name is checked against an allowlist rather than
  cleaned. Not data URIs: the room photograph is 210 KB and `base.html` renders
  on every page, so inlining it would put it in every response and no cache
  would ever help. The login page therefore gets the plain ground, since an
  unauthenticated browser cannot fetch the wall.
- **One dry line per page, from `_QUIPS` in `admin.py`.** The pages call
  `quip_for(page)` under their own standfirst. **Nothing on the Library page may
  say reach, saves or skipped**: a YouTube account reports none of the three
  and `test_gateway_youtube_insights` asserts the words appear nowhere on that
  page, because a zero beside an unmeasured metric reads as a result. A joke
  does not earn an exception to that.
- **`_counter` could not read a labelled counter, and Health had been showing
  zero for a month.** `posts_published` and `publish_failures` gained a
  `platform` label on 2026-08-26, `prometheus_client` never runs
  `_metric_init` on a labelled parent, so `metric._value` raised
  `AttributeError`, the read swallowed it and returned 0. Fixed by summing
  `_metrics.values()`. The symptom was a tile reading 0 on a service that had
  published dozens, which looks exactly like a service that has published
  nothing.

### The panel answers two different questions

Queue and Posts list things. Insights compares them, and the split is
deliberate: a list cannot answer "did that change work" while posts go out on a
timetable and the prompt changes underneath them.

- **Publish now is the only control that acts rather than schedules**, added
  2026-08-28. Everything else on the Schedule page decides what the scheduler will
  do later, so a row whose failure you had just fixed still cost a day to find
  out about, and the only lever was deleting its `slot_fires` row against the
  live database by hand. It appears on a pending row and, as "Retry now", on a
  failed one with no container.

  Three things about it are load bearing. **It does not touch the slot**, so
  today's fire stays claimed and tomorrow's fires normally: it answers "publish
  this row", not "pretend the slot has not run", and consuming the fire would
  cost the account a post. **It claims the row before sending**, which is what
  stops a tick landing mid-flight from taking the same row twice. **It returns
  before the post exists**, because an upload plus a status poll runs to
  minutes and a request held that long is a proxy timeout wearing a failure's
  clothes; the row's own state is the progress bar, `claimed` and then
  `published` or `failed`, exactly as a slot-fired publish leaves it.

  It refuses a row that already has a `container_id`, which is the same line
  the scheduler and `cancel` draw: something exists at the platform, it may be
  live, and no error text proves otherwise.
- **The hook is on the queue card, and it is not decoration.** Cancelling
  before the slot fires is the only review this account has, and until the hook
  travelled with the video, reviewing meant pressing play on every queued Reel
  to see the one line `skip_rate` actually scores. On the Library page it sits
  directly above the percentage it earned, which is the only pair on that page
  where one plainly caused the other.
- **`gateway/analysis.py` holds the arithmetic and no FastAPI.** Cohorts, the
  trailing median and the chart geometry are pure functions on plain rows,
  because a page that renders is not a page that is right and nobody
  re-derives a cohort table by hand once it looks plausible.
- **The chart carries one measure on one axis.** Views deliberately does not
  share it: two scales on one plot is the most common way a chart lies, and
  views here run from 86 to 1614, so a linear axis holding both would be a flat
  line with one spike. Views lives in the cohort tables as a median plus a
  count of how many cleared 500, which is what that distribution can support.
- **The axis is not inverted and the good band is at the bottom.** Skip rate
  reads like every other percentage, with 100 at the top, so better is down.
  Inverting it reads correctly for one second and wrongly afterwards.
- **Dots and the trend line are one series, not two.** They share the hue and
  differ by weight. `--accent` and `--accent-soft` used as two series fail a
  colour separation check, being two steps of one hue, and a post under the
  threshold is marked with a ring rather than a second colour so the
  distinction survives being read without colour.
- **Server rendered SVG, no chart library and no measurement step.** The
  viewBox is fixed and scales to its container, so the page has content before
  any script runs.
- **The Subjects page is the cooldown list, made visible.** It is what decides
  whether tonight's batch may pick a repo, and it existed as
  `accounts/<name>/data/used_repos.json` on the machine that renders plus two
  gateway tables
  nothing displayed, so "have we already done this one" was a question you
  answered by running a command on the right machine. It joins `covered_repos`,
  `rendered_repos` and the queue's publish dates, keeps the three
  distinguishable rather than flattening them, and flags the row nothing else
  in the panel would mention: a repo with a render and no commitment, which is
  a finished video that cost a script, a voiceover and a render and that
  nothing will bring up again. `analysis.REPO_COOLDOWN_DAYS` mirrors the
  pipeline's `config.py` because the gateway cannot import it; discovery still
  reads its own value, so a drift costs a word on a page rather than a
  decision.
- **Unsettled posts are held back from the cohorts, not annotated.** The daily
  `insights` history had never been read by anything, and it answers the
  question every comparison here was hedging: a Reel reaches about 56 percent of
  its final views at its first reading, 92 at the second and 99 at the third, so
  it is finished in roughly two days. `analysis.maturity` recomputes that curve
  from this account's own rows every time the page is drawn and prints it beside
  the rule it applies, because a number written into prose goes stale silently.
  A cohort holding yesterday's post is not reporting a worse slot, it is
  reporting a post that has not finished arriving, and the old age column made
  the reader do that correction by eye. The count held back is always shown: a
  table that quietly dropped four posts reads as one that covered everything.
- **`/api/results` carries `readings` so the CLI holds back the same posts.**
  `main.py --cohorts` cannot import `gateway/analysis.py` and duplicates the
  threshold, which is acceptable; two views of one question disagreeing is not.
- **The chart keeps every post.** Skip rate settles a reading earlier than views
  and then drifts about a point, so holding back the newest dots would hide the
  most recent evidence to avoid an error smaller than the marker.
- **The Subjects page says why the scorer picked each repo.**
  `score_candidates` splits the score into velocity, stars, Hacker News and
  README quality and writes it into `repo.json`, where it never left the machine
  that ranked. It rides on `register_rendered`, because a score is a property of
  the pick rather than of the post, and a repo can be rendered without ever
  being queued. Stored as the JSON the pipeline already produces rather than as
  columns, since the weights are config and have changed twice.
- **On a phone the cohort tables scroll rather than dropping columns.** The
  panel's global rule hides column four and up under 700px, which on this table
  would have taken the breakout count, the column the page itself says to read
  before the median. They opt out and scroll instead, and the chart does the
  same, since 58 dots inside 120 pixels of height stop being separable.

### Trial reposts have a lane of their own, since 2026-12-11

A trial row (`queued_posts.trial`, schema v25) is a past Reel posted again as
an Instagram Trial Reel: `create_container` adds
`trial_params={"graduation_strategy": "SS_PERFORMANCE"}`, Meta shows it only to
non-followers, and Instagram moves it to the profile by itself if it performs.
The API has no call to graduate one later or to read whether a post is a
trial, which is why the flag lives on the row.

- **A trial slot takes only trial rows, and every other slot skips them.**
  `GATEWAY_SLOTS` marks one with `kind=trial`. Without the split, a repost
  could take tonight's render's turn, or a fresh render could go out as a
  trial that no follower is ever shown. An empty trial slot waits, like any
  empty slot.
- **Instagram only.** `POST /api/queue` refuses a trial for any other
  destination, and a `brand=` trial line gives a brand's other destinations
  nothing, where the slot could only ever starve.
- **An account can post only trials.** `IG_TRIAL=true` in its `.env` makes
  `--enqueue` send the Instagram row as a trial, and its slot line then needs
  `kind=trial`, or nothing publishes it. dumbrenders works this way since
  2026-12-12: few followers, so the non-follower audience is most of its reach.
- **`/api/results` carries `trial`.** A trial's numbers come from a different
  audience, so the scriptwriter's joins leave them out.
