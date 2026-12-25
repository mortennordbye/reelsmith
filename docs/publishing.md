# Publishing

This text moved here from `CLAUDE.md`. The rules an agent must follow stay in `CLAUDE.md`.

### Four destinations, and what is shared between them

**Instagram, YouTube and TikTok publish**, since 2026-08-27. One render fans out
to a queue row each, one slot each at 08:10 Europe/Oslo, one post a day per
platform. `docs/tiktok-api-setup.md` opens with the ordered runbook; the
reasoning behind it is in that doc's later sections,
`docs/multi-destination-audit.md` and `docs/tiktok-publishing-plan.md`, both of
which are records of a decision rather than guides.

**All four publish, since 2026-08-27.** Facebook was wired, deployed and
registered that afternoon: the Page exists, the consent is granted, the Page
access token is on the `accounts` row, and there is a slot at 08:10 Oslo like
the other three. **Nothing has actually published there yet**, so the first
Reel is the first time this code meets Meta rather than a fake, and the Posts
page is worth opening the morning after rather than assuming.

Five things that rollout cost, all in `docs/facebook-api-setup.md`:

- **A Page has two ids and the obvious one is wrong.** The Page's own URL is
  `profile.php?id=61593782854313` and Business Suite shows a third number;
  `/{page-id}/video_reels` wants `1236596692875712`, which is what
  `GET /me/accounts` returns. Never read a Page id off a URL.
- **The OAuth dialog bounces to `/forced_account_switch`** if the browser is
  acting as the Page. Consent is granted by the person, not the Page.
- **The order is deploy, then authorise.** `/api/accounts/facebook` ships with
  the code, so registering against an older image is a 404, and the
  authorisation code it wastes is single use. The consent survives, though, so
  a second trip on an already-connected app is one click.
- **The httproute allowlist is in the homelab repo and nothing links the two.**
  See below; this is the one that will happen again.
- **A Page is not eligible for a username** until it has followers and a post,
  so `facebook.com/thenightlybuild` does not exist yet and the public pages
  link to the numeric URL meanwhile.

**Adding a public route means editing two repos, and only one of them is this
one.** `gateway/pages.py` serving `/facebook/callback` is half the change; the
other half is an `Exact` match in `k8s/talos/apps/reelsmith/httproute.yaml` in
homelab, because that route is an allowlist and Traefik 404s anything not named
in it. Both repos already carried the warning, in this file for TikTok and in
that file's own header, and the rollout walked into it anyway. **Nothing checks
this**, so the next public route will do the same unless somebody looks. It
cost a merged PR and twenty minutes here, and it would cost a consent trip on a
platform less forgiving than Meta.

The order in both runbooks is forced rather than preferred. The consent trip is
what produces the account key, and that key is what the `GATEWAY_SLOTS` line and
the render host's `TIKTOK_OPEN_ID` or `FACEBOOK_PAGE_ID` are keyed on, so
neither can be written ahead of it. Re-authorising an account means walking it
again. **Since 2026-09-11 the trip writes those keys itself**, and a
`GATEWAY_SLOTS` line reading `brand=` covers an identity's destinations rather
than one each, so the forced order is unchanged and what follows it is one
command. See *One consent trip, four platforms* below.

**TikTok runs on the app's sandbox credentials, and that is permanent rather
than a stage.** The production configuration cannot be saved at all: its Save
validates the App review block, which demands a demo video of an end to end user
interface, and this project has none. A sandbox reaches only its target users,
`@thenightlybuild` is one, and the inbox path needs no audit, so nothing is lost
except the ability to post unattended. Re-read this if a posting screen is ever
built.

Three portal facts that cost a session each, all in
`docs/tiktok-api-setup.md` under *What actually happened when this was
attempted*:

- **The scopes do not exist until the products are added.** With no products
  on the app the Add scopes dialog lists three read scopes and neither
  `user.info.basic` nor `video.upload`, which reads as a permanent refusal and
  is not one. Login Kit first, then Content Posting API.
- **The redirect URI must be https, and loopback is not an exception.** Both
  `http://127.0.0.1:8723/callback` and the https form of it are rejected by the
  field. `scripts/tiktok_authorise.py` no longer runs a listener: the browser
  lands on `GET /tiktok/callback` on the gateway, that page prints the code,
  and the operator pastes the address back. The httproute allowlist has to
  carry the path or the consent trip lands on a 404.
- **A save that sends no request is a failed validation, not a dead button.**
  The first attempt recorded the sandbox as unsaveable on exactly that
  evidence. The banner said `This form has 1 error` and the field was
  `Web/Desktop URL`, which does not appear until the Web platform checkbox is
  ticked, so it is required and invisible at the same time.

- **A destination is an `accounts` row, not a table.** `accounts.platform` says
  which service and `account_id` is an opaque account key holding an Instagram
  user id on one platform, a channel id on another and a Page id on a third.
  Credentials live in a table per platform *where the shape differs*: Google's
  is a client pair plus a refresh token and TikTok's rotates, and one table
  holding those alongside Meta's would be mostly null on every row.
- **Facebook needed no credentials table, and that is the whole reason it was
  the cheapest of the four.** A Page access token is a token plus an expiry,
  which is the shape `accounts` has held since the first migration, so a Page is
  one write and there is no `facebook_credentials` anywhere. There is also no
  refresher: a long-lived Page token has no clock. **The step that makes that
  true is easy to skip.** A Page token minted from a *short-lived* user token
  expires with it about an hour later, and the failure afterwards says the token
  is invalid rather than saying it was born wrong, which is why
  `scripts/facebook_authorise.py` does four steps rather than two.
- **Two Meta surfaces, two rows, two login paths.** A Page and the Instagram
  account beside it are different ids holding tokens minted through different
  logins, and neither token can see the other's account. `gateway/publisher.py`
  talks to `graph.instagram.com` through `cfg.graph_host`;
  `gateway/facebook.py` names `graph.facebook.com` as its own constant, the way
  `youtube.py` and `tiktok.py` do, because one shared host setting serving two
  login paths is a setting that is wrong for one of them.
- **It was called `ig_user_id` until 2026-08-26, and three places kept the old
  name on purpose.** `gateway/graph.py` and `gateway/publisher.py` still take an
  `ig_user_id`, because at that point the value is being handed to Meta as an
  Instagram user id, which is what it is; the two names mark the boundary
  between the account key and one platform's id for it. The `reelsmith_token_days_left`
  gauge keeps its `ig_user_id` label, because a Prometheus label is part of a
  series' identity and the alert rules reading it are in the homelab repo, so it
  moves in a homelab PR or not at all. And every API route and body still
  accepts `ig_user_id` alongside `account_id`: the gateway image deploys itself
  and the render host is pulled by hand, so the side that lags is always the one
  sending the old name, and refusing it would turn a rename with no behaviour
  into discovery reading every account's commitments as its own.
- **The whole publish fork is one lookup in `scheduler.publish_queued`.**
  Everything above it is written about a queue that publishes something on a
  timetable and never looks at what. That is why a platform costs a module and a
  branch rather than a subsystem. **Instagram used to be the fallthrough**, so a
  row for a platform with no branch was handed to Meta's publisher: a Reels
  container against a TikTok open id with an empty token, on a live account.
  That was the opposite of `db.active_accounts`, which defaults to Instagram
  precisely so a missed call site is inert. It matches on the platform now and
  fails the row rather than the tick, so one misconfigured account cannot stop
  the other two publishing. F1.
- **All four are measured and only one is learned from.** `skip_rate` is the
  share who scrolled past inside three seconds and it is the one number the
  loop turns on. YouTube's `averageViewPercentage` scores a whole video,
  Facebook's `post_video_avg_time_watched` scores a whole Reel including
  replays, and TikTok exposes no retention metric at all. So `insights` carries
  a `platform` column, every platform's counts are stored and shown on the Posts
  page, and `/api/results` and the Performance page both filter to Instagram
  **explicitly** rather than relying on nothing else filling the `skip_rate`
  column, which is a rule that holds by accident. Feeding anything else to
  `_results_block` would corrupt the single measurement everything else is
  argued from. **Facebook is the one to guard against here**, because it reports
  watch time, and reach where a Reel's Page post still gives it, and therefore
  produces a board that looks like Instagram's.
- **YouTube's numbers arrive in one Analytics call per sweep, since
  2026-08-27.** `insights.refresh_youtube_account` mints a token and asks the
  Analytics API for a report dimensioned by video and filtered to the ids the
  queue already holds, so a month of posting is one request rather than thirty
  and there is nothing to resolve: an upload returns its video id at publish,
  which is the step TikTok needs and this does not. `averageViewDuration` and
  `estimatedMinutesWatched` land in `avg_watch_ms` and `total_watch_ms`, and
  `averageViewPercentage` got `avg_view_pct` (schema 19) rather than being
  written into `skip_rate` inverted, which is the mistake to guard against:
  one scores the opening and the other scores the whole video, and the loop is
  a claim about openings. **A Short that loops reports past 100 percent**, and
  an average view duration longer than the video, because a replay counts. One
  of this account's own Shorts read 227.5 percent on 2026-08-27, so that is
  measured rather than theoretical and is not a parsing bug.
- **`GATEWAY_YOUTUBE_INSIGHTS_ENABLED` is not the flag that was decided
  against.** `GATEWAY_YOUTUBE_ENABLED` is still absent, because publishing
  there still runs only when a slot fires. The sweep is the first YouTube thing
  that runs without one, which is exactly the test that earned TikTok its flag.
  On by default, because it only reads and a deployment with no YouTube account
  calls Google nothing; off is the switch for a channel whose refresh token has
  died, where the alternative is a failed mint every six hours.
- **On a TikTok row the unmeasured columns are 0 and the platform column is
  what says so.** `reach`, `saved`, `avg_watch_ms`, `total_watch_ms` and
  `skip_rate` are absences rather than results, and the Library page renders the
  column set for the platform so a TikTok post is not shown as one that got
  zero reach and zero saves.
- **TikTok takes pushed bytes, not a URL, and that was forced rather than
  chosen.** `PULL_FROM_URL` refuses at init with `url_ownership_unverified`
  unless the media's host is a verified URL property on the app, and **URL
  properties are per configuration**. `gate.nordbye.it` was verified on the
  *production* configuration on 2026-08-27; the credentials this service holds
  are the sandbox's, whose client key starts `sb`, and that configuration had
  no verified property at all. The portal says so in one line, "You must verify
  URL properties for all configurations with a URL", and nothing else does.

  The first TikTok Reel ever queued failed on exactly this, on 2026-08-28,
  three attempts and then the row. **The sandbox mints its own signature
  string** rather than reusing production's, so closing the gap meant a second
  TXT record on `gate.nordbye.it` in the homelab repo, which is the cross repo
  coupling this file already warns about for httproutes. `FILE_UPLOAD` needs no
  verified domain, no publicly reachable media and no DNS, so it was cheaper
  than the record and removes three things that can lapse silently. The
  unverified sandbox property is left sitting in the portal with its signature
  string, so the fetch path is one DNS record away if it is ever wanted back.

  **One chunk, up to 64 MB.** Renders are about 10 MB against a 13 MB worst
  case, so `MAX_SINGLE_CHUNK` refuses anything larger rather than shipping an
  untested multi chunk uploader on the publish path.
- **Nothing exists on TikTok until the bytes land**, which is why the retry
  rule survived the change. `video/init/` only reserves a `publish_id`, and one
  with no upload behind it is expired by TikTok rather than becoming a post, so
  a failure at init *or during the upload* is safe to retry and only a failure
  after the upload was accepted is not. That is the same line
  `publisher.PublishError` draws for Meta.
- **The publish id is not a video id**, which is a shape Meta never had.
  `status/fetch` reports the post finished and returns neither an id nor a URL,
  so the row carries its `publish_id` until the insights sweep lists the
  account's recent videos and matches on the title this service wrote. The
  publish id stays in `container_id`, where it was written before the publish
  was attempted.
- **TikTok's gate is not YouTube's gate.** YouTube's private lock turned out not
  to apply here. TikTok's is enforced by a documented error code, and the audit
  that lifts it reviews a posting screen this repo does not have and rejects
  apps "designed for private/personal use only". So the publisher serves both
  the audited and the unaudited path and a refusal costs a flag:
  `GATEWAY_TIKTOK_DIRECT_POST` off is the inbox, which needs no audit and drops
  the video into the creator's drafts for one tap, and
  `GATEWAY_TIKTOK_PRIVACY_LEVEL` is `SELF_ONLY` until the audit lands so the
  pre-audit behaviour is chosen rather than discovered.
- **`GATEWAY_TIKTOK_ENABLED` gates three things and there is no YouTube
  equivalent on purpose.** It gates the token refresher, the insights sweep and
  publishing, and a queued TikTok row reaching a slot with it off fails that row
  rather than retrying, because a flag that is off is not a transient condition.
  `docs/youtube-publishing-plan.md` named a `GATEWAY_YOUTUBE_ENABLED` that was
  never built, and it is decided against rather than added: nothing on the
  YouTube path runs unless a slot fires, and a slot only fires when the
  scheduler is on. A flag earns its place when something runs without it, which
  is what the TikTok refresher does.
- **There is no `GATEWAY_FACEBOOK_ENABLED` either, and for the YouTube reason
  rather than the TikTok one.** Publishing there runs only when a slot fires,
  and a Page token does not rotate, so there is no refresher to gate.
  `GATEWAY_FACEBOOK_INSIGHTS_ENABLED` exists because the sweep is the one
  Facebook thing that runs without a slot, which is exactly the test that earned
  TikTok its flag and YouTube its narrower one. On by default, because it only
  reads and a deployment with no Page calls Meta nothing.
- **On a Facebook row `shares` is an absence, and `reach` is one unless the
  Reel's Page post gave it.** Meta reports comments and shares fused together
  in `post_video_social_actions`, so splitting that by subtracting a separately
  fetched comment count would be arithmetic on two different definitions;
  `shares` stays 0 and the platform column says so. **Meta retired Reels reach
  from the API on 2026-06-15**, and on 2026-09-11 the video node refused both
  `post_impressions_unique` and `post_total_media_view_unique`. What replaced
  reach is unique views on the Page *post*, so `facebook.read_post_reach` asks
  the Reel's post for it and the value lands in `reach` and in `extra` under
  its Meta name. The first refusal switches that read off for the process.
  Reach is therefore not in `analysis._MEASURED` or `CAPS` for Facebook, the
  Library page does not show it, and the Performance page builds its Facebook
  Reach column from `extra`, so a Page Meta gives nothing for has no column
  rather than a row of zeroes.
- **On the inbox path TikTok stores no readings at all, and that is still
  open.** The sweep matches a TikTok video to its queue row by the title this
  service wrote, and the inbox upload sends no `post_info`, so there is no
  title and no row is ever matched. Measured 2026-09-11: 13 published, 0
  readings. Matching on `create_time` is what `refresh_tiktok_account`
  deliberately chose not to do, so it is a decision rather than a patch. The
  panel says why on the destination instead of "No reading yet".
- **Facebook insights drop a metric Meta refuses rather than failing whole.**
  On 2026-09-11 every Reel's read had failed with `(#100) The value must be a
  valid insights metric`, so no Page had a reading, and the error does not say
  which name. `facebook.read_insights` probes each metric once per process,
  remembers the refused ones, names them in a warning and reads with the rest.
  Its first production run named `post_impressions_unique`; the replacement
  `post_total_media_view_unique` was refused too once the reads got that far,
  and reach now comes from the Page post (see above). **The reads then failed on `(#200)
  read_insights permission missing`.** The consent trip had left that scope out
  on the belief that it covers Page level insights only; a Reel's own numbers
  need it too, so a Page authorised before 2026-09-11 has to walk the trip
  again before it stores anything.
- **Every metric a platform answers is stored, not only the nine columns**,
  since 2026-09-11 (schema 21). `insights.extra` is a JSON object in the
  platform's own names: Instagram's reposts, Facebook views and total
  interactions; YouTube's engaged views, subscribers gained and lost, and a
  twenty point retention curve; a Page's replays, total plays, follows per
  Reel and retention graph. A column per metric would be a migration per name
  on four lists that change under the service, which is the `score_breakdown`
  trade. Nothing queries inside it and **none of it reaches `/api/results`**,
  for the reason the bullet above gives.
- **Each platform's extras are a request of their own, and `gateway/probe.py`
  reads them.** Every platform fails a whole metrics call over one name and
  none says which, so folded into the core request a retired extra would cost
  the skip rate. `probe.Refusals` asks for everything and on a refusal adds the
  names back one at a time, in the order listed, keeping what the endpoint
  still answers. What broke the request is remembered for the process and
  named in one warning. One at a time rather than each alone, because a name
  can read by itself and be refused beside another, so **the tuple order is
  the priority** and the metrics that fill a column go first. **A refusal of
  every name is not remembered**, since that is a bad minute or a post with no
  numbers yet, and remembering it would switch the read off until the next
  rollout. Meta's generic `(#1) An unknown error has occurred` counts as a
  refusal on the Facebook reads: it was what every Reel returned on
  2026-09-11 the moment the Pages had `read_insights`, and before that
  counted it read as a failure and stored nothing. First deploy also showed
  Instagram refusing `reposts`, `facebook_views` and `crossposted_views` on
  `v23.0` with Instagram Login, so only `total_interactions` of the extras
  arrives there today. Facebook's Reel read was the first copy of
  this and uses it now. A metric worth adding is a name in a tuple, and the
  first sweep after the deploy is the test of whether the platform gives it.
- **`account_insights` is the audience, one row per destination per day**:
  Instagram's `followers_count`, YouTube's `subscriberCount` from the Data API,
  a Page's `followers_count`, plus yesterday's day totals in `extra`. It is
  read on a destination with nothing published, because no platform offers
  the follower series retrospectively and a day not read is missing for good.
  Null is "would not say" and is never a zero. **TikTok has no audience row**:
  `follower_count` needs the `user.info.stats` scope, which the sandbox trip
  does not ask for.
- **A Page without `read_insights` stops its Reel sweep after one refusal**
  (`InsightsError.is_permission`) rather than logging the same `(#200)` once
  per Reel, and still stores its follower count, which reads on
  `pages_read_engagement`.
- **The Performance page shows a column only when some post has a value for
  it.** `panel.POST_COLUMNS` lists the candidates per platform and
  `post_table` drops the empty ones, so a metric a platform refused is an
  absent column rather than a row of zeroes, the rule every board here keeps.
- **`is_aigc` and `containsSyntheticMedia` are the same question and they move
  together.** Both are `false`, and since 2026-08-26 for a reason rather than
  because a value had to be sent: the fields ask whether the content depicts
  something that did not happen, and here a cloned voice reads its owner's own
  words about a repository that exists over a screenshot of that repository's
  README. Worth re-reading if the format ever gains a face, a person who did not
  consent, or a claim the video acts out rather than reports. One changed
  without the other is the bug to look for; the reasoning is in
  `gateway/config.py` next to the flag.

### One identity, four destinations, and a panel built for many

`accounts` holds one row per platform, so an identity posting to all of them is
four rows, and until 2026-08-27 nothing recorded that they were the same
identity. That was invisible at one and unusable at two: the switcher offered
`thenightlybuild` three times, told apart by a twelve pixel icon, and a second
identity would have made it six chips reading nearly the same word.

- **`accounts.brand` is the grouping, and every live row holds
  `thenightlybuild` rather than the pipeline's `--account <name>`** (schema
  20). This once said it *is* `--account`, which is `nightlybuild`, and that
  was aspiration rather than fact: the first three rows were registered without
  an explicit brand, so they took the handle-derived value and that is what the
  grouping actually keys on. **Match what is in the table, not this
  sentence.** Registering Facebook with `--brand nightlybuild` on 2026-08-27
  put its board in a group of its own, which is precisely the failure the next
  bullet warns about, and it was corrected by re-registering.

  The two sides never talk about it, so it is a label rather than a foreign
  key, and that is the point: a typo puts a board in the wrong group, where a
  wrong `account_id` publishes to the wrong audience. Cheap to fix, invisible
  until somebody opens the panel.
- **Derived from the handle only when nobody says.** `db.brand_of` strips the
  leading @ and lowercases, because Instagram stores the handle bare and the
  other two store it with an @, so grouping on the raw string made one identity
  into two. Registration takes an explicit `brand`, which is what a second
  identity needs the day it cannot get the same name on every platform. A
  Facebook Page is usually that day, since its name is prose rather than a
  handle.
- **A re-authorisation never regroups a row.** `upsert_account` compares the
  *argument* rather than the value being inserted, because those differ exactly
  when nobody said, and reading `excluded.brand` put a corrected brand back
  under its handle on the next OAuth run. Same rule as `active` and `platform`.
- **A brand is a path, not a query string.** `/admin/b/<brand>/...` holds
  every page about one identity, and a destination is a `?platform=` filter
  inside it. The old `?brand=` and `?account=` links redirect.
- **Accounts are grouped in SQL, not in templates.** `_ACCOUNT_ORDER` sorts by
  brand and then by platform in the order the fan-out writes them, and
  `panel.load_brands` keeps that order rather than sorting again.
- **The brand picker is always there**, in the sidebar, attention first and
  then by name, capped at twelve with the rest on Today. At one identity it is
  also the way into that identity's pages, so hiding it would hide them.

**What each board shows is the platform's own answer, never a zero standing in
for an absence.** Instagram gets skip and watch time, YouTube gets watch time
and average viewed, TikTok gets four counts and a line saying that is everything
it reports, Facebook gets watch time, reach only where a Reel's Page post gives
it, and a line saying its watch time is not Instagram's and its shares are
missing rather than zero. The DM funnel is
on the Instagram board alone, because the keyword mechanic is comments and
private replies: a YouTube card carrying "0 asked, 0 links sent, keyword send"
reported a mechanic that never existed there as one that converted nobody.
Insights says in a sentence why it cannot compare a board it has no skip rate
for, where it used to render a heading and empty space, which reads as a broken
page rather than as a question the data cannot answer.

**The platform's name is in one place now.** It was
`{'youtube': 'YouTube', 'tiktok': 'TikTok'}.get(p, 'Instagram')` in two
templates, which is two copies of a list that grows with every destination and
no way to notice when only one of them did. `platform_name` in `_icons.html` is
the macro, and the fallback is still Instagram for the reason the account
readers default to it.

### The public pages, and why they are not on GitHub

`GET /`, `/privacy`, `/terms`, `/tiktok/callback` and `/facebook/callback` are
served by `gateway/pages.py`. Every platform demands a privacy policy URL before
it will take an application, and TikTok additionally demands terms of service
and an official website. They were `docs/privacy.md` and `docs/terms.md` until
2026-08-27.

**They named every surface the account posts to until 2026-09-11, and now they
name none.** That rule made adding a destination an edit to three pages, which
was merely tedious. What broke it was a second identity: every platform holds
one privacy policy URL *per app*, one app now publishes for two identities, and
a policy naming the first covered neither the second nor any identity after it.

Generating the list from the registered destinations was the obvious fix and
the wrong one, because it would name both identities on a URL anyone can read,
which is the link `PROFILE.md` is gitignored to prevent. Naming none of them
covers all of them and adds nothing to cover the next. The pages still say
*which* four platforms, because a reviewer arriving from an app listing has to
be able to tell the policy covers the surface being reviewed.

`GATEWAY_CONTACT_EMAIL` is the last identifying string on them and it defaults
to the address that was hardcoded, because a privacy policy pointing at a
mailbox nobody reads is worse than one naming an account. A neutral alias
finishes it. That link is the weaker of the two in any case: an address ties
the service to the identity already openly tied to it, where a second handle
would tie two accounts to each other.

The two callbacks are on the same router for the same reason and are not legal
pages: **TikTok will not register an OAuth redirect URI that is not https**, so
that consent trip cannot land on a loopback listener. Facebook does allow a
localhost redirect while an app is in development, and the Page trip lands here
anyway, because the app that publishes these Reels is live and the page already
existed. Each prints the authorisation code and does nothing else. Neither
exchanges it, because the exchange needs the client secret and this service is
not told that until the account is registered at the end of the same trip.

**One template, two routes.** The wording is all that differs, so it is a
parameter rather than a second page drifting from the first. Two routes rather
than one shared `/oauth/callback`, because each platform holds its own URL in
its own developer portal and a URL a platform has on file is not something to
consolidate later.

- **TikTok will not accept a URL on a domain it cannot verify by DNS record**,
  and `github.com` can never be one. The field simply reads "This URL is not
  verified" and the form refuses to save. That is what moved them, not a
  preference for HTML.
- **One verification covers all four URLs, and it no longer has to cover the
  media.** A verified domain carries its subdomains, so the three documents and
  the OAuth callback need one record between them rather than one each. It used
  to carry the MP4 as well, because TikTok fetched it with `PULL_FROM_URL`;
  since 2026-08-28 the bytes are pushed, so the media does not depend on this
  record at all. See the URL properties bullet under the four destinations.
- **The router mounts unconditionally, unlike the admin panel.** The obvious
  home was `admin.public`, which already serves the one page that cannot require
  a login, but that router is only included when `GATEWAY_ADMIN_ENABLED` is on.
  Four platforms hold these URLs on file, and a legal page that 404s because a
  feature flag moved is worse than one nobody reads. `test_gateway_pages.py`
  pins it with the panel off.
- **The templates are the only copy.** The Dockerfile copies `gateway/` alone,
  so the image cannot see `docs/`; rendering markdown at runtime would put a
  parser in an image that carries no dependency it does not import, and keeping
  both would be two privacy policies drifting apart. `docs/privacy.md` and
  `docs/terms.md` are pointers now.
- **No script tags and no external stylesheet**, asserted rather than intended.
  These render for somebody who arrived from an app listing on an unknown
  device, and an asset on a third-party host is both a tracking vector on a
  privacy policy and a way for the page to become unstyled text in a few years.

### An account is a directory, and it is never guessed

`accounts/<name>/` holds the machine readable half of an identity: the per
account `.env`, `data/` for the cooldown store and the live token, and `ref/`
for the voice recording the clone is built from. Its run folders live under
`build/<name>/<date>/<slug>/`. `--account <name>` binds the process before
`get_settings()` is built, and since every stage already reads one `Settings`,
no stage signature changes.

- **There is no default and no resolve by count.** `--account`, or
  `REELSMITH_ACCOUNT` in the host `.env`, and neither one fails the run naming
  the accounts it could see. The gateway resolves an unnamed slot line to the
  single registered Instagram account, and a second account registering was
  enough to delete a working schedule at boot; that is F0, and the pipeline's
  version of the same shortcut publishes to the wrong audience, which nothing
  later undoes. A run that fails at startup costs a night.
- **The editorial half stays in one root `PROFILE.md`.** It already carries the
  shared rules at the top and one section per account, and its own template
  says everything not overridden inherits them. A file per directory would
  either duplicate the shared half, which is the drift this repo refuses
  everywhere else, or invent an include mechanism for markdown.
- **A `<date>/<slug>` argument keeps its shape.** `--resume`, `--publish` and
  `--enqueue` are resolved against `cfg.build_dir`, so they gain the account
  from `--account` rather than from the path, and `--recover` scans the same
  subtree and needs no account level of its own.
- **The cooldown store and the voice are per account and cannot be shared.**
  One `used_repos.json` between two accounts hands the second one a 30 day
  exclusion on every repo the first ever covered (F9). One cloned voice across
  two accounts meant to look unrelated is, per `PROFILE.md`, the strongest link
  between them.
- **Every gateway read says which account is asking.** `fetch_covered`,
  `fetch_rendered`, `fetch_results`, `fetch_queue` and `forget_rendered` all
  send `ig_user_id` now (F8). Unscoped they answered for every account, which
  was harmless while the Instagram row and the YouTube row were the same video,
  and with two accounts starves both out of the top of a stars-sorted result
  set.
- **`accounts/<name>` has to be a *directory* symlink on a host that keeps it
  on a share**, for the reason `data` always did: `StarHistory.save()` renames
  a temp file over its target, and that rename replaces a file symlink with a
  real file. `scripts/pod-setup.sh` links one per account.
- **There is no fallback to the single account layout any more**, since
  2026-09-12. `data_dir` used to return the root `data/` for an account whose
  directory had no `data/` yet, which kept a checkout mid migration reading
  the store it had. On the render host the second account had only an `.env`,
  so its first ranked episode run would have written `subject_pool.json` into
  that shared root store, which is F9. Now an account always gets
  `accounts/<name>/data/`, created on first use, no account selected has no
  data directory at all, and `--migrate-account` is gone with the fallback.
  **`data/.gitkeep` stays tracked on purpose**: `pod-setup.sh` marks it
  skip-worktree on the render host, and a pull that deletes a skip-worktree
  file refuses to run, which would leave that host on old code every night
  while the prompt carried on.

### A second account is not a second niche, and only one of them is built

`--account` gives a second account its own credentials, cooldown store, voice
and build subtree. It does not give it a different **subject**, and the
distance between those two is worth knowing before anything is promised.

`python main.py --new-account <name>` makes the directory, a `data/`, a `ref/`,
a `brand/` for the avatar and an `.env` of commented out lines. Every line is commented out on purpose: a
profile with a blank `IG_USER_ID` looks configured and fails at the first
publish, where one with nothing set fails at `require_instagram`, which says
what is missing and where to set it. It fills nothing in, because the voice
recording, the identity and the editorial section are all things only a person
can produce.

**A second account in the same niche works today.** A second niche does not,
and these are the measured reasons rather than a guess:

- **`VideoSpec.repo: RepoMeta` is the one real interface break.** It is
  required, and mirrored in `video/src/schema.ts`, so generalising it to a
  subject touches every stage. Nothing else in the models is niche specific.
- **`spec.repo` is read in exactly two places on the render side**, the
  `repo_card` branch of `SceneRenderer.tsx` and the `BrowserFrame` URL label.
  Verified 2026-08-26 and still true. A new niche needs one scene component and
  a label, not a redesign.
- **Reusable unchanged**: `tts.py`, `captions.py`, `spec.py`, `renderer.py`,
  `publisher.py`, `results.py`, `backfill.py`, the whole of `gateway/`, the
  scheduler, the cooldown tables and the insights sweep.
- **Not reusable**: `sources/github.py`, the discovery and ranking half of
  `pipeline/scraper.py`, and `SYSTEM_PROMPT` in `pipeline/scriptwriter.py`.

**The generalisation is deliberately not built yet, and that is a decision
rather than an omission.** The only second niche that exists is prototyped
outside the pipeline: `video/src/spinoff/` has its own Remotion entry point and
`tools/spinoff/voice.py` is a script rather than a stage, so nothing consumes a
`VideoSpec` in that shape. Generalising a required field for a consumer that
does not exist, whose shot kit has not met `SceneRenderer` yet, is inventing the
abstraction before the second case can argue with it. `PROFILE.md` also records
that niche's supply problem as open, which means the second case is not settled
enough to design against.

So the order is: settle the second niche's shape against the real renderer,
then break the interface once, with two real callers to check it. Not before.

**Registering a second Instagram account used to delete the first one's
schedule**, at boot, with one warning line describing a different symptom. Fixed
2026-08-26: the config slot sweep no longer runs while any slot line is
unresolved, because an account's absence from the config means "delete its rows"
and an unresolved line means "I could not work out whose these are". Put an
explicit `account=` on every `GATEWAY_SLOTS` line anyway, which is never
ambiguous and so is never subject to any of it. F0.

### Adding the third account is meant to be data, not code

The publishing half became account shaped on 2026-09-10, when the second
account needed it. The order is fixed by what produces what, the same way the
TikTok and Facebook runbooks are:

1. `python main.py --new-account <name>`, then fill `accounts/<name>/.env`.
   Every line starts commented out on purpose; a blank `IG_USER_ID` looks
   configured and fails at the first publish. **Set `BRAND=` now**, before any
   consent trip: every trip reads it, and it is what groups this identity's
   boards in the panel.
2. Claim the handles on every platform on the same day, since free handles are
   snipeable and the decision is what makes them worth taking.
3. One consent trip per destination, all four through one command:
   `uv run python scripts/authorise.py <platform> --account <name>`, for
   `youtube`, `tiktok`, `facebook` and `instagram`. The trip is what produces
   the account key, so nothing keyed on it can be written first. It registers
   with the gateway and writes the key into `accounts/<name>/.env` itself.
4. One `GATEWAY_SLOTS` line for the identity, reading `brand=<brand>`. That
   covers every platform it holds, now and later. Never rely on the single
   account fallback; that is F0.
5. Put `BRAND` and the ids on the render host, which is `sync-private.sh` and
   `ENV_PROJECTED_KEYS`.
6. `python main.py --account <name> --destinations` to check it, which reads
   both ends and is the only thing that can.

**Steps 3 to 6 were six manual copies before 2026-09-11 and the work was in
the copying rather than in the OAuth.** Three scripts with three argument
surfaces, none of which knew which `accounts/<name>/` a result belonged to, so
each one ended by printing an id to paste into two files and a ConfigMap. Two
of the three had no `--brand` at all. What that cost is written up under *One
identity, four destinations* above: a Page registered into a group of its own,
corrected by re-registering.

#### One consent trip, four platforms, and one line for the schedule

Built 2026-09-11, in `scripts/consent.py`, `scripts/authorise.py` and a
`brand=` token on a slot line. The four flows stay in their own files and are
deliberately not merged: Google's is the authorisation code flow with PKCE
behind a library, TikTok's and Facebook's are a browser trip landing on a page
the gateway serves, Instagram's is a paste. Those differ down to the error
messages, and one `authorise()` covering all four would be a switch statement
wearing an abstraction's clothes. What is shared is everything after the
credential.

- **`--account` is required on every trip**, which is the change the rest
  depends on. It is what lets a trip write the account key into
  `accounts/<name>/.env` rather than printing a line to copy. That paste is
  worth automating because forgetting it is silent: the fan-out skips a
  destination whose id is missing and queues the rest, so a key that never
  landed looks exactly like a night that meant to publish to three platforms.
- **The brand comes from `BRAND=` in the account's own `.env`, and is
  deliberately not defaulted from `--account`.** Those look interchangeable and
  are not. Account 1's directory is `nightlybuild` and every one of its gateway
  rows is grouped under `thenightlybuild`, so a default would have regrouped
  all of them on the next re-authorisation, which is the failure this file
  already records. Empty stays a real answer: nothing is sent, the gateway
  derives from the handle, and `upsert_account` leaves a stored brand alone.
- **`brand=` on a `GATEWAY_SLOTS` line covers every destination an identity
  holds.** One line where `account=` needs one per platform, written in a name
  somebody chose rather than four ids pasted out of four consent screens. The
  point is not brevity: a destination registered later joins that identity's
  schedule at the next boot, so adding a platform stops being an edit to a
  ConfigMap in the homelab repo. That is the coupling this file warns nothing
  checks, removed for every case except the first line per identity.
- **A brand naming no account freezes the slot sweep**, exactly as an
  unresolved unnamed line does, and for the F0 reason rather than out of
  caution. The sweep reads an account's absence from the config as an
  instruction to delete its slots, so a misspelt brand would otherwise delete
  every schedule in the database at boot, on a pod that comes up healthy. A
  line naming both `account=` and `brand=` is refused at parse time: that is
  two instructions rather than a narrowing.
- **A brand resolves to inactive rows too.** `active` is the per-destination
  kill switch and `publish_queued` already reads `active_accounts`, so a paused
  destination never fires whatever slots it holds. Filtering here instead would
  mean pausing something in the panel deleted its schedule at the next boot and
  un-pausing gave it none until the next rollout.
- **`GET /api/accounts` is the read that was missing.** Four registration
  routes wrote and nothing read back, and every other reader is scoped to one
  account id, so "did that consent trip happen" could only be answered by
  opening the panel on a machine holding a session cookie, or by publishing and
  seeing. It carries no token, secret or refresh token in any branch, because
  the pipeline's bearer token is a wider audience than the admin cookie.
- **`--destinations` is the only thing that reads both ends.** Setting up a
  destination is an id here and a registration there, either one alone does
  nothing, and the two failures are both silent: an id with no registration is
  a queued row nothing can publish, since the queue route checks that the media
  exists and never that the account does; a registration with no id is a
  destination the fan-out skips without a word. It also compares the account's
  `BRAND=` against what the gateway stored, which is the one check that catches
  a board in the wrong group before somebody opens the panel.
- **Instagram is a script now and is still a paste rather than a browser
  trip.** The full flow needs an `/instagram/callback` route, and that route is
  half the change: the other half is an `Exact` match in the homelab
  `httproute.yaml`. So the browser half is costed rather than absent, and
  everything after the token is already shared. The paste is still checked:
  `ig_refresh_token` refuses a short-lived token, which turns "you copied the
  wrong one" from a failure at the first publish into a refusal at the trip.

**Three things stopped being account 1 shaped**, and each was a place where one
account's arrangement had been mistaken for the design:

- **Instagram is a destination, not the spine of the fan out.**
  `_enqueue_run` used to queue the Reel first and exit non zero if that row was
  refused, so an account with no Instagram token could not use the queue at all
  even though its YouTube channel was registered and waiting. A second account
  reaches YouTube first every time, because a channel is one OAuth trip and an
  Instagram token is a Meta app. It now skips the leg it cannot fill, says so,
  and fails only when no destination at all took the video.
- **A queued row may have no link.** `QueueSubmission.link` was required, which
  quietly assumed every subject is a GitHub project with a URL. An account
  whose subject is a book has nothing to link, and the alternative to accepting
  the empty string is a row holding a URL somebody invented for it.
  `youtube_description` and `tiktok_title` drop the repo line rather than
  printing a label with nothing after it. A non URL is still refused.
- **`--adopt` is the seam for a video the pipeline did not render.** It writes
  `build/<account>/<date>/<slug>/` from a finished mp4 plus the sidecars beside
  it, so a hand made episode becomes an ordinary run and `--enqueue`,
  `--recover`, the queue, the slots, the fan out and the insights sweep need to
  know nothing about where it came from. The hook is a required argument rather
  than a default, because a row with no hook is dropped by the feedback loop
  and the only symptom is an account missing from its own history.

**What stays per account and must not be shared**: the cooldown store, the
voice reference, the build subtree, the brand and the slots. The reasons are in
the section above and none of them changed.

### Making a niche generate itself, which is the part that is still code

`--adopt` is what a second niche publishes through until this exists, and it is
deliberately not a substitute for it. The rule from the section above is
unchanged: settle the second niche's shape against the real renderer, then
break the interface once, with two real callers to check it. What is new is
that the second niche now has a settled format, two finished episodes and a
recovered script, so the shape it argues for can be written down:

- **`VideoSpec.repo: RepoMeta` becomes a subject.** Required, mirrored in
  `video/src/schema.ts`, and read in exactly two places on the render side.
  A subject carries a kind, a title, an optional URL, and the artefacts the
  shots are cut from. The niche specific payload hangs off the kind.
- **One source module per niche.** `sources/github.py` already implies the
  interface: yield candidates, score them, and produce a velocity signal.
  The second niche's is the Stanford Encyclopedia revision feed with Wikimedia
  pageviews as the fallback, artefacts from Commons `imageinfo` and text from
  Project Gutenberg. None of it is written.
- **One `SYSTEM_PROMPT` per niche**, since the seven step arc, the rule that
  the steps come from the source, and the plain words rule are the format
  rather than the account.
- **One shot kit per niche**, chosen by the subject's kind, so `SceneRenderer`
  stops being the only consumer and `video/src/spinoff/kit.tsx` stops being a
  prototype outside the pipeline.

#### Supply is answered, and the model proposes while the catalogue checks

Built 2026-09-10, in `pipeline/subjects.py`, `sources/sep.py` and
`sources/wikimedia.py`. `python main.py --account <name> --subjects` prints
tonight's ranking and commits the account to nothing.

- **The encyclopedia is a signal, not the pool.** `PROFILE.md` proposed the
  Stanford Encyclopedia's revision feed as the source. Measured against the
  live feed: 89 revisions in three months, 69 substantive, 18 about a person,
  10 about a person dead long enough to quote freely. That is one subject every
  nine days against a format that wants one a night, so a feed answering "what
  changed" was being asked "what exists". It scores like Hacker News does for
  account 1.
- **Wikidata is the catalogue.** About 1,100 long dead writers, philosophers,
  scientists, engineers and physicians at 60 sitelinks with a portrait, cached
  for a month because the answer moves at the speed of Wikidata editing rather
  than of news. At a 30 day cooldown that is years of supply.
- **Velocity is Wikipedia pageviews**, the last seven days against the eight
  weeks before them, and it needs no local history store. That is the one real
  difference from star velocity: Wikimedia publishes the daily series and
  GitHub publishes only today's count.
- **A ratio on a small base is noise wearing a signal's clothes.** The first
  live run put a printer with 64 views in a week at the top on a velocity of
  2.04, which is nine extra readers. Velocity is damped below `VELOCITY_FLOOR`,
  which is this niche's version of the damped stars per day proxy.
- **The model proposes and the catalogue checks, which is the whole answer to
  "why not just ask the AI".** A query cannot know that a printer's manual
  makes an episode and a syllabus entry does not; a model cannot be trusted
  about who said what, which is the one thing this account exists to be right
  about. So `propose` asks Claude for subjects the catalogue would never
  surface, and every name is then put through the same checks a catalogue
  subject passes: a real person on Wikidata, dead long enough, with public
  domain artefacts. Anything unconfirmed is dropped rather than corrected. The
  first live run returned eight and all eight survived: Moxon, Merian,
  Christine de Pizan, Paré, Ayrton, Ibn al-Haytham, Lind and Nansen, none of
  which the catalogue's own top 40 contains.
- **The proposals run with web search off, and the verification is what pays
  for that.** Researching eight names took past the 420 second timeout on the
  first attempt, to buy confidence Wikidata then provides for nothing. What
  research is genuinely needed for is the quote and the documented action, and
  that is the scriptwriter's call against the primary source.
- **Artefacts are public domain only and at least 1080 wide.** Narrower than
  what Commons allows, on purpose: a CC-BY file needs attribution, and
  attribution in a caption on four platforms is a promise this account cannot
  keep, so the licence filter is how it never owes one.
- **`pipeline/claude.py` is the CLI invocation, moved out of
  `scriptwriter.py`** when subject discovery became its second caller. The
  script errors stayed behind, because everything that catches them is talking
  about a script rather than about a CLI.

#### The script is written against the source, and the arc is in the model

`pipeline/episodes.py` and `EpisodeScript`, built 2026-09-10.
`python main.py --account <name> --episode` finds tonight's subject, writes the
episode and leaves `subject.json`, `episode.json` and `caption.txt` in the run
folder every other stage already reads. `--subject "<name>"` names one instead
of ranking, and it goes through the same Wikidata checks, so it cannot quietly
write an episode about somebody who died in 1994.

- **The arc is fields rather than instructions.** A field per beat, so a script
  that ends on an aphorism cannot satisfy the schema. The two beats that went
  missing longest while the format was being found, coming back to the viewer
  and the three steps, are exactly the ones a model drops when it is asked for
  a script about somebody, and they are required here.
- **Research is on for this call and off for discovery.** Wikidata checks a
  proposed subject afterwards; nothing checks a quote. So the model reads a
  primary source, and `source` is a required field naming it precisely enough
  that a viewer could find the same page. The first live run cited Project
  Gutenberg 72217, the section on justifying the mould in Moxon's *Mechanick
  Exercises*, 1683.
- **The ban on dashes and colons reaches the quote**, which is a real
  editorial cost taken knowingly. The burned in captions come from what is
  spoken, and a dash is invisible to a listener and clutter on screen. The way
  out is quoting the clause that carries the point, which is what a 45 second
  video wanted anyway, rather than rewriting the quotation.
- **A long line is split at its own punctuation, never rewritten.** One line is
  one shot, so the 36 word quotation the first live episode returned would have
  been an 11 second shot. It splits at the boundary nearest the middle rather
  than filling greedily, because greedy filling broke "mends on, on, on"
  between the second and third "on", which is the one place in that sentence a
  reader would never pause.

#### The render, and what a first generated episode got wrong

Built 2026-09-10. `--episode --render` stages the pictures, speaks the lines,
builds an `EpisodeSpec` and renders the `Episode` composition, which is
registered on `Root.tsx` beside `Reel` and `Cover`. It is public machinery with
no identity in it: the end card comes from `endcard_name`, `endcard_handle` and
`endcard_tagline` in the brand's settings on the gateway, which are empty in
this repo. `sync-private.sh` no longer projects the `ENDCARD_*` lines, because
an `.env` line would win over the brand.

**It ran end to end before any of the following was true**, which is the thing
worth remembering about it. A render that finishes is not a render worth
posting, and none of these would have failed a test that asked only whether an
mp4 appeared:

- **Commons answers in its own order.** `wm.artefacts` returned the API's page
  map, so the portrait a caller deliberately put first came back in the middle
  and the first episode opened on a map of Canaan while the voice talked about
  a mould for casting letters. The order asked for is restored now.
- **The picture has to be the thing being talked about.** A subject's Commons
  category is his maps, his coats of arms and a plaque on a wall. The script
  names its own primary source, so artefacts are ranked by title overlap with
  it, which is as far as a filename can answer the question. A subject whose
  source is named nowhere falls back to the category order.
- **Any 9:16 crop of a page photographed open is a narrow column of it.** That
  is a fine close up and a terrible first look, so the first shot on a
  landscape artefact shows the whole of it and the shots after it are details.
  Establish, then detail.
- **A contained artefact sits high, not centred.** Centring left an empty band
  above and below in equal measure, and the band below is where the words go,
  so the one above was the third of a vertical frame the reel side already
  learned not to waste.
- **The hook needs the same scrim every other line has.** Without one it sat
  straight on engraved hatching, unreadable at the one moment the format cannot
  afford to be.
- **The citation on screen ends on a whole clause.** `Episode.tsx` sliced
  `source` at 90 characters, and the first source written to be findable (which
  printing, which scan) went out reading "IN THE ENGLI", on the one element this
  account exists to get right. `episodespec.short_source` now ends it at the
  last sentence or clause break that fits, or the last word, and the full text
  stays in `episode.json`. Episodes queued before 2026-09-13 keep the cut.
- **An episode is not a reel and cannot use its bitrate.** A reel is flat
  colour and syntax highlighted text where the default CRF keeps glyph edges
  clean. An episode is a photograph with grain over it, where every frame
  differs from the last in a way h264 cannot predict: the first render was
  185 MB for 40 seconds against about 10 MB for a reel. `EPISODE_CRF` is 28,
  which puts a 47 second episode at about 31 MB. **24 was tried first and is
  the trap**: it landed the same video at 58 MB, which clears TikTok's 64 MB
  single chunk cap by ten percent and would not clear it at fifty seconds, and
  that failure arrives at publish, on a queued row, days later. Past 55 MB the
  renderer says so rather than leaving it to be discovered.
- **The prune took a prototype's asset with it.** `cv-voice.wav` matched
  `STAGED_ASSET_RE` and the first generated render deleted it.
  `PROTECTED_PREFIXES` is what stops that; the prototypes' scans are the only
  copy outside a backup. Runs stage under `staged/` now, so the root sweep
  that could reach them exists only for the old flat files, and the guard
  stays until that sweep does not.
- **A resumed episode restages its pictures.** `artefacts.json` outlives the
  staging it describes, so `_render_episode` copies each file back from
  `artefacts/` in the run folder, and stages from Commons again for a folder
  written before those copies were kept.

**What is still a judgement rather than a rule** is the shot kit itself. The
crops step through a fixed ladder of scales and anchors, deterministically, so
a re-render is the same video and nothing is framed by rolling dice. Whether
that reads as edited or as automatic is the question to answer by watching one,
and it is the last thing here that a test cannot settle.

### The nightly run is not in this repo

The 02:00 run on the Linux host is a scheduled agent session whose whole
behaviour is one prompt,
held outside git, so looking for the schedule in this checkout finds nothing
and editing this checkout cannot change what fires tonight. Anything about it
that is worth knowing has to be written down here instead, which is what this
section is.

- **`--all-accounts` is the one nightly for every identity**, since
  2026-09-13. It binds each account in `accounts/` in turn and does what its
  brand's settings on the gateway say: `pipeline=reel` is snapshot, a batch of
  `batch` to `max_queue`, recover; `pipeline=episode` is one ranked episode if
  the queue has room, recover. Recover runs whatever happened before it, and
  one account failing never stops the next. Each account opens and closes a
  run on `/api/runs`, which is what `reelsmith_last_run_timestamp` reads.
  `--plan` reads settings and queues and spends nothing, and is the check to
  run before a schedule is switched to it. A cadence change is a
  `--brand-settings push`, not an edit to a prompt.
- **The prompts were switched on 2026-09-13 and the render host no longer
  names an account.** The 02:00 session runs `main.py --all-accounts` and the
  05:00 sweep loops `--account <name> --recover --approve` over `accounts/`;
  the previous prompts sit beside them as `*.json.bak-20260913`. The first
  night ran clean (both brands reported to `/api/runs`), and
  `REELSMITH_ACCOUNT` in the render host's `.env` was then commented out, with
  a mode 600 backup beside it. A single run still needs `--account` or that
  variable, and without either fails at startup naming the accounts it could
  see: a night lost is recoverable and a Reel posted to the wrong audience is
  not. `pod-setup.sh --check` reports it as optional for the same reason.
- **`--recover` queues episode folders as well**: `subject.json` and
  `episode.json` stand in for `repo.json` and the script, and a subject on the
  brand's cooldown is skipped. `--episode --render --approve` queues armed, and
  a ranked `--episode` asks the ceiling before paying for a script.
- **It arms what it renders.** The nightly enqueues with `--approve`, so a
  finished Reel goes straight into the gateway's schedule and the next free
  slot publishes it. The alternative was a draft, which waits for somebody to
  watch it, and a draft queued at 02:00 waits until somebody remembers it
  exists. A slot drains a queue faster than anyone reliably reviews one.
- **It renders three a night against two slots, up to a queue of six.**
  `--batch 3 --max-queue 6`, and the surplus is the point: the queue is meant
  to sit about three days deep so a night that produces nothing is absorbed
  rather than showing up as a gap on the feed. A power cut, a wedged pod, or two
  scripts that both trip the dash validator then costs the account nothing.
  Because `--max-queue` clamps the batch to the room left, most nights render
  one and stop on their own.

  **It was `--batch 4 --max-queue 10` until 2026-08-27**, when Instagram went
  from three posts a day to one and ten stopped meaning three days, and
  `--batch 2 --max-queue 3` from then until 2026-09-10, when the account went
  back to two posts a day. The numbers
  are a function of the cadence and have to move with it, which is the thing to
  remember rather than either pair of numbers.
- **One render feeds every destination.** `--enqueue` and `--recover` make an
  Instagram row, a YouTube row, a TikTok row and a Facebook row from the same
  MP4, uploaded once, so the nightly needs no second render and no extra step to
  keep four surfaces fed. It is driven by `YOUTUBE_CHANNEL_ID`,
  `TIKTOK_OPEN_ID` and `FACEBOOK_PAGE_ID` in the render host's `.env`, and
  without one of them the fan-out skips that destination silently and queues the
  rest. The id is all that host needs: the gateway holds the credentials, so no
  Google, TikTok or Page secret reaches the machine that renders. All three ids
  are in `ENV_PROJECTED_KEYS` in `scripts/sync-private.sh`, and a new one that
  is not reads as a destination the render host quietly skips.
- **All four destinations get the same `out.mp4`, since 2026-08-28.** One
  render, four rows, one upload, and no per platform cut of anything. It is
  what the fan-out was always meant to be and was true of three of the four;
  the exception was YouTube.
- **YouTube used to get a second render and no longer does.** `out-no-cta.mp4`
  stopped at `ctaFromFrame` and closed on the README hero, because "follow"
  points a YouTube viewer at a button that surface calls subscribing. It was
  removed on 2026-08-28 along with `renderer.render_without_cta`,
  `_scenes_ending_on_hero` and `renderer.restage_spec_assets`, which existed
  only to serve it. **The wrong word on YouTube is accepted rather than
  overlooked**, and the decision that settles it is a decision about the ending
  of the video itself, deliberately deferred until the queue standing behind it
  has drained. Do not reintroduce a per platform render to fix it; change the
  ending once, for every surface.

  What that removal cost, if it is ever wanted back: it lives in the history of
  `pipeline/renderer.py` and `tests/test_renderer.py`, and it is a second
  Remotion run of about the same length as the first, at enqueue rather than at
  render. `spec.showFollowCta` and `spec.ctaFromFrame` are still on the model
  and still read by `Reel.tsx`, so the video half of it is intact; nothing sets
  `showFollowCta` false today.

  It also took a footgun with it. `video/public/` is staging and a run used to
  prune every other slug on its way in, so a spec's assets survived exactly
  until the next video rendered, and a second render at enqueue time found them
  gone. Since 2026-09-12 a run deletes its own staging when it finishes, which
  leaves a finished `video.json` pointing at nothing just the same. That
  failed silently and shaped like a partial success, a `RenderError` reading as
  "no trimmed version" and the caller falling back to the full video, which is
  how the first two Shorts of a three video batch went out with the Instagram
  ask on 2026-08-27. **Anything that re-renders a finished `video.json` has to
  restage first**, and there is now nothing in the repo that does.
- **The copy still differs per platform, and that half is unchanged.**
  `youtube_description` takes the ask out and names the repo, `tiktok_title`
  folds the same ask into TikTok's one field, and Facebook takes the Instagram
  caption verbatim, so there is deliberately no `facebook_description`: a
  function that returns its argument is a place for the two to drift apart
  later for no reason. **A description costs no render**, which is why it did
  not follow the video into being shared: it is the one place left where the
  ask can still be phrased for the surface it lands on, and dropping it would
  make YouTube worse rather than more consistent. Say so in the code rather
  than letting it be whichever variable was nearest.
- **A Short from before 2026-08-28 may point at either file.** Eighteen of the
  twenty six pending YouTube rows already pointed at the Instagram video, eight
  had published that way, and the rest carry the cut. Nothing in the API
  changes a row's video and the only lever is a hand written `UPDATE` of
  `video_name` against the live database, so the queue was left exactly as it
  stood, twice: once on 2026-08-27 and again here. Neither shape in that queue
  is a sign anything regressed.
- **`--max-queue` counts the Instagram queue only.** YouTube drains one a day
  against Instagram's three, so its queue grows by design, and a third queue
  draining at its own rate does not change that reasoning. Counted in the
  ceiling either would climb past `--max-queue` on its own and pin the batch at
  zero renders, permanently, with every component still reporting healthy. The
  ceiling asks whether the feed is stocked far enough ahead, and the feed is
  Instagram.
  It counts distinct videos in `draft` or `approved`, trials left out.
- **The ceiling read 0 from the 200th post on, until 2026-12-25.**
  `GET /api/queue` returned the oldest 200 rows per account, so on a long lived
  account every row it sent was already published. The batch never stopped and
  a video went out about 13 days after it was made. The route now sends every
  row and says `complete`; `?state=` (repeatable) narrows it. A pipeline that
  gets 200 rows or more without `complete` is talking to an older gateway and
  reports the count as unknown, which refuses the batch.
- **Cancelling is the only review left.** Nothing reads the script before it
  goes live. The validators still catch dashes and hype vocabulary; they cannot
  catch a claim that is wrong about the project. Cancelling in the admin UI
  before the slot fires is the veto, and `--unmark <owner/repo>` afterwards, so
  a bad video does not also burn its repo for 30 days.
- **`--snapshot` runs first and unconditionally**, ahead of any render, because
  velocity is 55 percent of the ranking score and a missing day cannot be
  backfilled. The `--max-queue` ceiling stops the batch before discovery would
  have recorded anything, so a quiet night still has to take the snapshot.
- **The ceiling stopping the batch is the normal outcome**, not a failure to
  investigate and not something to compensate for by rendering by hand.
- **The batch is not guaranteed to reach its own last step.** It runs inside
  the verksted session container, which is capped at 12 GiB (it was 8 GiB
  when this happened), and chatterbox holds about 4 GiB while it speaks
  against a baseline that climbs through a batch. On 2026-08-14 the third
  video's TTS crossed the limit at 02:33, the
  OOM killer took the container, and with it the batch, the session, and
  `/tmp/nightly.log`. One finished video survived because it was already on
  disk; a script that had been researched and paid for did not get used.
- **A render host missing its node deps fails every video and looks like a
  quiet night.** `video/node_modules` went away when the pod was recreated on
  2026-09-07, and the three nights after it each wrote a script and a voiceover
  and produced nothing, because the Remotion check is the last step of five.
  Nothing alerted: every metric the gateway has starts at the queue, so a host
  rendering nothing is indistinguishable from one where `--max-queue` stopped
  the batch, which this file calls the normal outcome. It surfaced as views
  decaying a week later, once the queue drained to empty. `_ensure_node_deps`
  runs `npm ci` itself now rather than naming the command, since the thing it
  is protecting has already been paid for by the time it runs. **The class of
  failure it cannot fix is the one to watch**: anything that makes the render
  host stop producing is invisible here until the feed goes dark days later.
- **So queueing is `--recover`, not a list of `--enqueue` lines.** The nightly
  ends with `--recover --approve --max-queue 6`, which sweeps the last two
  days of build folders and finishes whatever each one still owes. It is what
  makes the run idempotent: interrupted anywhere, the next pass picks the work
  up rather than abandoning it. `queued.json`/`published.json` make it safe to
  run twice, a dot in a folder name keeps it away from a render a human moved
  aside, and it never writes a script, so a folder holding only `repo.json` is
  reported and left for discovery to decide about.
- **A second session runs the same sweep at 05:00**, because the failure being
  covered is the one that kills the session that would otherwise recover from
  it. A morning with nothing to recover is silent; one that recovers something
  reports "attention", since the video is safe but the night was not.
- **The batch log lives in `build/`, not `/tmp`.** The container restart that
  makes the log worth reading is the same event that deletes it.
