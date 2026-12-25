"""SQLite, one file, no ORM.

At this scale the honest storage is a single file on a PVC. Postgres is the
migration path the day this needs a second replica, and nothing here makes that
hard: the queries are plain SQL and the only SQLite-specific thing is the
`user_version` pragma used for migrations.

Two decisions worth knowing about:

- **Times are ISO 8601 strings in UTC**, not SQLite timestamps. They survive a
  dump, they sort correctly as text, and they come back as the same string that
  went in, which matters when the thing you are debugging is a 24 hour window.
- **`comments_handled` is a claim table, not a log.** A row appears *before*
  the private reply is sent. See `conversations.claim_comment` for why that
  direction is the safe one.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite

log = logging.getLogger(__name__)

SCHEMA_VERSION = 26

# One statement block per version. To change the schema, append a new entry and
# bump SCHEMA_VERSION; never edit an entry that has shipped.
_MIGRATIONS: tuple[str, ...] = (
    """
    CREATE TABLE accounts (
        ig_user_id        TEXT PRIMARY KEY,
        username          TEXT NOT NULL DEFAULT '',
        access_token      TEXT NOT NULL,
        token_expires_at  TEXT,
        token_refreshed_at TEXT,
        -- active gates the poller. dm_enabled gates every outbound message and
        -- is the kill switch: flipping it stops the account talking without
        -- touching the webhook subscription, so nothing has to be re-approved
        -- to turn it back on.
        active            INTEGER NOT NULL DEFAULT 1,
        dm_enabled        INTEGER NOT NULL DEFAULT 1,
        created_at        TEXT NOT NULL
    );

    CREATE TABLE posts (
        media_id      TEXT PRIMARY KEY,
        ig_user_id    TEXT NOT NULL,
        keyword       TEXT NOT NULL,
        link          TEXT NOT NULL,
        registered_at TEXT NOT NULL,
        last_polled_at TEXT
    );
    CREATE INDEX posts_by_account ON posts (ig_user_id, registered_at);

    CREATE TABLE comments_handled (
        comment_id  TEXT PRIMARY KEY,
        media_id    TEXT NOT NULL,
        ig_user_id  TEXT NOT NULL,
        igsid       TEXT,
        claimed_at  TEXT NOT NULL,
        replied_at  TEXT,
        failure     TEXT
    );

    CREATE TABLE conversations (
        igsid           TEXT NOT NULL,
        ig_user_id      TEXT NOT NULL,
        media_id        TEXT,
        state           TEXT NOT NULL,
        last_inbound_at TEXT,
        link_sent_at    TEXT,
        nudges_sent     INTEGER NOT NULL DEFAULT 0,
        follow_checks   INTEGER NOT NULL DEFAULT 0,
        created_at      TEXT NOT NULL,
        updated_at      TEXT NOT NULL,
        PRIMARY KEY (igsid, ig_user_id)
    );
    """,
    # v2. Conversion was a property of the person, so `converted` was a dead
    # end: a returning commenter got the private reply and then silence,
    # because one conversation row per person cannot represent "converted on
    # post 1, still waiting on post 2". Which failed the most engaged part of
    # the audience while every counter looked healthy.
    #
    # A delivery is now per person and per post. `conversations` keeps only the
    # live state.
    """
    CREATE TABLE deliveries (
        igsid      TEXT NOT NULL,
        ig_user_id TEXT NOT NULL,
        media_id   TEXT NOT NULL,
        sent_at    TEXT NOT NULL,
        PRIMARY KEY (igsid, ig_user_id, media_id)
    );

    -- Backfill, so nobody who already has a link is sent it a second time the
    -- moment this ships.
    INSERT OR IGNORE INTO deliveries (igsid, ig_user_id, media_id, sent_at)
    SELECT igsid, ig_user_id, media_id, COALESCE(link_sent_at, updated_at)
    FROM conversations
    WHERE link_sent_at IS NOT NULL AND media_id IS NOT NULL;
    """,
    # v3. Meta's one-reply-per-comment rule is per comment, not per person, so
    # someone who writes "SEND" and then "send pls" on the same Reel was owed
    # two private replies and got two identical DMs. The commenter's id lets
    # the second one be declined.
    #
    # Kept separate from the IGSID on the same row on purpose: they are
    # different id spaces. `author_id` is who wrote the comment,
    # `igsid` is who the DM went to, and only Meta knows they are the same
    # person.
    """
    ALTER TABLE comments_handled ADD COLUMN author_id TEXT;
    CREATE INDEX comments_by_author ON comments_handled (media_id, author_id);
    """,
    # v4. The scheduled queue. The render host builds a batch and pushes it
    # here; this service publishes them on a schedule, so nothing on the machine
    # that rendered is needed once the video is uploaded.
    #
    # `queued_posts.state` is a claim, in the same sense `comments_handled` is:
    # the move to `claimed` is committed before the first Graph call, so a crash
    # mid-publish leaves a row that is visibly stuck rather than one a retry
    # turns into a second identical Reel.
    #
    # `slot_fires` is the other half of that. A slot fires at most once per
    # local date, and the primary key is what enforces it across restarts,
    # concurrent ticks and a clock that steps backwards.
    """
    CREATE TABLE queued_posts (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        ig_user_id     TEXT NOT NULL,
        state          TEXT NOT NULL,
        -- Filenames under covers_dir rather than URLs: the public base URL can
        -- change (it did once already) and a stored absolute URL would rot.
        video_name     TEXT NOT NULL,
        cover_name     TEXT,
        caption        TEXT NOT NULL DEFAULT '',
        repo_full_name TEXT,
        keyword        TEXT NOT NULL,
        link           TEXT NOT NULL,
        -- Set to pin one post to a wall-clock time instead of the next slot.
        slot_override  TEXT,
        position       INTEGER NOT NULL DEFAULT 0,
        container_id   TEXT,
        media_id       TEXT,
        permalink      TEXT,
        attempts       INTEGER NOT NULL DEFAULT 0,
        failure        TEXT,
        created_at     TEXT NOT NULL,
        published_at   TEXT
    );
    CREATE INDEX queued_by_state ON queued_posts (ig_user_id, state, position, id);

    CREATE TABLE schedule_slots (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        ig_user_id TEXT NOT NULL,
        -- Local wall-clock time plus an IANA zone, not a UTC offset. Storing
        -- the offset would move the slot by an hour every DST change.
        hour       INTEGER NOT NULL,
        minute     INTEGER NOT NULL,
        tz         TEXT NOT NULL DEFAULT 'UTC',
        -- Plus or minus this many minutes, so the account does not post at
        -- exactly the same second every day. Derived per date, never rolled.
        jitter_minutes INTEGER NOT NULL DEFAULT 0,
        -- Comma separated ISO weekdays (1=Monday). Empty means every day.
        days       TEXT NOT NULL DEFAULT '',
        active     INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL
    );
    CREATE INDEX slots_by_account ON schedule_slots (ig_user_id, active);

    CREATE TABLE slot_fires (
        slot_id    INTEGER NOT NULL,
        local_date TEXT NOT NULL,
        claimed_at TEXT NOT NULL,
        queued_id  INTEGER,
        PRIMARY KEY (slot_id, local_date)
    );
    """,
    # v5. Where a slot came from. Config-declared slots are replaced wholesale
    # on every boot, so the UI has to know not to offer edits that the next
    # rollout would silently undo.
    """
    ALTER TABLE schedule_slots ADD COLUMN source TEXT NOT NULL DEFAULT 'ui';
    """,
    # v6. What a published Reel actually did. Until now the service could say
    # a post went out and nothing about whether it worked, so the only way to
    # judge a video was to open the app.
    #
    # One row per media per day, not one row per media. A Reel's numbers keep
    # climbing for days after it publishes, and a single mutable row would
    # answer "how is it doing" while making "was the 19:20 slot better than
    # 08:10" unanswerable forever. The cost of keeping the history is a few
    # hundred bytes a post a day.
    #
    # `fetched_on` is a local date string rather than a timestamp because the
    # question it serves is "do we already have today's reading", and a day is
    # the resolution Meta updates these at anyway.
    """
    CREATE TABLE insights (
        media_id   TEXT NOT NULL,
        ig_user_id TEXT NOT NULL,
        fetched_on TEXT NOT NULL,
        views      INTEGER NOT NULL DEFAULT 0,
        reach      INTEGER NOT NULL DEFAULT 0,
        likes      INTEGER NOT NULL DEFAULT 0,
        comments   INTEGER NOT NULL DEFAULT 0,
        saved      INTEGER NOT NULL DEFAULT 0,
        shares     INTEGER NOT NULL DEFAULT 0,
        fetched_at TEXT NOT NULL,
        PRIMARY KEY (media_id, fetched_on)
    );
    CREATE INDEX insights_by_account ON insights (ig_user_id, fetched_on);
    """,
    # v7. Whether anyone watched, which none of v6's six columns can answer. A
    # view counts a viewer who left after half a second exactly like one who
    # watched to the end, so an account can read those numbers all week and
    # never learn that the average viewer leaves at five seconds of a twenty
    # six second video. Measured by hand across the first seven posts on
    # 2026-08-02, that was the case on every one of them.
    #
    # `skip_rate` is the share who scrolled past inside the first three
    # seconds, so it scores the hook on its own, separately from everything
    # after it. It is REAL because Meta returns 64.2, and the tenth is the
    # digit a change would first show up in.
    """
    ALTER TABLE insights ADD COLUMN avg_watch_ms   INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE insights ADD COLUMN total_watch_ms INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE insights ADD COLUMN skip_rate      REAL    NOT NULL DEFAULT 0;
    """,
    # v8. A Reel posted by hand through the app leaves no trace here at all,
    # and the feedback loop cannot see what it never registered. One of the
    # first seven was posted that way, and it happens to be one of only two
    # whose hook was not the formula the loop is meant to argue the account out
    # of, so its absence cost more than a seventh of the evidence.
    #
    # Registering it after the fact needs two things this table could not say.
    #
    # `published_at`, because `registered_at` stood in for it, and for a
    # backfill that is the moment somebody noticed rather than the moment the
    # post went out. Nullable, so every row written before this keeps meaning
    # what it meant.
    #
    # `poll_comments`, because registering a post is also what arms the comment
    # poller, and arming it on a post published days ago means replying to
    # comments whose authors have long since moved on. Measurement and the DM
    # funnel were the same act until here; a backfill wants only the first.
    """
    ALTER TABLE posts ADD COLUMN published_at  TEXT;
    ALTER TABLE posts ADD COLUMN poll_comments INTEGER NOT NULL DEFAULT 1;
    """,
    # v9. A Reel that exists on the Mac but was never queued is invisible here,
    # so discovery ranks its repo again the next morning and the batch spends a
    # script, a voiceover and a render rebuilding a video already sitting on
    # disk. `firecrawl/anydoc` was built twice on consecutive days that way, and
    # the second time was a batch that had just been told to avoid duplicates.
    #
    # A table of its own rather than another `queued_posts` state. A render has
    # no uploaded media, no slot, no keyword and no link, so it would be a queue
    # row with all of those null, and the scheduler, `_prune_media` and
    # `live_media_names` would each need to learn to skip it. The queue's
    # invariant is that every row in it is publishable; this is the cheaper
    # half of the promise.
    #
    # Deliberately weaker than a commitment. `covered_repos` reports it so
    # discovery stops rebuilding, but rendering still starts no cooldown, and
    # `--unmark` deletes the row so a rejected video costs nothing, which is the
    # rule the whole build step is designed around.
    #
    # `ig_user_id` is blank when the Mac has no account configured, so the
    # primary key gives one row per repo per account and a re-render upserts.
    """
    CREATE TABLE rendered_repos (
        repo_full_name TEXT NOT NULL,
        ig_user_id     TEXT NOT NULL DEFAULT '',
        run_folder     TEXT NOT NULL DEFAULT '',
        rendered_at    TEXT NOT NULL,
        PRIMARY KEY (repo_full_name, ig_user_id)
    );
    """,
    # v10. A second destination. Publishing a Short reuses the queue, the
    # slots, the two claims and the admin UI unchanged, because none of that is
    # Meta-specific: only the publish call itself is. What it needs is for an
    # account row to be able to say which destination it is.
    #
    # `ig_user_id` becomes an opaque account key rather than a Meta id, and on
    # a YouTube row it holds the channel id. The name now lies on some rows,
    # which is worth less than renaming a column across every query, index,
    # template and test in the same change that adds the feature. A rename to
    # `account_id` is a clean and purely mechanical follow-up.
    #
    # `access_token` stays NOT NULL and is empty on a YouTube row. Dropping the
    # constraint means rebuilding the table in order to express an absence that
    # `platform` already expresses.
    #
    # The credentials get a table of their own rather than more nullable
    # columns on `accounts`. Meta's shape is one token plus an expiry; Google's
    # is a client pair plus a refresh token that does not expire on a clock,
    # and one table holding both would be half null on every row.
    """
    ALTER TABLE accounts ADD COLUMN platform TEXT NOT NULL DEFAULT 'instagram';

    CREATE TABLE youtube_credentials (
        channel_id    TEXT PRIMARY KEY,
        client_id     TEXT NOT NULL,
        client_secret TEXT NOT NULL,
        -- Google refresh tokens do not expire on a clock the way Meta's 60 day
        -- ones do, so there is no refresher loop for these and no expiry to
        -- store. Access tokens last an hour and are minted per publish.
        refresh_token TEXT NOT NULL,
        created_at    TEXT NOT NULL
    );
    """,
    # v11. A title, which Instagram has no concept of and YouTube requires.
    #
    # Built on the Mac and stored, rather than derived here. `strip_written_cta`,
    # the wording rules in PROFILE.md and the hook the scriptwriter already caps
    # at 60 characters all live over there, and a gateway that reconstructed a
    # title would be a second place for the same copy to drift. Empty on an
    # Instagram row, where nothing reads it.
    """
    ALTER TABLE queued_posts ADD COLUMN title TEXT NOT NULL DEFAULT '';
    """,
    # v12. Which version of the rules wrote the script that is in this video.
    #
    # `pipeline/results.py` has fingerprinted every run since it was written,
    # as a git commit plus a digest of the prompt and the knobs, and wrote it
    # into `recipe.json` in the run folder. The numbers are here and the recipe
    # was over there, and the only join between them was the repo name against
    # a build folder on whichever machine happened to be asking. That is wrong
    # rather than merely absent once more than one machine renders: the Mac
    # holds an old local run for a repo the pod rebuilt and queued, so the join
    # answers with a recipe from a checkout that never made this video.
    #
    # Dates cannot stand in for it. The queue runs three days deep by design,
    # so a post published today was made from whatever the code said up to a
    # week ago, and eight changes landing in one evening are indistinguishable
    # from the four videos already queued when they landed.
    #
    # Empty on every row written before this, and on a post published straight
    # from the Mac with `--publish`, which leaves no queue row at all. Empty
    # means "before recipes" and is not comparable to anything, which is the
    # honest answer rather than a guess.
    """
    ALTER TABLE queued_posts ADD COLUMN recipe TEXT NOT NULL DEFAULT '';
    """,
    # v13. The hook that was on the video, for the same reason as v12 and with
    # a sharper failure than v12 had.
    #
    # The feedback loop shows the scriptwriter what this account's own openings
    # scored, and it found the hook by looking up the repo name in a local
    # build folder. On a machine that did not render the video that answers
    # confidently and wrongly: the Mac holds
    # `build/2026-08-08/ultraworkers-claw-code/`, a script that was never
    # rendered, while the pod built and queued that repo on 2026-08-17, so the
    # loop was told "Anthropic shipped its coding agent's source by mistake"
    # scored 63.6 percent when that hook has never been on a video.
    #
    # A wrong recipe misleads somebody reading a table. A wrong hook is fed
    # into the prompt that writes tomorrow's script, so the loop argues from
    # evidence that does not exist. That is worse than having no loop.
    #
    # It also decides whether a post counts at all. The join needed a local run
    # folder to produce a hook, so the thirteen Reels rendered on the pod were
    # missing from the loop entirely on the Mac. Carried here, a post reaches
    # the loop from anywhere.
    """
    ALTER TABLE queued_posts ADD COLUMN hook TEXT NOT NULL DEFAULT '';
    """,
    # v14. Why this repo was chosen, alongside the record that it was rendered.
    #
    # `score_candidates` splits the score into velocity, stars, Hacker News and
    # README quality, then multiplies by the cooldown and theme penalties, and
    # writes the lot into `repo.json` in the run folder. It has never left the
    # machine that ranked, so the one question the panel could not answer was
    # the one asked most often: why does discovery keep landing on the same
    # corner of GitHub.
    #
    # On `rendered_repos` rather than `queued_posts` because a score is a
    # property of the pick, not of the post. A repo is scored once and may be
    # rendered without ever being queued, which is exactly the row worth
    # explaining.
    #
    # Stored as the JSON the pipeline already produces rather than as columns.
    # The weights are config and have changed twice; a column per component
    # would need a migration each time and would still not say what the weights
    # were on the day. Nothing here queries inside it.
    """
    ALTER TABLE rendered_repos ADD COLUMN score REAL NOT NULL DEFAULT 0;
    ALTER TABLE rendered_repos ADD COLUMN score_breakdown TEXT NOT NULL DEFAULT '';
    """,
    # 15. `ig_user_id` becomes `account_id`, everywhere it means "which account".
    #
    # The column was named when there was one platform and it held a Meta user
    # id on every row. It now holds a YouTube channel id on some, and it will
    # hold a TikTok open id on others, so the name is wrong on two thirds of the
    # rows it is about to carry and reads as a bug to anyone who has not been
    # told otherwise. F10.
    #
    # No behaviour and no data movement. SQLite's RENAME COLUMN rewrites the
    # indexes that reference it, so `posts_by_account`, `queued_by_state`,
    # `slots_by_account` and `insights_by_account` need nothing of their own.
    #
    # `gateway/graph.py` and `gateway/publisher.py` keep calling their parameter
    # `ig_user_id`, deliberately. At that point the value is being handed to
    # Meta as an Instagram user id, which is exactly what it is, and the two
    # names mark the boundary between the account key and one platform's id
    # for it.
    """
    ALTER TABLE accounts         RENAME COLUMN ig_user_id TO account_id;
    ALTER TABLE posts            RENAME COLUMN ig_user_id TO account_id;
    ALTER TABLE comments_handled RENAME COLUMN ig_user_id TO account_id;
    ALTER TABLE conversations    RENAME COLUMN ig_user_id TO account_id;
    ALTER TABLE deliveries       RENAME COLUMN ig_user_id TO account_id;
    ALTER TABLE queued_posts     RENAME COLUMN ig_user_id TO account_id;
    ALTER TABLE schedule_slots   RENAME COLUMN ig_user_id TO account_id;
    ALTER TABLE insights         RENAME COLUMN ig_user_id TO account_id;
    ALTER TABLE rendered_repos   RENAME COLUMN ig_user_id TO account_id;
    """,
    # 16. TikTok credentials.
    #
    # A table rather than more nullable columns on `accounts`, for the same
    # reason `youtube_credentials` is one: Meta's shape is a token plus an
    # expiry, Google's is a client pair plus a refresh token with no clock, and
    # this is a client pair plus a refresh token that **has** a clock and is
    # **rewritten on every use**. One table holding all three would be two
    # thirds null on every row.
    #
    # `refresh_expires_at` is the column neither of the others needs. TikTok's
    # refresh token lasts 365 days and rotates on every refresh, so a dropped
    # write is not a bad day, it is an account that cannot be recovered without
    # a browser. `refreshed_at` exists so a refresher that has quietly stopped
    # shows up as a stale date rather than only when the year runs out.
    """
    CREATE TABLE tiktok_credentials (
        open_id            TEXT PRIMARY KEY,
        client_key         TEXT NOT NULL,
        client_secret      TEXT NOT NULL,
        refresh_token      TEXT NOT NULL,
        refresh_expires_at TEXT NOT NULL DEFAULT '',
        refreshed_at       TEXT NOT NULL DEFAULT '',
        created_at         TEXT NOT NULL
    );
    """,
    # 17. Which platform a reading came from.
    #
    # The `insights` columns are Meta's REELS metric names and the sweep was
    # Instagram only, so a YouTube post has never appeared in this table and a
    # TikTok one never could. Storing them is worth doing; feeding them to the
    # scriptwriter is not, and this column is what keeps those two questions
    # apart. F5.
    #
    # `views`, `likes`, `comments` and `shares` fit what `/v2/video/query/`
    # returns. `reach`, `saved`, `avg_watch_ms`, `total_watch_ms` and
    # `skip_rate` stay 0 and mean "not measured on this platform", which is the
    # same distinction `PastPost` already draws by carrying saves and shares as
    # None rather than 0.
    #
    # Defaulted rather than backfilled: every row that already exists is
    # Instagram's, because nothing else could ever have written one.
    """
    ALTER TABLE insights ADD COLUMN platform TEXT NOT NULL DEFAULT 'instagram';
    """,
    # 18. When a row was claimed, so a claim that never finished can be seen.
    #
    # `claimed` is held for one publish attempt and is deliberately never swept
    # back automatically, because Meta may have accepted the post. That is still
    # right. What was missing is any way to tell a claim held for ninety seconds
    # from one held for nine days: the state carries no time of its own, and
    # `created_at` is when the row was enqueued, which for a queue meant to sit
    # three days deep says nothing about the attempt.
    #
    # A process death between creating the container and `media_publish` leaves
    # the row here with no `failure`, so the admin UI showed it as an ordinary
    # recent post, `cancel` refused it as mid-flight, and no counter moved, so
    # `ReelsmithPublishFailing` stayed quiet. Queue row 55 sat that way for nine
    # days with its container already in ERROR at Meta.
    #
    # Null on every row that already exists. Those pre-date the column and
    # cannot have their claim time recovered, so the readers fall back to
    # `created_at`, which for a row old enough to matter errs towards showing it.
    """
    ALTER TABLE queued_posts ADD COLUMN claimed_at TEXT;
    """,
    # 19. The one YouTube number that had nowhere to go.
    #
    # Six of its seven metrics land in columns that already exist: four counts,
    # `averageViewDuration` into `avg_watch_ms` and `estimatedMinutesWatched`
    # into `total_watch_ms`. `averageViewPercentage` fits none of them, and the
    # tempting move was to write it into `skip_rate` inverted, which would be
    # wrong in the way that is hardest to catch later: that column is the share
    # who left inside three seconds, so it scores the opening alone, and this
    # one scores the whole video. A hook that works and a video that keeps
    # people are different claims and the feedback loop turns on the first.
    #
    # 0 everywhere else, and the `platform` column is what says whether that
    # means "not measured here" or "nobody watched". Instagram reports no such
    # figure and TikTok reports nothing about watching at all.
    """
    ALTER TABLE insights ADD COLUMN avg_view_pct REAL NOT NULL DEFAULT 0;
    """,
    # 20. Which original account a destination belongs to.
    #
    # `accounts` holds one row per platform, so one identity posting to three
    # surfaces is three rows, and until now nothing recorded that they were the
    # same identity. That was invisible at one identity and unusable at two: the
    # switcher offered `thenightlybuild` three times, told apart by a 12 pixel
    # icon, and a second identity would have made it six.
    #
    # `brand` is the pipeline's `--account <name>`, which is the name of the
    # directory holding that identity's `.env`, cooldown store and voice. The
    # two sides never talk about it, so this is a label rather than a foreign
    # key, and a typo costs a board in the wrong group rather than a wrong post.
    #
    # Backfilled from the username rather than left empty, because every row
    # that already exists is one identity's and the handle is what says so.
    # Lowercased and stripped of the leading @, since two platforms write it
    # with one and the third does not, and a group is a group only if the two
    # spellings land in it.
    """
    ALTER TABLE accounts ADD COLUMN brand TEXT NOT NULL DEFAULT '';
    UPDATE accounts SET brand = lower(ltrim(username, '@')) WHERE username <> '';
    UPDATE accounts SET brand = account_id WHERE brand = '';
    """,
    # 21. Everything else a platform answers, and the audience it answers to.
    #
    # Nine columns were chosen one metric at a time, each by a migration and an
    # argument, and every platform reports more than they hold: Instagram's
    # reposts and Facebook views, YouTube's engaged views, subscribers gained
    # and retention curve, a Page's replays and follows per Reel. A column each
    # would be a migration per name on four platforms whose metric lists change
    # under the service, so `extra` is a JSON object in the platform's own
    # names, and nothing queries inside it. The same trade `score_breakdown`
    # made in v14.
    #
    # `''` means the reading predates this or never asked, and `'{}'` means it
    # asked and got nothing, which is what `insights_stale_media` needs to tell
    # apart so an old row is read again once rather than every sweep.
    #
    # `account_insights` is the other half: one row per destination per day,
    # holding the follower count. No post can say whether the account is
    # growing, and a follower count read once a day is the only series that
    # can. Null means the platform would not say, which is different from 0.
    """
    ALTER TABLE insights ADD COLUMN extra TEXT NOT NULL DEFAULT '';

    CREATE TABLE account_insights (
        account_id TEXT NOT NULL,
        platform   TEXT NOT NULL,
        fetched_on TEXT NOT NULL,
        followers  INTEGER,
        extra      TEXT NOT NULL DEFAULT '',
        fetched_at TEXT NOT NULL,
        PRIMARY KEY (account_id, fetched_on)
    );
    """,
    # 22. What an identity renders and how much, held where every render host
    # can read it.
    #
    # `--batch`, `--max-queue`, the end card and the voice knobs lived in two
    # places that nothing kept in step: an account's `.env`, projected onto the
    # render host by an allowlist, and the text of a scheduled prompt that agent
    # writes are refused on. A night for a second identity needs them read per
    # brand, so they are a row per brand here.
    #
    # `settings` is a JSON object of an allowlisted set of non-secret keys, the
    # `score_breakdown` trade again: nothing queries inside it, and a column per
    # knob would be a migration per knob. `version` is what a write is pinned to,
    # so two people editing one brand cannot silently overwrite each other.
    #
    # Deliberately nothing here reads or writes `accounts.brand`. That label is
    # what groups the live boards and a migration that touched it is the one
    # thing the account restructure was told never to do.
    """
    CREATE TABLE brands (
        brand      TEXT PRIMARY KEY,
        settings   TEXT NOT NULL DEFAULT '{}',
        version    INTEGER NOT NULL DEFAULT 1,
        updated_at TEXT NOT NULL
    );
    """,
    # 23. The cooldown as a table of its own, per brand, keyed on a subject.
    #
    # Until now "covered" was derived from the queue and from `posts`, keyed on
    # `repo_full_name`, which cannot say two things that now matter. An episode
    # has no repo, so nothing stopped a subject being picked twice. And
    # `--posted` marks a repo this service never heard about, so the only
    # complete list was `used_repos.json` on the render host's share, outside
    # every backup here.
    #
    # `subject_key` is `repo:<owner>/<name>` or `person:<wikidata id>`, so one
    # table serves both niches without a column per kind. Per brand rather than
    # per destination, because a cooldown is a fact about an audience, and one
    # identity posting to four platforms is one audience.
    #
    # Backfilled from every non-cancelled queue row with a repo, mapped to its
    # brand through `accounts`, earliest commitment per brand and repo. The
    # derived list keeps being served beside this, so nothing the old readers
    # returned goes missing if the backfill missed a row.
    """
    CREATE TABLE covered_subjects (
        brand        TEXT NOT NULL,
        subject_key  TEXT NOT NULL,
        committed_at TEXT NOT NULL,
        source       TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (brand, subject_key)
    );

    INSERT INTO covered_subjects (brand, subject_key, committed_at, source)
    SELECT a.brand, 'repo:' || q.repo_full_name, MIN(q.created_at), 'queue'
    FROM queued_posts q
    JOIN accounts a ON a.account_id = q.account_id
    WHERE q.state <> 'cancelled' AND q.repo_full_name IS NOT NULL
      AND q.repo_full_name <> '' AND a.brand <> ''
    GROUP BY a.brand, q.repo_full_name;
    """,
    # 24. A night's run, reported by the render host.
    #
    # Nothing recorded that a night happened. `build/nightly.log` is on the
    # render host and overwritten each night, and the panel's heartbeat started
    # at `rendered_at`, so a host that rendered nothing looked exactly like one
    # whose `--max-queue` ceiling stopped the batch, which is the normal
    # outcome. That is how three nights with no node deps went unnoticed until
    # the queue ran dry (G4).
    #
    # One row per run per brand. `outcome` starts `running` when the host
    # reports a start and is finished by a second report, so a run that died
    # between the two stays visibly `running` rather than looking like a quiet
    # night. `results` is the per video list as JSON, for a person reading it.
    """
    CREATE TABLE runs (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        brand       TEXT NOT NULL,
        kind        TEXT NOT NULL,
        host        TEXT NOT NULL DEFAULT '',
        started_at  TEXT NOT NULL,
        finished_at TEXT,
        outcome     TEXT NOT NULL DEFAULT 'running',
        results     TEXT NOT NULL DEFAULT '[]',
        updated_at  TEXT NOT NULL
    );
    CREATE INDEX runs_by_brand ON runs (brand, started_at);
    """,
    # 25. Trial reposts. A trial row is a past video posted again as an
    # Instagram Trial Reel, which Meta shows only to non-followers. It has a
    # lane of its own: a slot marked trial takes only trial rows and every other
    # slot skips them, so a repost never takes the place of tonight's render and
    # a fresh video never goes out as a trial nobody's followers see.
    """
    ALTER TABLE queued_posts ADD COLUMN trial INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE schedule_slots ADD COLUMN trial INTEGER NOT NULL DEFAULT 0;
    """,
    # 26. Pins in UTC. `next_approved` compares slot_override with the clock as
    # text, which is right only when both are UTC. A pin sent as
    # 07:30+01:00 sorted after 07:14+00:00, so the 08:10 Oslo slot found it not
    # yet due and skipped it (dumbrenders #1238, 2026-12-13). `iso` now writes
    # UTC; this rewrites the pins already stored with another offset.
    """
    UPDATE queued_posts
       SET slot_override = strftime('%Y-%m-%dT%H:%M:%S', slot_override) || '+00:00'
     WHERE slot_override IS NOT NULL
       AND slot_override NOT LIKE '%+00:00'
       AND strftime('%Y-%m-%dT%H:%M:%S', slot_override) IS NOT NULL;
    """,
)

# Which service an account row publishes to. `account_id` holds a Meta user id
# on an instagram row, a channel id on a youtube one and a Page id on a
# facebook one.
#
# **Two of these are Meta and they are still two rows.** A Page and the
# Instagram account beside it are different ids, hold different tokens minted
# through different login paths, and publish through different endpoints. One
# row with two destinations hanging off it would be the shortcut `platform`
# exists to refuse.
PLATFORM_INSTAGRAM = "instagram"
PLATFORM_YOUTUBE = "youtube"
PLATFORM_TIKTOK = "tiktok"
PLATFORM_FACEBOOK = "facebook"
PLATFORMS = (PLATFORM_INSTAGRAM, PLATFORM_YOUTUBE, PLATFORM_TIKTOK, PLATFORM_FACEBOOK)

# The order boards and switcher marks are shown in, everywhere. Not
# alphabetical and not insertion order: it is the order the fan-out writes
# them and the order the account itself thinks in, with the surface the
# feedback loop reads first.
_PLATFORM_RANK = {name: rank for rank, name in enumerate(PLATFORMS)}

# One expression rather than sorting in Python, so every reader of `accounts`
# gets the same grouping without remembering to ask for it. A destination
# nobody has taught this about sorts last rather than first.
_ACCOUNT_ORDER = (
    "ORDER BY brand, CASE platform "
    + " ".join(f"WHEN '{name}' THEN {rank}" for name, rank in _PLATFORM_RANK.items())
    + f" ELSE {len(PLATFORMS)} END, created_at"
)


def brand_of(username: str, account_id: str) -> str:
    """Which original account a handle belongs to, when nobody said.

    The handle, lowercased and stripped of the leading @, because Instagram
    writes it without one and the other two write it with one, and a group is
    only a group if both spellings land in it. Falls back to the platform id,
    which is unique, so a destination with no username is its own group rather
    than joining everything else in an empty one.
    """
    return username.strip().lstrip("@").lower() or account_id

# Conversation states. `replied` means the private reply went out and we are
# waiting for the commenter to open the messaging window by saying anything at
# all; only then does Meta let us read whether they follow.
STATE_REPLIED = "replied"
STATE_AWAITING_FOLLOW = "awaiting_follow"
STATE_CONVERTED = "converted"

# Queue states.
#
# `draft` is the default on arrival and never publishes. Arming is a separate
# act because the failure mode of the other default is a bad video posting
# itself while nobody is watching.
#
# `claimed` is held only for the length of one publish attempt. A row sitting in
# it means the process died mid-publish, and it is deliberately not swept back
# to `approved` by anything automatic: Meta may well have accepted the post.
QUEUE_DRAFT = "draft"
QUEUE_APPROVED = "approved"
QUEUE_CLAIMED = "claimed"
QUEUE_PUBLISHED = "published"
QUEUE_FAILED = "failed"
QUEUE_CANCELLED = "cancelled"

# The states whose media files must survive the retention sweep, and which the
# admin UI shows as still in the line.
QUEUE_LIVE_STATES = (QUEUE_DRAFT, QUEUE_APPROVED, QUEUE_CLAIMED, QUEUE_FAILED)

# How long a claim may be held before it is treated as abandoned rather than in
# flight. A publish is one upload and a poll while Meta transcodes, minutes at
# the outside, so an hour is generous by an order of magnitude and still catches
# the same evening. It is not a timeout: nothing acts on it by itself, it only
# decides what a person and a gauge get shown.
CLAIM_STALE_AFTER = timedelta(hours=1)

# Every state, in the order a post moves through them. The metrics endpoint
# publishes a series per state including the empty ones, because a gauge that
# only reports what exists leaves a series at its last non-zero value forever
# and the alert that fired on it never resolves.
QUEUE_STATES = (
    QUEUE_DRAFT,
    QUEUE_APPROVED,
    QUEUE_CLAIMED,
    QUEUE_PUBLISHED,
    QUEUE_FAILED,
    QUEUE_CANCELLED,
)


def now() -> datetime:
    return datetime.now(UTC)


def iso(when: datetime | None) -> str | None:
    """A stored timestamp. Aware times are written in UTC, because the queries
    compare these strings as text and that is only correct with one offset."""
    if when is None:
        return None
    return (when.astimezone(UTC) if when.tzinfo else when).isoformat()


def parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


async def connect(path: Path) -> aiosqlite.Connection:
    """Open the database and bring the schema up to date."""
    path = Path(path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(path)
    conn.row_factory = aiosqlite.Row
    # WAL so the poller writing does not block the webhook reading. Foreign keys
    # stay off deliberately: a post can outlive the account row being edited by
    # hand, and losing a comment to a constraint is worse than an orphan row.
    await conn.execute("PRAGMA journal_mode=WAL")
    await conn.execute("PRAGMA busy_timeout=5000")
    await migrate(conn)
    return conn


async def migrate(conn: aiosqlite.Connection) -> int:
    """Apply every migration the file has not seen. Returns the new version."""
    async with conn.execute("PRAGMA user_version") as cur:
        row = await cur.fetchone()
    version = int(row[0]) if row else 0

    for index in range(version, len(_MIGRATIONS)):
        await conn.executescript(_MIGRATIONS[index])
        log.info("Applied gateway schema migration %d", index + 1)

    if version < len(_MIGRATIONS):
        # Pragmas take no parameters, and the value is an int from a range, so
        # there is nothing here for an injection to attach to.
        await conn.execute(f"PRAGMA user_version={len(_MIGRATIONS)}")
        await conn.commit()
    return len(_MIGRATIONS)


@asynccontextmanager
async def open_db(path: Path) -> AsyncIterator[aiosqlite.Connection]:
    conn = await connect(path)
    try:
        yield conn
    finally:
        await conn.close()


def _sql_limit(limit: int | None) -> int:
    """`LIMIT ?` for an optional limit. SQLite reads a negative one as no limit."""
    return -1 if limit is None else limit


async def _all(conn: aiosqlite.Connection, sql: str, args: Iterable[Any] = ()) -> list[Any]:
    async with conn.execute(sql, tuple(args)) as cur:
        return list(await cur.fetchall())


async def _one(conn: aiosqlite.Connection, sql: str, args: Iterable[Any] = ()) -> Any | None:
    async with conn.execute(sql, tuple(args)) as cur:
        return await cur.fetchone()


# --------------------------------------------------------------------------
# Accounts
# --------------------------------------------------------------------------


async def upsert_account(
    conn: aiosqlite.Connection,
    *,
    account_id: str,
    access_token: str,
    username: str = "",
    expires_at: datetime | None = None,
    platform: str = PLATFORM_INSTAGRAM,
    brand: str = "",
) -> None:
    """Add or re-authorise an account, preserving its switches.

    Re-running OAuth must not silently re-enable an account someone paused, so
    `active` and `dm_enabled` are left alone on conflict. `platform` is left
    alone too: an existing row changing destination is a mistake rather than a
    re-authorisation, and it would point a queue full of posts somewhere new.

    `brand` is the original account this destination belongs to, which is the
    pipeline's `--account <name>`. Left off, it is derived from the username,
    which is right for an identity whose handle is the same everywhere and is
    the only thing this service can infer. Given, it wins and it does update on
    conflict, because regrouping a destination is a label change rather than a
    redirection and there has to be a way to correct one.
    """
    stamp = iso(now())
    await conn.execute(
        """
        INSERT INTO accounts (account_id, username, access_token, token_expires_at,
                              token_refreshed_at, created_at, platform, brand)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(account_id) DO UPDATE SET
            username = excluded.username,
            access_token = excluded.access_token,
            token_expires_at = excluded.token_expires_at,
            token_refreshed_at = excluded.token_refreshed_at,
            -- The argument as given, not the value being inserted. Those
            -- differ exactly when nobody said: the insert falls back to the
            -- derived brand, and a re-authorisation that says nothing has to
            -- keep whatever grouping the row already had. Reading
            -- `excluded.brand` here compared the fallback instead, so
            -- re-running OAuth on a destination whose brand had been corrected
            -- silently put it back under its handle.
            brand = CASE WHEN ? <> '' THEN ? ELSE accounts.brand END
        """,
        (
            account_id,
            username,
            access_token,
            iso(expires_at),
            stamp,
            stamp,
            platform,
            brand or brand_of(username, account_id),
            brand,
            brand,
        ),
    )
    await conn.commit()


async def get_account(conn: aiosqlite.Connection, account_id: str) -> Mapping[str, Any] | None:
    return await _one(conn, "SELECT * FROM accounts WHERE account_id = ?", (account_id,))


# Both readers below take `platform` and both default it to Instagram, which is
# the safe direction rather than the tidy one. Every Meta-specific loop in this
# service reads accounts and then calls the Graph API with what it finds, so a
# call site that is not updated when a third destination appears should end up
# ignoring it, not sending a channel id to graph.instagram.com. Forgetting the
# argument costs a no-op; a default of "everything" would cost a live error
# against a real account. The three callers that genuinely want every row say
# `platform=None` and say it in the open.


async def active_accounts(
    conn: aiosqlite.Connection, *, platform: str | None = PLATFORM_INSTAGRAM
) -> list[Any]:
    if platform is None:
        return await _all(conn, f"SELECT * FROM accounts WHERE active = 1 {_ACCOUNT_ORDER}")
    return await _all(
        conn,
        f"SELECT * FROM accounts WHERE active = 1 AND platform = ? {_ACCOUNT_ORDER}",
        (platform,),
    )


async def all_accounts(
    conn: aiosqlite.Connection, *, platform: str | None = PLATFORM_INSTAGRAM
) -> list[Any]:
    if platform is None:
        return await _all(conn, f"SELECT * FROM accounts {_ACCOUNT_ORDER}")
    return await _all(
        conn,
        f"SELECT * FROM accounts WHERE platform = ? {_ACCOUNT_ORDER}",
        (platform,),
    )


async def accounts_for_brand(conn: aiosqlite.Connection, brand: str) -> list[str]:
    """Every destination one identity holds, for a `brand=` slot line.

    **Inactive rows included, deliberately.** `active` is the per-destination
    kill switch and `publish_queued` already reads `active_accounts`, so an
    inactive account with slots never fires. Filtering here instead would mean
    the boot sweep deleted the slots of anything paused in the panel, and
    un-pausing it would silently give it no schedule until the next rollout.
    The switch turns a destination off; it is not an instruction to forget when
    it used to post.
    """
    rows = await _all(
        conn,
        f"SELECT account_id FROM accounts WHERE brand = ? {_ACCOUNT_ORDER}",
        (brand,),
    )
    return [str(row["account_id"]) for row in rows]


# --------------------------------------------------------------------------
# Brand settings
# --------------------------------------------------------------------------


class BrandVersionConflict(Exception):
    """A write named a version the brand is not at. `current` is None if no row."""

    def __init__(self, current: int | None) -> None:
        super().__init__(f"brand is at version {current}")
        self.current = current


def _brand_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "brand": row["brand"],
        "settings": json.loads(row["settings"] or "{}"),
        "version": int(row["version"]),
        "updated_at": row["updated_at"],
    }


async def get_brand(conn: aiosqlite.Connection, brand: str) -> dict[str, Any] | None:
    """One brand's settings, or None when nobody has written any.

    None rather than an empty object, because a render host reads "no row" as a
    reason to refuse and "an empty row" as "use every default", and only the
    first is honest about a brand nobody configured.
    """
    row = await _one(conn, "SELECT * FROM brands WHERE brand = ?", (brand,))
    return _brand_row(row) if row else None


async def list_brands(conn: aiosqlite.Connection) -> list[dict[str, Any]]:
    rows = await _all(conn, "SELECT * FROM brands ORDER BY brand")
    return [_brand_row(row) for row in rows]


async def put_brand(
    conn: aiosqlite.Connection,
    brand: str,
    settings: Mapping[str, Any],
    *,
    if_version: int | None,
) -> dict[str, Any]:
    """Replace one brand's settings, pinned to the version the caller read.

    Creating needs no version (or 0); replacing needs exactly the current one,
    and the update itself re-checks it, so two writers racing between the read
    and the write still produce one conflict rather than one lost edit. Raises
    `BrandVersionConflict` naming the version the brand is actually at.

    A replace, not a merge: a key left out goes back to the pipeline's default,
    which is the only way to remove one.
    """
    stamp = iso(now())
    payload = json.dumps(dict(settings), sort_keys=True)
    current = await _one(conn, "SELECT version FROM brands WHERE brand = ?", (brand,))
    if current is None:
        if if_version not in (None, 0):
            raise BrandVersionConflict(None)
        try:
            await conn.execute(
                "INSERT INTO brands (brand, settings, version, updated_at) VALUES (?, ?, 1, ?)",
                (brand, payload, stamp),
            )
        except aiosqlite.IntegrityError:
            raced = await _one(conn, "SELECT version FROM brands WHERE brand = ?", (brand,))
            raise BrandVersionConflict(int(raced["version"]) if raced else None) from None
    else:
        if if_version != int(current["version"]):
            raise BrandVersionConflict(int(current["version"]))
        cur = await conn.execute(
            """
            UPDATE brands SET settings = ?, version = version + 1, updated_at = ?
            WHERE brand = ? AND version = ?
            """,
            (payload, stamp, brand, if_version),
        )
        if not cur.rowcount:
            raced = await _one(conn, "SELECT version FROM brands WHERE brand = ?", (brand,))
            raise BrandVersionConflict(int(raced["version"]) if raced else None)
    await conn.commit()
    written = await get_brand(conn, brand)
    assert written is not None
    return written


async def registered_destinations(conn: aiosqlite.Connection) -> list[dict[str, Any]]:
    """Every destination this gateway knows about, with no secret in it.

    What `/api/accounts` answers and what `main.py --destinations` reads. It
    exists because there was no way to ask "is this account registered" at all:
    the four registration routes are writes, every reader is scoped to one
    account id, and an unregistered account is indistinguishable from a
    registered one with an empty queue. So the answer to "did that consent trip
    happen" was to look in the panel, on the one machine holding a session
    cookie, or to try publishing.

    `credentials` is whether the row's second write landed. A YouTube or TikTok
    account row with no credentials is the shape a half-finished registration
    leaves behind, and it is the one the scheduler picks up and fails on. The
    routes write credentials first precisely so this cannot happen, which makes
    a false here worth seeing rather than worth hiding.

    Instagram and Facebook keep their credential on the account row, so both
    report on the token being non-empty. That is the same question asked of the
    shape those two actually have rather than a column invented to make four
    platforms look alike.

    **No token, no secret and no refresh token, in any branch.** This is read by
    a CLI over the same bearer token the pipeline already holds, which is a
    wider audience than the admin cookie, and nothing here needs a credential to
    answer whether one exists.
    """
    rows = await _all(conn, f"SELECT * FROM accounts {_ACCOUNT_ORDER}")
    youtube = {
        str(r["channel_id"]) for r in await _all(conn, "SELECT channel_id FROM youtube_credentials")
    }
    tiktok = {
        str(r["open_id"]) for r in await _all(conn, "SELECT open_id FROM tiktok_credentials")
    }
    slots: dict[str, int] = {}
    for row in await _all(
        conn, "SELECT account_id, COUNT(*) AS n FROM schedule_slots GROUP BY account_id"
    ):
        slots[str(row["account_id"])] = int(row["n"])

    listed = []
    for row in rows:
        account_id = str(row["account_id"])
        platform = str(row["platform"] or PLATFORM_INSTAGRAM)
        if platform == PLATFORM_YOUTUBE:
            has_credentials = account_id in youtube
        elif platform == PLATFORM_TIKTOK:
            has_credentials = account_id in tiktok
        else:
            has_credentials = bool(str(row["access_token"] or ""))
        listed.append(
            {
                "account_id": account_id,
                "platform": platform,
                "brand": str(row["brand"] or ""),
                "username": str(row["username"] or ""),
                "active": bool(row["active"]),
                "credentials": has_credentials,
                "token_expires_at": str(row["token_expires_at"] or ""),
                "created_at": str(row["created_at"] or ""),
                "slots": slots.get(account_id, 0),
            }
        )
    return listed


async def set_account_flags(
    conn: aiosqlite.Connection,
    account_id: str,
    *,
    active: bool | None = None,
    dm_enabled: bool | None = None,
) -> None:
    sets, args = [], []
    if active is not None:
        sets.append("active = ?")
        args.append(int(active))
    if dm_enabled is not None:
        sets.append("dm_enabled = ?")
        args.append(int(dm_enabled))
    if not sets:
        return
    args.append(account_id)
    await conn.execute(f"UPDATE accounts SET {', '.join(sets)} WHERE account_id = ?", args)
    await conn.commit()


async def save_account_token(
    conn: aiosqlite.Connection,
    account_id: str,
    token: str,
    expires_in_s: int | None,
) -> None:
    moment = now()
    expires = moment + timedelta(seconds=expires_in_s) if expires_in_s else None
    await conn.execute(
        """
        UPDATE accounts SET access_token = ?, token_expires_at = ?, token_refreshed_at = ?
        WHERE account_id = ?
        """,
        (token, iso(expires), iso(moment), account_id),
    )
    await conn.commit()


async def upsert_youtube_credentials(
    conn: aiosqlite.Connection,
    *,
    channel_id: str,
    client_id: str,
    client_secret: str,
    refresh_token: str,
) -> None:
    """Store what is needed to mint an access token for one channel.

    Re-authorising replaces all three. Google issues a refresh token only on the
    first authorisation for a client unless `prompt=consent` is asked for, so a
    second registration arriving without one is the caller's mistake to catch
    rather than something to paper over by keeping the old value.
    """
    await conn.execute(
        """
        INSERT INTO youtube_credentials (channel_id, client_id, client_secret,
                                         refresh_token, created_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(channel_id) DO UPDATE SET
            client_id = excluded.client_id,
            client_secret = excluded.client_secret,
            refresh_token = excluded.refresh_token
        """,
        (channel_id, client_id, client_secret, refresh_token, iso(now())),
    )
    await conn.commit()


async def youtube_credentials(
    conn: aiosqlite.Connection, channel_id: str
) -> Mapping[str, Any] | None:
    return await _one(
        conn, "SELECT * FROM youtube_credentials WHERE channel_id = ?", (channel_id,)
    )


async def upsert_tiktok_credentials(
    conn: aiosqlite.Connection,
    *,
    open_id: str,
    client_key: str,
    client_secret: str,
    refresh_token: str,
    refresh_expires_in: int | None = None,
) -> None:
    """Store what is needed to mint an access token for one TikTok account.

    Re-authorising replaces all of it, including the expiry, because a fresh
    consent round trip hands back a fresh year.
    """
    expires_at = ""
    if refresh_expires_in:
        expires_at = iso(now() + timedelta(seconds=refresh_expires_in))
    await conn.execute(
        """
        INSERT INTO tiktok_credentials (open_id, client_key, client_secret,
                                        refresh_token, refresh_expires_at,
                                        refreshed_at, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(open_id) DO UPDATE SET
            client_key = excluded.client_key,
            client_secret = excluded.client_secret,
            refresh_token = excluded.refresh_token,
            refresh_expires_at = excluded.refresh_expires_at,
            refreshed_at = excluded.refreshed_at
        """,
        (open_id, client_key, client_secret, refresh_token, expires_at,
         iso(now()), iso(now())),
    )
    await conn.commit()


async def tiktok_credentials(
    conn: aiosqlite.Connection, open_id: str
) -> Mapping[str, Any] | None:
    return await _one(
        conn, "SELECT * FROM tiktok_credentials WHERE open_id = ?", (open_id,)
    )


async def save_tiktok_refresh(
    conn: aiosqlite.Connection,
    open_id: str,
    refresh_token: str,
    refresh_expires_in: int | None = None,
) -> None:
    """Write back the refresh token TikTok just handed us.

    **The one write in this file that cannot be skipped.** TikTok rotates the
    refresh token on every use and says to use the new one, so the token that
    was just spent is dead. Losing this write does not cost a day the way a
    missed Meta refresh does; it costs the account, recoverable only by a person
    in a browser.

    Committed here rather than left to the caller, so the token is durable
    before anything is done with the access token it came with.
    """
    expires_at = ""
    if refresh_expires_in:
        expires_at = iso(now() + timedelta(seconds=refresh_expires_in))
    await conn.execute(
        """
        UPDATE tiktok_credentials
           SET refresh_token = ?,
               refresh_expires_at = COALESCE(NULLIF(?, ''), refresh_expires_at),
               refreshed_at = ?
         WHERE open_id = ?
        """,
        (refresh_token, expires_at, iso(now()), open_id),
    )
    await conn.commit()


# --------------------------------------------------------------------------
# Posts
# --------------------------------------------------------------------------


async def register_post(
    conn: aiosqlite.Connection,
    *,
    media_id: str,
    account_id: str,
    keyword: str,
    link: str,
    published_at: str | None = None,
    poll_comments: bool = True,
) -> None:
    """Record a published Reel so the poller starts watching its comments.

    Re-registering updates the keyword and link, which is how a typo in either
    gets fixed after the post is already live.

    **`poll_comments` is decided once, on the way in, and a re-registration
    never changes it.** The backfill re-sends every post it can match, so an
    update that carried the flag would quietly disarm the poller on live posts
    the moment somebody ran it a second time. Fixing a typo is worth an update;
    turning off the mechanic the post exists for is not.

    `published_at` fills in but is never cleared, since the caller that knows it
    is the backfill and the caller that does not is the publisher, running at
    the moment `registered_at` is the same thing anyway.
    """
    await conn.execute(
        """
        INSERT INTO posts (media_id, account_id, keyword, link, registered_at,
                           published_at, poll_comments)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(media_id) DO UPDATE SET
            keyword = excluded.keyword,
            link = excluded.link,
            published_at = COALESCE(excluded.published_at, posts.published_at)
        """,
        (
            media_id,
            account_id,
            keyword,
            link,
            iso(now()),
            published_at,
            1 if poll_comments else 0,
        ),
    )
    await conn.commit()


async def get_post(conn: aiosqlite.Connection, media_id: str) -> Mapping[str, Any] | None:
    return await _one(conn, "SELECT * FROM posts WHERE media_id = ?", (media_id,))


async def pollable_posts(
    conn: aiosqlite.Connection, account_id: str, *, ttl_days: int
) -> list[Any]:
    """Posts still inside the seven day private reply window.

    `poll_comments = 0` is how a backfilled post stays invisible here. It was
    registered to be measured, not to be answered, and it is old enough that
    answering would surprise whoever commented.
    """
    cutoff = iso(now() - timedelta(days=ttl_days))
    return await _all(
        conn,
        "SELECT * FROM posts WHERE account_id = ? AND registered_at >= ? "
        "AND poll_comments = 1 ORDER BY registered_at",
        (account_id, cutoff),
    )


async def mark_polled(conn: aiosqlite.Connection, media_id: str) -> None:
    await conn.execute(
        "UPDATE posts SET last_polled_at = ? WHERE media_id = ?", (iso(now()), media_id)
    )
    await conn.commit()


# --------------------------------------------------------------------------
# Comments
# --------------------------------------------------------------------------


async def already_replied_to_author(
    conn: aiosqlite.Connection, *, media_id: str, author_id: str
) -> bool:
    """Has this person already had a private reply on this post?

    Meta's one-per-comment rule does not stop two comments by the same person
    producing two identical DMs, which reads as a broken bot rather than a
    prompt one.
    """
    row = await _one(
        conn,
        """
        SELECT 1 FROM comments_handled
        WHERE media_id = ? AND author_id = ? AND replied_at IS NOT NULL
        LIMIT 1
        """,
        (media_id, author_id),
    )
    return row is not None


async def claim_comment(
    conn: aiosqlite.Connection,
    *,
    comment_id: str,
    media_id: str,
    account_id: str,
    author_id: str | None = None,
) -> bool:
    """Take exclusive ownership of a comment. True means this caller may reply.

    Meta allows exactly one private reply per comment, ever. The primary key
    does the enforcing: a second caller, a second poll cycle, or a restart
    mid-send all lose the insert and back off.
    """
    async with conn.execute(
        """
        INSERT OR IGNORE INTO comments_handled
            (comment_id, media_id, account_id, author_id, claimed_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (comment_id, media_id, account_id, author_id, iso(now())),
    ) as cur:
        won = cur.rowcount == 1
    await conn.commit()
    return won


async def mark_comment_replied(
    conn: aiosqlite.Connection, comment_id: str, *, igsid: str | None
) -> None:
    await conn.execute(
        "UPDATE comments_handled SET replied_at = ?, igsid = ? WHERE comment_id = ?",
        (iso(now()), igsid, comment_id),
    )
    await conn.commit()


async def mark_comment_failed(conn: aiosqlite.Connection, comment_id: str, reason: str) -> None:
    """Record why a claimed comment never got its reply.

    The claim is deliberately not released. Meta may well have accepted the send
    before the failure surfaced, and a duplicate private reply is worse than a
    missing one.
    """
    await conn.execute(
        "UPDATE comments_handled SET failure = ? WHERE comment_id = ?", (reason[:500], comment_id)
    )
    await conn.commit()


async def comment_row(conn: aiosqlite.Connection, comment_id: str) -> Mapping[str, Any] | None:
    return await _one(conn, "SELECT * FROM comments_handled WHERE comment_id = ?", (comment_id,))


# --------------------------------------------------------------------------
# Conversations
# --------------------------------------------------------------------------


async def start_conversation(
    conn: aiosqlite.Connection, *, igsid: str, account_id: str, media_id: str
) -> None:
    """Open, or reopen, a conversation at private reply time.

    The send response carries the commenter's IGSID, which is the only moment
    the link they asked for can be tied to the person who will answer.

    A new comment always reopens. This used to refuse to touch a `converted`
    row, on the theory that a repeat commenter should not be walked back through
    the funnel, which sounded reasonable and was wrong: it meant someone who
    converted on one post could never receive any later post's link. The state
    is about the current ask, not about the person's history, and `deliveries`
    is what stops a link being sent twice.

    The nudge count resets too. It bounds reminders for one ask, not for a
    lifetime.
    """
    stamp = iso(now())
    await conn.execute(
        """
        INSERT INTO conversations (igsid, account_id, media_id, state, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(igsid, account_id) DO UPDATE SET
            media_id = excluded.media_id,
            state = excluded.state,
            nudges_sent = 0,
            updated_at = excluded.updated_at
        """,
        (igsid, account_id, media_id, STATE_REPLIED, stamp, stamp),
    )
    await conn.commit()


async def record_delivery(
    conn: aiosqlite.Connection, *, igsid: str, account_id: str, media_id: str
) -> None:
    """Remember that this person has this post's link, so it is never resent."""
    await conn.execute(
        """
        INSERT OR IGNORE INTO deliveries (igsid, account_id, media_id, sent_at)
        VALUES (?, ?, ?, ?)
        """,
        (igsid, account_id, media_id, iso(now())),
    )
    await conn.commit()


async def pending_ask(
    conn: aiosqlite.Connection, *, igsid: str, account_id: str
) -> str | None:
    """The most recent post this person asked about and has not been sent.

    An "ask" is a comment we sent a private reply to. That is what separates
    someone waiting for a link from someone just talking, and answering the
    second with "you need to follow" would be obnoxious.

    Most recent first, because if several are outstanding the one they just
    commented on is the one they mean.
    """
    row = await _one(
        conn,
        """
        SELECT c.media_id
        FROM comments_handled c
        WHERE c.igsid = ?
          AND c.account_id = ?
          AND c.replied_at IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM deliveries d
              WHERE d.igsid = c.igsid
                AND d.account_id = c.account_id
                AND d.media_id = c.media_id
          )
        ORDER BY c.claimed_at DESC
        LIMIT 1
        """,
        (igsid, account_id),
    )
    return row[0] if row else None


async def get_conversation(
    conn: aiosqlite.Connection, *, igsid: str, account_id: str
) -> Mapping[str, Any] | None:
    return await _one(
        conn,
        "SELECT * FROM conversations WHERE igsid = ? AND account_id = ?",
        (igsid, account_id),
    )


async def record_inbound(conn: aiosqlite.Connection, *, igsid: str, account_id: str) -> None:
    """Stamp the message that opens a fresh 24 hour window."""
    stamp = iso(now())
    await conn.execute(
        """
        UPDATE conversations SET last_inbound_at = ?, updated_at = ?
        WHERE igsid = ? AND account_id = ?
        """,
        (stamp, stamp, igsid, account_id),
    )
    await conn.commit()


async def update_conversation(
    conn: aiosqlite.Connection,
    *,
    igsid: str,
    account_id: str,
    state: str | None = None,
    link_sent: bool = False,
    bump_nudges: bool = False,
    bump_follow_checks: bool = False,
) -> None:
    sets = ["updated_at = ?"]
    args: list[Any] = [iso(now())]
    if state:
        sets.append("state = ?")
        args.append(state)
    if link_sent:
        sets.append("link_sent_at = ?")
        args.append(iso(now()))
    if bump_nudges:
        sets.append("nudges_sent = nudges_sent + 1")
    if bump_follow_checks:
        sets.append("follow_checks = follow_checks + 1")
    args.extend([igsid, account_id])
    await conn.execute(
        f"UPDATE conversations SET {', '.join(sets)} WHERE igsid = ? AND account_id = ?", args
    )
    await conn.commit()


# --------------------------------------------------------------------------
# The queue
# --------------------------------------------------------------------------


async def enqueue_post(
    conn: aiosqlite.Connection,
    *,
    account_id: str,
    video_name: str,
    cover_name: str | None,
    caption: str,
    keyword: str,
    link: str,
    repo_full_name: str | None = None,
    approved: bool = False,
    slot_override: datetime | None = None,
    title: str = "",
    recipe: str = "",
    hook: str = "",
    trial: bool = False,
) -> int:
    """Put a rendered video in the line. Returns its queue id.

    `title` is required by YouTube and meaningless on Instagram, so it defaults
    to empty and only the YouTube publish path reads it.

    `recipe` is the fingerprint of the checkout and the settings that wrote the
    script, carried here so the numbers can be grouped by it later. It defaults
    to empty because a caller that does not send one is telling the truth: the
    video exists and nothing recorded what made it.

    `hook` is the text that was on screen for the first three seconds, which is
    what `skip_rate` scores. Carried for the same reason and with more at stake:
    it is read back into the prompt that writes the next script.
    """
    row = await _one(
        conn, "SELECT COALESCE(MAX(position), 0) + 1 FROM queued_posts WHERE account_id = ?",
        (account_id,),
    )
    position = int(row[0]) if row else 1
    async with conn.execute(
        """
        INSERT INTO queued_posts
            (account_id, state, video_name, cover_name, caption, repo_full_name,
             keyword, link, slot_override, position, created_at, title, recipe,
             hook, trial)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            account_id,
            QUEUE_APPROVED if approved else QUEUE_DRAFT,
            video_name,
            cover_name,
            caption,
            repo_full_name,
            keyword,
            link,
            iso(slot_override),
            position,
            iso(now()),
            title,
            recipe,
            hook,
            int(trial),
        ),
    ) as cur:
        queued_id = int(cur.lastrowid or 0)
    await conn.commit()
    return queued_id


async def get_queued(conn: aiosqlite.Connection, queued_id: int) -> Mapping[str, Any] | None:
    return await _one(conn, "SELECT * FROM queued_posts WHERE id = ?", (queued_id,))


async def queued_posts(
    conn: aiosqlite.Connection,
    *,
    account_id: str | None = None,
    states: Iterable[str] | None = None,
    limit: int | None = None,
) -> list[Any]:
    """Queue rows in line order, all of them unless a caller asks for fewer.

    There was a default limit of 200 here. The order puts the oldest rows
    first, so the first destination past 200 posts answered with nothing but
    history and its waiting posts vanished from every reader, the render
    ceiling included.
    """
    where, args = [], []
    if account_id:
        where.append("account_id = ?")
        args.append(account_id)
    states = tuple(states) if states else ()
    if states:
        where.append(f"state IN ({','.join('?' * len(states))})")
        args.extend(states)
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    args.append(_sql_limit(limit))
    return await _all(
        conn,
        f"SELECT * FROM queued_posts {clause} ORDER BY position, id LIMIT ?",
        args,
    )


async def live_media_names(conn: aiosqlite.Connection) -> set[str]:
    """Every file the queue still needs.

    The retention sweep in `api._prune_media` deletes by age, which on its own
    would eat the back of a ten-post queue three days before its turn and then
    fail the publish with a 404 from Meta's fetcher. This is the exemption list.
    """
    rows = await _all(
        conn,
        f"""
        SELECT video_name, cover_name FROM queued_posts
        WHERE state IN ({','.join('?' * len(QUEUE_LIVE_STATES))})
        """,
        QUEUE_LIVE_STATES,
    )
    names: set[str] = set()
    for row in rows:
        names.update(name for name in (row["video_name"], row["cover_name"]) if name)
    return names


async def set_queue_state(
    conn: aiosqlite.Connection,
    queued_id: int,
    state: str,
    *,
    failure: str | None = None,
    bump_attempts: bool = False,
    reset_attempts: bool = False,
) -> None:
    sets = ["state = ?"]
    args: list[Any] = [state]
    # Cleared rather than left behind, so a row that failed and was re-approved
    # does not still show yesterday's reason in the UI.
    sets.append("failure = ?")
    args.append(failure[:500] if failure else None)
    if bump_attempts:
        sets.append("attempts = attempts + 1")
    if reset_attempts:
        # A person who looked at the failure and chose to retry is a better
        # signal than the counter that gave up, so they get a fresh budget.
        sets.append("attempts = 0")
    args.append(queued_id)
    await conn.execute(f"UPDATE queued_posts SET {', '.join(sets)} WHERE id = ?", args)
    await conn.commit()


async def cancel_queued(conn: aiosqlite.Connection, queued_id: int) -> bool:
    """Take one post out of the line. True means it was waiting and now is not.

    One statement, so it cannot race a slot that is claiming the row. A
    published post stays, because cancelling it would only make the record
    wrong. A fresh claim stays, because it is mid flight. An old claim is a
    process that died holding it, and refusing that left row 55 stuck for nine
    days.
    """
    cutoff = iso(now() - CLAIM_STALE_AFTER)
    cursor = await conn.execute(
        """
        UPDATE queued_posts SET state = ?, failure = NULL
        WHERE id = ? AND (
            state IN (?, ?, ?)
            OR (state = ? AND COALESCE(claimed_at, created_at) <= ?)
        )
        """,
        (
            QUEUE_CANCELLED, queued_id,
            QUEUE_DRAFT, QUEUE_APPROVED, QUEUE_FAILED, QUEUE_CLAIMED, cutoff,
        ),
    )
    await conn.commit()
    return cursor.rowcount > 0


async def claim_queued(conn: aiosqlite.Connection, queued_id: int) -> bool:
    """Move an approved post to `claimed`. True means this caller may publish.

    The `state = approved` predicate is the whole point: it is a compare and
    swap, so two ticks racing for the same row produce one publish and one
    caller that quietly does nothing.
    """
    async with conn.execute(
        "UPDATE queued_posts SET state = ?, attempts = attempts + 1, claimed_at = ? "
        "WHERE id = ? AND state = ?",
        (QUEUE_CLAIMED, iso(now()), queued_id, QUEUE_APPROVED),
    ) as cur:
        won = cur.rowcount == 1
    await conn.commit()
    return won


async def next_approved(
    conn: aiosqlite.Connection,
    account_id: str,
    *,
    before: datetime | None = None,
    trial: bool = False,
) -> Mapping[str, Any] | None:
    """The post a due slot should take.

    A pinned post wins if its time has come, because pinning is an explicit
    instruction and the queue order is only a default. Otherwise it is the head
    of the line.

    `trial` picks the lane: a trial slot takes only trial rows and every other
    slot only the rest, so neither kind can take the other's turn.
    """
    moment = iso(before or now())
    pinned = await _one(
        conn,
        """
        SELECT * FROM queued_posts
        WHERE account_id = ? AND state = ? AND slot_override IS NOT NULL
          AND slot_override <= ? AND trial = ?
        ORDER BY slot_override
        LIMIT 1
        """,
        (account_id, QUEUE_APPROVED, moment, int(trial)),
    )
    if pinned is not None:
        return pinned
    return await _one(
        conn,
        """
        SELECT * FROM queued_posts
        WHERE account_id = ? AND state = ? AND slot_override IS NULL AND trial = ?
        ORDER BY position, id
        LIMIT 1
        """,
        (account_id, QUEUE_APPROVED, int(trial)),
    )


async def mark_queue_published(
    conn: aiosqlite.Connection, queued_id: int, *, media_id: str, permalink: str | None
) -> None:
    await conn.execute(
        """
        UPDATE queued_posts
        SET state = ?, media_id = ?, permalink = ?, published_at = ?, failure = NULL
        WHERE id = ?
        """,
        (QUEUE_PUBLISHED, media_id, permalink, iso(now()), queued_id),
    )
    await conn.commit()


async def resolve_media_id(
    conn: aiosqlite.Connection, queued_id: int, *, media_id: str, permalink: str
) -> None:
    """Replace a published row's placeholder id with the real one.

    Only TikTok needs this. Meta hands back a media id at publish time and
    Google hands back a video id, so on those two the id stored at publish is
    the id everything afterwards uses. TikTok's `status/fetch` reports the post
    finished and returns neither an id nor a URL, so the row carries its
    `publish_id` until the insights sweep lists the account's videos and works
    out which one it became.

    The `publish_id` is not lost: `container_id` still holds it, which is where
    it was written before the publish was even attempted.
    """
    await conn.execute(
        "UPDATE queued_posts SET media_id = ?, permalink = ? WHERE id = ?",
        (media_id, permalink, queued_id),
    )
    await conn.commit()


async def published_on(
    conn: aiosqlite.Connection, account_id: str, limit: int = 40
) -> list[Any]:
    """One account's published queue rows, newest first.

    For a sweep that has to work out which of the account's videos each row
    became, which is a question only TikTok asks.
    """
    return await _all(
        conn,
        """
        SELECT * FROM queued_posts
        WHERE account_id = ? AND state = ?
        ORDER BY published_at DESC LIMIT ?
        """,
        (account_id, QUEUE_PUBLISHED, limit),
    )


async def set_container(conn: aiosqlite.Connection, queued_id: int, container_id: str) -> None:
    """Record the container before waiting on it.

    This is what tells a later attempt whether Meta was ever asked to make
    something. A failure with no container id here is safe to retry; one with a
    container id is not, because the publish may have landed.
    """
    await conn.execute(
        "UPDATE queued_posts SET container_id = ? WHERE id = ?", (container_id, queued_id)
    )
    await conn.commit()


async def clear_container(conn: aiosqlite.Connection, queued_id: int) -> None:
    """Forget a container the platform itself reported as dead.

    Only for one Meta reported ERROR or EXPIRED, which it never publishes. Kept
    as its own call rather than a `None` through `set_container`, so clearing
    the one field that guards against duplicates is never an accident.
    """
    await conn.execute("UPDATE queued_posts SET container_id = NULL WHERE id = ?", (queued_id,))
    await conn.commit()


async def rows_for_video(conn: aiosqlite.Connection, video_name: str) -> list[Any]:
    """Every queue row one render became, on every destination."""
    return await _all(
        conn,
        "SELECT id, account_id, state, published_at FROM queued_posts WHERE video_name = ?",
        (video_name,),
    )


async def failed_since_by_account(conn: aiosqlite.Connection) -> dict[str, str]:
    """When each destination's oldest failed post failed, as far as is recorded.

    `claimed_at` is the last attempt, which is when the failure happened;
    `created_at` stands in before schema 18, the same fallback as stale claims.
    """
    rows = await _all(
        conn,
        "SELECT account_id, MIN(COALESCE(claimed_at, created_at)) FROM queued_posts "
        "WHERE state = ? GROUP BY account_id",
        (QUEUE_FAILED,),
    )
    return {str(row[0]): str(row[1]) for row in rows if row[1]}


async def update_queued(
    conn: aiosqlite.Connection,
    queued_id: int,
    *,
    caption: str | None = None,
    keyword: str | None = None,
    link: str | None = None,
    position: int | None = None,
    slot_override: datetime | None = None,
    clear_override: bool = False,
) -> None:
    sets, args = [], []
    for column, value in (
        ("caption", caption), ("keyword", keyword), ("link", link), ("position", position)
    ):
        if value is not None:
            sets.append(f"{column} = ?")
            args.append(value)
    if clear_override:
        sets.append("slot_override = NULL")
    elif slot_override is not None:
        sets.append("slot_override = ?")
        args.append(iso(slot_override))
    if not sets:
        return
    args.append(queued_id)
    await conn.execute(f"UPDATE queued_posts SET {', '.join(sets)} WHERE id = ?", args)
    await conn.commit()


async def queue_depth(conn: aiosqlite.Connection, account_id: str | None = None) -> dict[str, int]:
    where, args = ("WHERE account_id = ?", (account_id,)) if account_id else ("", ())
    rows = await _all(
        conn, f"SELECT state, COUNT(*) FROM queued_posts {where} GROUP BY state", args
    )
    return {str(row[0]): int(row[1]) for row in rows}


async def queue_depth_by_account(
    conn: aiosqlite.Connection,
) -> dict[tuple[str, str], int]:
    """The same count, split by account, keyed `(account_id, state)`.

    So `reelsmith_queue_depth` can carry an account label. With three
    destinations and two accounts a single number answers "is anything stuck"
    and nothing else, and a queue that has stopped draining on one account is
    hidden behind the others still moving. F7.
    """
    rows = await _all(
        conn,
        "SELECT account_id, state, COUNT(*) FROM queued_posts GROUP BY account_id, state",
    )
    return {(str(row[0]), str(row[1])): int(row[2]) for row in rows}


async def stale_claims(
    conn: aiosqlite.Connection, *, moment: datetime | None = None
) -> list[Any]:
    """Rows still `claimed` long after any real publish attempt would have ended.

    A claim is held for one attempt. A row still holding one an hour later is a
    process that died between creating the container and `media_publish`, and
    it is the one queue state that says nothing about itself: no `failure` for
    the admin UI to show, no counter for Prometheus to alert on, and `cancel`
    refusing it as mid-flight. Row 55 sat there nine days.

    Nothing here resolves anything. That stays a person's decision, because
    Meta may have accepted the post and only the account can say. This is only
    what makes the decision available to be made.

    `claimed_at` is null on rows predating schema 18, so `created_at` stands in.
    It is the wrong question for a fresh row and the right one for an old one,
    and only rows already past the cutoff reach this at all.
    """
    cutoff = iso((moment or now()) - CLAIM_STALE_AFTER)
    return await _all(
        conn,
        """
        SELECT * FROM queued_posts
        WHERE state = ? AND COALESCE(claimed_at, created_at) < ?
        ORDER BY COALESCE(claimed_at, created_at)
        """,
        (QUEUE_CLAIMED, cutoff),
    )


async def stale_claims_by_account(
    conn: aiosqlite.Connection, *, moment: datetime | None = None
) -> dict[str, int]:
    """The same rows counted per account, for the gauge."""
    cutoff = iso((moment or now()) - CLAIM_STALE_AFTER)
    rows = await _all(
        conn,
        """
        SELECT account_id, COUNT(*) FROM queued_posts
        WHERE state = ? AND COALESCE(claimed_at, created_at) < ?
        GROUP BY account_id
        """,
        (QUEUE_CLAIMED, cutoff),
    )
    return {str(row[0]): int(row[1]) for row in rows}


# --------------------------------------------------------------------------
# Slots
# --------------------------------------------------------------------------


SLOT_SOURCE_UI = "ui"
SLOT_SOURCE_CONFIG = "config"


async def add_slot(
    conn: aiosqlite.Connection,
    *,
    account_id: str,
    hour: int,
    minute: int,
    tz: str = "UTC",
    jitter_minutes: int = 0,
    days: str = "",
    source: str = SLOT_SOURCE_UI,
    trial: bool = False,
) -> int:
    async with conn.execute(
        """
        INSERT INTO schedule_slots
            (account_id, hour, minute, tz, jitter_minutes, days, source, created_at, trial)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (account_id, hour, minute, tz, jitter_minutes, days, source, iso(now()), int(trial)),
    ) as cur:
        slot_id = int(cur.lastrowid or 0)
    await conn.commit()
    return slot_id


async def sync_config_slots(
    conn: aiosqlite.Connection, account_id: str, specs: Iterable[Any]
) -> tuple[int, int]:
    """Make the config-declared slots for one account match the config exactly.

    Returns how many slots the account now has and how many rows were deleted
    to get there. The deletion count is what the caller logs: this function
    replacing three working slots with nothing is a real event and reporting
    it only as "applied 0" is how it hid for a fortnight.

    Replace rather than merge, because the config file is the truth for these
    and a slot deleted from it has to disappear. Slots added in the UI carry a
    different source and are left alone.

    A slot's id is what seeds its jitter, so rewriting the rows every boot
    would reshuffle the offsets on every restart, which is precisely the
    instability the derived jitter exists to avoid. The id is therefore kept
    for any slot whose definition has not changed.
    """
    specs = list(specs)
    existing = await _all(
        conn,
        "SELECT * FROM schedule_slots WHERE account_id = ? AND source = ?",
        (account_id, SLOT_SOURCE_CONFIG),
    )

    def shape(row: Any) -> tuple:
        return (
            int(row["hour"]), int(row["minute"]), str(row["tz"]),
            int(row["jitter_minutes"]), str(row["days"] or ""), bool(row["trial"]),
        )

    wanted = {
        (s.hour, s.minute, s.tz, s.jitter_minutes, s.days, bool(getattr(s, "trial", False))): s
        for s in specs
    }
    keep = {shape(row) for row in existing} & set(wanted)

    removed = 0
    for row in existing:
        if shape(row) not in keep:
            await conn.execute("DELETE FROM schedule_slots WHERE id = ?", (row["id"],))
            removed += 1
    for key, spec in wanted.items():
        if key in keep:
            continue
        await add_slot(
            conn,
            account_id=account_id,
            hour=spec.hour,
            minute=spec.minute,
            tz=spec.tz,
            jitter_minutes=spec.jitter_minutes,
            days=spec.days,
            source=SLOT_SOURCE_CONFIG,
            trial=bool(getattr(spec, "trial", False)),
        )
    await conn.commit()
    return len(specs), removed


async def config_slot_accounts(conn: aiosqlite.Connection) -> list[str]:
    """Every account that currently holds config-declared slots.

    So that removing an account's lines from `GATEWAY_SLOTS` actually stops it
    posting. Without this, `_apply_config_slots` would only ever visit accounts
    still named in the config, and a channel deleted from it would keep its
    slots and keep publishing, which is the opposite of what deleting the lines
    was meant to do.
    """
    rows = await _all(
        conn,
        "SELECT DISTINCT account_id FROM schedule_slots WHERE source = ?",
        (SLOT_SOURCE_CONFIG,),
    )
    return [str(row["account_id"]) for row in rows]


async def active_slots(conn: aiosqlite.Connection, account_id: str | None = None) -> list[Any]:
    where, args = ("AND account_id = ?", (account_id,)) if account_id else ("", ())
    return await _all(
        conn, f"SELECT * FROM schedule_slots WHERE active = 1 {where} ORDER BY hour, minute", args
    )


async def all_slots(conn: aiosqlite.Connection, account_id: str | None = None) -> list[Any]:
    where, args = ("WHERE account_id = ?", (account_id,)) if account_id else ("", ())
    return await _all(
        conn, f"SELECT * FROM schedule_slots {where} ORDER BY hour, minute", args
    )


async def set_slot_active(conn: aiosqlite.Connection, slot_id: int, active: bool) -> None:
    await conn.execute(
        "UPDATE schedule_slots SET active = ? WHERE id = ?", (int(active), slot_id)
    )
    await conn.commit()


async def delete_slot(conn: aiosqlite.Connection, slot_id: int) -> None:
    await conn.execute("DELETE FROM schedule_slots WHERE id = ?", (slot_id,))
    await conn.commit()


async def claim_slot_fire(conn: aiosqlite.Connection, *, slot_id: int, local_date: str) -> bool:
    """Take this slot's turn for this local date. True means it is ours.

    Once claimed it stays claimed, including when the publish that follows
    fails. That is the same trade `claim_comment` makes, for the same reason:
    the alternative to one missed post is an unknown number of duplicate ones.
    The scheduler releases it explicitly in the one case that is provably safe.
    """
    async with conn.execute(
        "INSERT OR IGNORE INTO slot_fires (slot_id, local_date, claimed_at) VALUES (?, ?, ?)",
        (slot_id, local_date, iso(now())),
    ) as cur:
        won = cur.rowcount == 1
    await conn.commit()
    return won


async def release_slot_fire(conn: aiosqlite.Connection, *, slot_id: int, local_date: str) -> None:
    """Give the slot its turn back. Only safe before a container exists."""
    await conn.execute(
        "DELETE FROM slot_fires WHERE slot_id = ? AND local_date = ?", (slot_id, local_date)
    )
    await conn.commit()


async def attach_fire(
    conn: aiosqlite.Connection, *, slot_id: int, local_date: str, queued_id: int
) -> None:
    await conn.execute(
        "UPDATE slot_fires SET queued_id = ? WHERE slot_id = ? AND local_date = ?",
        (queued_id, slot_id, local_date),
    )
    await conn.commit()


async def record_insights(
    conn: aiosqlite.Connection,
    *,
    media_id: str,
    account_id: str,
    metrics: Mapping[str, float],
    on: str | None = None,
    moment: datetime | None = None,
    platform: str = PLATFORM_INSTAGRAM,
    extra: Mapping[str, Any] | None = None,
) -> None:
    """Store today's reading for one post, replacing an earlier one same day.

    `extra` is every other metric the platform answered, in its own names.
    None leaves what the row already holds, so a write that did not ask cannot
    erase one that did.

    Upsert rather than insert, so a manual refresh an hour after the daily
    sweep updates today's row instead of failing on the primary key or
    inventing a second reading for the same date.

    `platform` decides what the zeroes mean. On an Instagram row every column
    is measured except `avg_view_pct`, which Meta does not report. On a TikTok
    row `reach`, `saved`, `avg_watch_ms`, `total_watch_ms`, `skip_rate` and
    `avg_view_pct` are all 0 because that platform exposes none of them. On a
    YouTube row it is `reach`, `saved` and `skip_rate`. On a Facebook row it is
    `saved`, `shares`, `skip_rate` and `avg_view_pct`; `shares` is an absence
    rather than a zero because Meta reports it fused to the comment count, and
    `reach` is one too unless `extra` carries `post_total_media_view_unique`.
    Nothing downstream may read any of those as a result.
    """
    moment = moment or now()
    await conn.execute(
        """
        INSERT INTO insights
            (media_id, account_id, fetched_on, views, reach, likes, comments,
             saved, shares, avg_watch_ms, total_watch_ms, skip_rate,
             avg_view_pct, fetched_at, platform, extra)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (media_id, fetched_on) DO UPDATE SET
            views = excluded.views, reach = excluded.reach,
            likes = excluded.likes, comments = excluded.comments,
            saved = excluded.saved, shares = excluded.shares,
            avg_watch_ms = excluded.avg_watch_ms,
            total_watch_ms = excluded.total_watch_ms,
            skip_rate = excluded.skip_rate,
            avg_view_pct = excluded.avg_view_pct,
            fetched_at = excluded.fetched_at,
            platform = excluded.platform,
            extra = CASE WHEN excluded.extra = '' THEN insights.extra ELSE excluded.extra END
        """,
        (
            media_id,
            account_id,
            on or moment.date().isoformat(),
            int(metrics.get("views", 0)),
            int(metrics.get("reach", 0)),
            int(metrics.get("likes", 0)),
            int(metrics.get("comments", 0)),
            int(metrics.get("saved", 0)),
            int(metrics.get("shares", 0)),
            int(metrics.get("avg_watch_ms", 0)),
            int(metrics.get("total_watch_ms", 0)),
            float(metrics.get("skip_rate", 0.0)),
            float(metrics.get("avg_view_pct", 0.0)),
            moment.isoformat(),
            platform,
            _as_json(extra),
        ),
    )
    await conn.commit()


def _as_json(extra: Mapping[str, Any] | None) -> str:
    """`''` for "did not ask", `'{}'` for "asked and got nothing"."""
    if extra is None:
        return ""
    return json.dumps(dict(extra), sort_keys=True, separators=(",", ":"))


def extra_of(row: Any) -> dict[str, Any]:
    """The `extra` object on an `insights` or `account_insights` row.

    Empty for a row that predates the column or never asked, and for one whose
    JSON is somehow not an object. A page that renders with a column missing is
    better than one that fails on a row nobody can fix from the panel.
    """
    try:
        raw = row["extra"]
    except (IndexError, KeyError):
        return {}
    try:
        value = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


async def record_account_insights(
    conn: aiosqlite.Connection,
    *,
    account_id: str,
    platform: str,
    followers: int | None,
    extra: Mapping[str, Any] | None = None,
    on: str | None = None,
    moment: datetime | None = None,
) -> None:
    """Store today's audience reading for one destination.

    Upserted per day like `record_insights`, so four sweeps a day leave one row
    holding the last of them. A follower count the platform would not give is
    stored as null rather than as a day on which everybody left.
    """
    moment = moment or now()
    await conn.execute(
        """
        INSERT INTO account_insights
            (account_id, platform, fetched_on, followers, extra, fetched_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (account_id, fetched_on) DO UPDATE SET
            platform = excluded.platform,
            followers = COALESCE(excluded.followers, account_insights.followers),
            extra = CASE WHEN excluded.extra IN ('', '{}') THEN account_insights.extra
                         ELSE excluded.extra END,
            fetched_at = excluded.fetched_at
        """,
        (
            account_id,
            platform,
            on or moment.date().isoformat(),
            followers,
            _as_json(extra if extra is not None else {}),
            moment.isoformat(),
        ),
    )
    await conn.commit()


async def account_insights_series(
    conn: aiosqlite.Connection, account_id: str, *, days: int = 400
) -> list[Any]:
    """One destination's audience readings, oldest first."""
    return await _all(
        conn,
        """
        SELECT * FROM (
            SELECT * FROM account_insights WHERE account_id = ?
            ORDER BY fetched_on DESC LIMIT ?
        ) ORDER BY fetched_on
        """,
        (account_id, days),
    )


def _insights_where(account_id: str | None, platform: str | None) -> tuple[str, list[Any]]:
    """The two filters every reader of `insights` wants, in one place.

    `platform` exists so a caller that means "Instagram's numbers" can say so
    rather than relying on a column no other platform happens to fill, which is
    a rule that holds by accident until it does not.
    """
    clauses, args = [], []
    if account_id:
        clauses.append("account_id = ?")
        args.append(account_id)
    if platform:
        clauses.append("platform = ?")
        args.append(platform)
    return (f"WHERE {' AND '.join(clauses)}" if clauses else ""), args


async def reading_counts(
    conn: aiosqlite.Connection,
    account_id: str | None = None,
    platform: str | None = None,
) -> dict[str, int]:
    """How many daily readings each post has, which is how settled it is.

    Counted rather than aged: the sweep is what produces a reading, and a sweep
    that did not run leaves a post less settled than the calendar says. Sent to
    the Mac so `--cohorts` there can hold back the same posts the panel does;
    two views of one question disagreeing is worse than either being wrong.
    """
    where, args = _insights_where(account_id, platform)
    rows = await _all(
        conn,
        f"SELECT media_id, COUNT(*) AS readings FROM insights {where} GROUP BY media_id",
        args,
    )
    return {row["media_id"]: int(row["readings"]) for row in rows}


async def insights_series(
    conn: aiosqlite.Connection,
    account_id: str | None = None,
    platform: str | None = None,
) -> dict[str, list[Any]]:
    """Every reading ever taken, grouped by media and in date order.

    The table has kept one row per post per day since it existed and nothing
    has ever read more than the newest of them. That is the whole time
    dimension of this account's own numbers, thrown away at every question
    that was asked of it.

    What it answers is when a reading can be trusted. Every comparison here
    carries a warning that a post from this morning is not comparable with one
    from last week, and the warning was written from intuition rather than from
    this table, which knows exactly how long a Reel takes to stop moving.
    """
    where, args = _insights_where(account_id, platform)
    rows = await _all(
        conn,
        f"""
        SELECT media_id, fetched_on, views, reach, skip_rate
        FROM insights {where}
        ORDER BY media_id, fetched_on
        """,
        args,
    )
    series: dict[str, list[Any]] = {}
    for row in rows:
        series.setdefault(row["media_id"], []).append(row)
    return series


async def latest_insights(
    conn: aiosqlite.Connection,
    account_id: str | None = None,
    platform: str | None = None,
) -> dict[str, Any]:
    """The most recent reading per media, keyed by media id.

    A Reel's numbers climb for days, so "latest" is the honest answer to how it
    is doing. The per-date history stays in the table for the questions this
    cannot answer, such as whether an evening slot outperforms a morning one.

    `platform` is how a caller says "Instagram's numbers" out loud. Left off it
    answers for every platform, which is what the Posts page wants and what
    `/api/results` must not have.
    """
    where, args = _insights_where(account_id, platform)
    rows = await _all(
        conn,
        f"""
        SELECT i.* FROM insights i
        JOIN (
            SELECT media_id, MAX(fetched_on) AS newest
            FROM insights {where}
            GROUP BY media_id
        ) latest ON latest.media_id = i.media_id AND latest.newest = i.fetched_on
        """,
        args,
    )
    return {row["media_id"]: row for row in rows}


async def last_insight_fetch(
    conn: aiosqlite.Connection, account_id: str | None = None
) -> str | None:
    """When insights were last stored, so Health can say if the sweep is alive.

    A page showing numbers with no indication of their age invites trusting a
    reading from a week ago.
    """
    where, args = ("WHERE account_id = ?", (account_id,)) if account_id else ("", ())
    row = await _one(conn, f"SELECT MAX(fetched_at) FROM insights {where}", args)
    return row[0] if row and row[0] else None


async def per_post_funnel(
    conn: aiosqlite.Connection, account_id: str | None = None
) -> dict[str, dict[str, int]]:
    """The DM funnel broken down by the Reel that produced it.

    Every number here was already being written; `funnel` only ever summed it
    account-wide, so "which video actually converted" could not be asked. It is
    the question that decides what to make more of, which makes the aggregate
    the less useful of the two.
    """
    where, args = ("WHERE account_id = ?", (account_id,)) if account_id else ("", ())
    out: dict[str, dict[str, int]] = {}

    for key, sql in (
        (
            "comments_seen",
            f"SELECT media_id, COUNT(*) FROM comments_handled {where} GROUP BY media_id",
        ),
        (
            "private_replies",
            f"SELECT media_id, COUNT(*) FROM comments_handled {where}"
            f"{' AND' if where else ' WHERE'} replied_at IS NOT NULL GROUP BY media_id",
        ),
        (
            "links_sent",
            f"SELECT media_id, COUNT(*) FROM deliveries {where} GROUP BY media_id",
        ),
    ):
        for row in await _all(conn, sql, args):
            media_id = row[0]
            if media_id:
                out.setdefault(media_id, {})[key] = int(row[1])

    # Absent means zero, and every consumer would otherwise have to say so.
    for counts in out.values():
        for key in ("comments_seen", "private_replies", "links_sent"):
            counts.setdefault(key, 0)
    return out


def _repo_from_link(link: str | None) -> str | None:
    """`https://github.com/owner/repo` to `owner/repo`."""
    if not link:
        return None
    parts = [p for p in str(link).rstrip("/").split("/") if p]
    return "/".join(parts[-2:]) if len(parts) >= 2 else None


async def record_rendered(
    conn: aiosqlite.Connection,
    *,
    repo_full_name: str,
    account_id: str = "",
    run_folder: str = "",
    rendered_at: str | None = None,
    score: float = 0.0,
    score_breakdown: str = "",
) -> None:
    """Remember that a Reel for this repo has been built.

    Upserts, and keeps the first `rendered_at`. A second render of the same
    repo is the case this exists to stop, so when it happens anyway the honest
    date is the one that already made the repo redundant, not the repeat.
    """
    await conn.execute(
        """
        INSERT INTO rendered_repos
            (repo_full_name, account_id, run_folder, rendered_at, score, score_breakdown)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (repo_full_name, account_id) DO UPDATE SET
            run_folder = excluded.run_folder,
            score = excluded.score,
            score_breakdown = excluded.score_breakdown
        """,
        (
            repo_full_name,
            account_id or "",
            run_folder,
            rendered_at or datetime.now(UTC).isoformat(timespec="seconds"),
            score,
            score_breakdown,
        ),
    )
    await conn.commit()


async def rendered_repos_list(
    conn: aiosqlite.Connection,
    account_id: str | None = None,
    limit: int | None = None,
    *,
    include_unowned: bool = True,
) -> list[Any]:
    """Every repo with a Reel built for it, oldest first.

    Kept apart from `covered_repos` because the two mean different things and
    the Mac stores them differently. A commitment goes into `used_repos.json`
    and starts a cooldown; a render is a reversible "this already exists on
    disk" that discovery drops without writing anything down.

    A blank `account_id` matches every account, since a render can predate the
    account being configured and filtering it out would hide exactly the early
    records this table exists to keep.

    **The panel asks without the unowned rows.** Discovery wants them, because a
    render recorded before `--account` existed still blocks a rebuild. A page
    about one identity does not: a blank owner matched every account, so the
    second brand's page listed a repository it never touched and counted it as
    its one render. `include_unowned=False` is how a caller says whose rows.
    """
    where, args = [], []
    if account_id:
        where.append("account_id IN (?, '')" if include_unowned else "account_id = ?")
        args.append(account_id)
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    return await _all(
        conn,
        f"""
        SELECT repo_full_name, run_folder, rendered_at, score, score_breakdown
        FROM rendered_repos
        {clause}
        ORDER BY rendered_at LIMIT ?
        """,
        [*args, _sql_limit(limit)],
    )


async def rendered_at_for(
    conn: aiosqlite.Connection, repos: list[str | None]
) -> dict[str, str]:
    """When each of these repos was rendered, for the ones we have a record of.

    Deliberately not filtered by account. A render belongs to the repo and the
    machine that made it, not to a destination: one MP4 feeds the Instagram row
    and the YouTube row, and the pipeline records it once under whichever
    account it happened to have configured. Filtering by the reading account
    would leave the YouTube board with no dates at all.

    Missing is normal rather than wrong. `--unmark` deletes the row, a post
    backfilled from a live Reel never had one, and anything published before
    this table existed predates the record.
    """
    names = [r for r in dict.fromkeys(repos) if r]
    if not names:
        return {}
    marks = ",".join("?" * len(names))
    rows = await _all(
        conn,
        f"""
        SELECT repo_full_name, MIN(rendered_at) AS rendered_at
        FROM rendered_repos
        WHERE repo_full_name IN ({marks})
        GROUP BY repo_full_name
        """,
        names,
    )
    return {row["repo_full_name"]: row["rendered_at"] for row in rows}


async def forget_rendered(
    conn: aiosqlite.Connection, repo_full_name: str, account_id: str | None = None
) -> int:
    """Drop the render record, so a rejected video stops blocking its repo.

    This is what `--unmark` reaches for. Rendering is the one step in the whole
    pipeline that is meant to be free to throw away, so the record of it has to
    be as easy to delete as the folder it describes.
    """
    sql = "DELETE FROM rendered_repos WHERE repo_full_name = ?"
    args: list[Any] = [repo_full_name]
    if account_id:
        sql += " AND account_id IN (?, '')"
        args.append(account_id)
    cur = await conn.execute(sql, args)
    await conn.commit()
    return cur.rowcount or 0


async def covered_repos(
    conn: aiosqlite.Connection, account_id: str | None = None, limit: int | None = None
) -> list[Any]:
    """Every repo this account has committed to, dated by its newest commitment.

    The Mac's `data/used_repos.json` is the same list and is the one discovery
    actually reads, but it is a single JSON file on one laptop, outside git and
    outside every backup this project has. This table is on the volume that gets
    `VACUUM INTO` every six hours. Losing the laptop copy means re-covering a
    repo, which is the one mistake the cooldown exists to prevent, so the
    durable side should be able to hand it back.

    **Committed, not published.** The cooldown starts at enqueue, so a draft
    counts exactly as much as a Reel that went out three weeks ago. That is why
    this cannot reuse `published_media`, which filters to `published` and would
    silently omit everything still in the line.

    `cancelled` is the one state left out, because cancelling a post is the
    moment `--unmark` is meant to run and reporting it as covered would fight
    that by hand every time discovery runs.

    **Rendered repos are deliberately not in here.** They are a reversible
    exclusion, not a commitment, and this list is merged into the Mac's
    `data/used_repos.json`, which is the record of commitments and the thing
    the 30 day cooldown is counted from. Folding renders in would turn "I built
    a video and have not watched it yet" into a month long block on the repo,
    which is the opposite of rendering being free to throw away. They have
    their own list in `rendered_repos_list`.

    **Trial reposts are left out.** A trial starts no cooldown, and with the
    newest commitment winning its row would restart one.

    Incomplete by design: `main.py --posted` marks a repo the account posted by
    hand and never tells this service, so the Mac merges rather than replaces.
    """
    queue_where = ["state != ?", "repo_full_name IS NOT NULL", "trial = 0"]
    queue_args: list[Any] = [QUEUE_CANCELLED]
    direct_where, direct_args = [], []
    if account_id:
        queue_where.append("account_id = ?")
        queue_args.append(account_id)
        direct_where.append("account_id = ?")
        direct_args.append(account_id)

    # A queued post is registered again when it publishes, days after the
    # enqueue that started its cooldown, and a trial must not start one at all.
    # Either would move the date forward now that the newest one wins, so only
    # posts the queue does not already answer for are read from here.
    direct_where.append(
        "media_id NOT IN (SELECT media_id FROM queued_posts WHERE media_id IS NOT NULL "
        "AND (trial = 1 OR repo_full_name IS NOT NULL))"
    )
    rows = await _all(
        conn,
        f"""
        SELECT repo_full_name, link, created_at AS covered_at, 'queue' AS source
        FROM queued_posts
        WHERE {' AND '.join(queue_where)}

        UNION ALL

        SELECT NULL, link, COALESCE(published_at, registered_at), 'direct'
        FROM posts
        WHERE {' AND '.join(direct_where)}

        ORDER BY covered_at DESC LIMIT ?
        """,
        [*queue_args, *direct_args, _sql_limit(limit)],
    )

    # The table from v23 holds what the queue cannot: `--posted` repos and the
    # render host's imported list. Read for the brand this account belongs to,
    # or for every brand when unscoped, and folded in under the same rule.
    brands: list[str] = []
    if account_id:
        owner = await _one(conn, "SELECT brand FROM accounts WHERE account_id = ?", (account_id,))
        brands = [owner["brand"]] if owner and owner["brand"] else []
    table_sql = (
        "SELECT substr(subject_key, 6) AS repo_full_name, committed_at, source "
        "FROM covered_subjects WHERE subject_key LIKE 'repo:%'"
    )
    table_args: list[Any] = []
    if account_id:
        if not brands:
            table_sql += " AND 0"
        else:
            table_sql += " AND brand = ?"
            table_args.append(brands[0])
    table_rows = await _all(conn, table_sql, table_args)

    # Newest wins: a repo covered again months later is on cooldown from the
    # second time.
    newest: dict[str, dict[str, Any]] = {}
    candidates = [
        (row["repo_full_name"] or _repo_from_link(row["link"]), row["covered_at"], row["source"])
        for row in rows
    ] + [(row["repo_full_name"], row["committed_at"], row["source"]) for row in table_rows]
    for name, covered_at, source in candidates:
        if not name or not covered_at:
            continue
        seen = newest.get(name)
        if seen is None or covered_at > seen["covered_at"]:
            newest[name] = {
                "repo_full_name": name,
                "covered_at": covered_at,
                "source": source,
            }
    return sorted(newest.values(), key=lambda r: r["covered_at"], reverse=True)[:limit]


async def record_covered(
    conn: aiosqlite.Connection,
    *,
    brand: str,
    subject_key: str,
    committed_at: str,
    source: str = "",
) -> bool:
    """Merge one commitment. Returns whether anything changed.

    The newest date wins and an older one is ignored, because the cooldown
    counts from the last time the audience saw the subject. The earlier one won
    until 2026-12-25, so a person's cooldown could only ever run once: after
    their first 30 days The Whole Quote told the same story eleven times.
    """
    cur = await conn.execute(
        """
        INSERT INTO covered_subjects (brand, subject_key, committed_at, source)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (brand, subject_key) DO UPDATE SET
            committed_at = excluded.committed_at,
            source = excluded.source
        WHERE excluded.committed_at > covered_subjects.committed_at
        """,
        (brand, subject_key, committed_at, source),
    )
    await conn.commit()
    return bool(cur.rowcount)


async def forget_covered(conn: aiosqlite.Connection, *, brand: str, subject_key: str) -> int:
    """Delete one brand's commitment to a subject, for `--unmark`.

    Only the table row. A queue row still in the line keeps the repo covered
    through the derived half of `covered_repos`, which is the same rule as
    before: cancelling the post is what un-commits it there.
    """
    cur = await conn.execute(
        "DELETE FROM covered_subjects WHERE brand = ? AND subject_key = ?",
        (brand, subject_key),
    )
    await conn.commit()
    return cur.rowcount or 0


async def covered_subjects(conn: aiosqlite.Connection, brand: str) -> list[Any]:
    """Every subject one brand has committed to, any kind, oldest first."""
    return await _all(
        conn,
        "SELECT subject_key, committed_at, source FROM covered_subjects "
        "WHERE brand = ? ORDER BY committed_at",
        (brand,),
    )


# --------------------------------------------------------------------------
# Runs
# --------------------------------------------------------------------------


async def record_run(
    conn: aiosqlite.Connection,
    *,
    brand: str,
    kind: str,
    host: str,
    started_at: str,
    finished_at: str | None,
    outcome: str,
    results: str,
) -> int:
    """Open a run, or record one already finished. Returns its id."""
    cur = await conn.execute(
        """
        INSERT INTO runs (brand, kind, host, started_at, finished_at, outcome, results,
                          updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (brand, kind, host, started_at, finished_at, outcome, results, iso(now())),
    )
    await conn.commit()
    return int(cur.lastrowid)


async def finish_run(
    conn: aiosqlite.Connection, run_id: int, *, finished_at: str, outcome: str, results: str
) -> bool:
    """Close a run the host opened. False when there is no such run."""
    cur = await conn.execute(
        """
        UPDATE runs SET finished_at = ?, outcome = ?, results = ?, updated_at = ?
        WHERE id = ?
        """,
        (finished_at, outcome, results, iso(now()), run_id),
    )
    await conn.commit()
    return bool(cur.rowcount)


async def latest_run(conn: aiosqlite.Connection, brand: str) -> Any | None:
    """The most recently started run for one brand, finished or not."""
    return await _one(
        conn,
        "SELECT * FROM runs WHERE brand = ? ORDER BY started_at DESC, id DESC LIMIT 1",
        (brand,),
    )


async def brands_fed_since(conn: aiosqlite.Connection, since: datetime) -> set[str]:
    """Brands whose render host finished a run since then that queued a video."""
    rows = await _all(
        conn,
        "SELECT brand, results FROM runs WHERE outcome = 'ok' AND finished_at >= ?",
        (iso(since),),
    )
    return {
        str(row["brand"]) for row in rows
        if any(video.get("outcome") == "queued" for video in json.loads(row["results"] or "[]"))
    }


async def latest_runs(conn: aiosqlite.Connection) -> list[Any]:
    """The most recently started run for every brand that has one, by brand."""
    return await _all(
        conn,
        """
        SELECT r.* FROM runs r
        WHERE r.id = (
            SELECT id FROM runs WHERE brand = r.brand
            ORDER BY started_at DESC, id DESC LIMIT 1
        )
        ORDER BY r.brand
        """,
    )


async def published_media(
    conn: aiosqlite.Connection, account_id: str | None = None, limit: int = 100
) -> list[Any]:
    """Every Reel this account has live, newest first, for the Posts page.

    Two sources, because there are two ways a post gets published and only one
    of them leaves a queue row. `--publish` from the Mac registers the media
    with `posts` and never touches `queued_posts`, so reading the queue alone
    hid three of the first five Reels made, including the best performing one.

    A queue row carries the repo name, the cover and the caption. A `posts` row
    carries only what the poller needs, so those come back without a thumbnail
    and with the repo derived from the link. Fewer details is worth far more
    than being absent.
    """
    queue_where, queue_args = ["q.state = ?"], [QUEUE_PUBLISHED]
    direct_where, direct_args = [], []
    if account_id:
        queue_where.append("q.account_id = ?")
        queue_args.append(account_id)
        direct_where.append("p.account_id = ?")
        direct_args.append(account_id)

    direct_clause = f"AND {' AND '.join(direct_where)}" if direct_where else ""
    rows = await _all(
        conn,
        f"""
        SELECT q.media_id, q.repo_full_name, q.video_name, q.cover_name,
               q.keyword, q.link, q.permalink, q.published_at, q.recipe,
               q.hook, q.created_at, 'queue' AS source, q.trial
        FROM queued_posts q
        WHERE {' AND '.join(queue_where)} AND q.media_id IS NOT NULL

        UNION ALL

        SELECT p.media_id, NULL, NULL, NULL,
               p.keyword, p.link, NULL,
               COALESCE(p.published_at, p.registered_at), '', '', NULL,
               'direct' AS source, 0
        FROM posts p
        WHERE p.media_id NOT IN (
            SELECT media_id FROM queued_posts WHERE media_id IS NOT NULL
        ) {direct_clause}

        ORDER BY published_at DESC LIMIT ?
        """,
        [*queue_args, *direct_args, limit],
    )
    # sqlite3.Row is read-only, so the derived name is filled in here.
    out = []
    for row in rows:
        record = dict(row)
        if not record.get("repo_full_name"):
            record["repo_full_name"] = _repo_from_link(record.get("link"))
        out.append(record)
    return out


async def insights_stale_media(
    conn: aiosqlite.Connection, *, account_id: str, on: str, within_days: int = 30
) -> list[Any]:
    """Published Reels with no usable reading for `on` yet.

    Bounded by age because a Reel stops moving long before it stops existing,
    and a sweep that re-reads every post ever made grows a Graph call a day
    forever. Thirty days is well past where these settle.

    **A row with no retention counts as missing.** Adding the retention metrics
    would otherwise have taken a day to show anything: every post already had a
    row for that date, written by the previous image, so the first sweep on the
    new one skipped all of them and the feedback loop stayed empty until
    tomorrow. Any future metric would land the same way.

    Reading `skip_rate = 0` as "not measured" is the same call the Posts page
    and the results API already make. A real Reel does not score zero, and the
    cost of being wrong is one extra Graph call a sweep for a media that is not
    a Reel and never will have the number.

    **A row whose `extra` was never asked for counts as missing too**, for the
    same reason and exactly once: `'{}'` is what a read that asked and got
    nothing stores, so a post whose extras are all refused is not asked again
    until tomorrow.

    The direct half bounds on `registered_at` rather than on the post's real
    date on purpose, now that a backfill can register something published long
    before. The window is how long this keeps asking, and it starts when the
    post becomes known: a backfilled Reel gets one window from registration,
    which is what gives it a first reading at all. Its numbers settled weeks
    ago, so one reading is the whole story.
    """
    cutoff = (now() - timedelta(days=within_days)).isoformat()
    # Both publish paths, for the same reason `published_media` reads both: a
    # Reel put out by hand from the Mac has no queue row, and sweeping only the
    # queue left it with no numbers on a page that lists it.
    return await _all(
        conn,
        """
        SELECT media_id FROM (
            SELECT q.media_id AS media_id, q.published_at AS at
            FROM queued_posts q
            WHERE q.account_id = ? AND q.state = ?
              AND q.media_id IS NOT NULL AND q.published_at >= ?

            UNION ALL

            SELECT p.media_id AS media_id, p.registered_at AS at
            FROM posts p
            WHERE p.account_id = ? AND p.registered_at >= ?
              AND p.media_id NOT IN (
                  SELECT media_id FROM queued_posts WHERE media_id IS NOT NULL
              )
        ) live
        WHERE live.media_id NOT IN (
            SELECT media_id FROM insights
            WHERE fetched_on = ? AND skip_rate > 0 AND extra <> ''
        )
        ORDER BY live.at DESC
        """,
        (account_id, QUEUE_PUBLISHED, cutoff, account_id, cutoff, on),
    )


async def funnel(conn: aiosqlite.Connection, account_id: str | None = None) -> dict[str, int]:
    """The five numbers the whole mechanic exists to move."""
    where, args = ("WHERE account_id = ?", (account_id,)) if account_id else ("", ())
    counts: dict[str, int] = {}
    for name, sql in (
        ("comments_seen", f"SELECT COUNT(*) FROM comments_handled {where}"),
        (
            "private_replies",
            f"SELECT COUNT(*) FROM comments_handled {where}{' AND' if where else 'WHERE'}"
            " replied_at IS NOT NULL",
        ),
        (
            "replied_in_dm",
            f"SELECT COUNT(*) FROM conversations {where}{' AND' if where else 'WHERE'}"
            " last_inbound_at IS NOT NULL",
        ),
        (
            # Counted from `deliveries`, which is per person and per post.
            # `conversations.link_sent_at` is per person and overwritten, so
            # counting it reported one conversion for someone who converted on
            # three Reels. That is the same per-person assumption the v2
            # migration removed from the state machine and this had kept.
            "links_sent",
            f"SELECT COUNT(*) FROM deliveries {where}",
        ),
    ):
        row = await _one(conn, sql, args)
        counts[name] = int(row[0]) if row else 0
    return counts


# --------------------------------------------------------------------------
# The panel's portfolio readers
# --------------------------------------------------------------------------
#
# Grouped rather than asked once per account. Every page used to loop the
# destinations and query inside the loop, which is invisible at seven and is
# the difference between a page and a timeout at two hundred.


async def destination_activity(conn: aiosqlite.Connection) -> dict[str, dict[str, Any]]:
    """What each destination has published and read, in three grouped queries.

    Both publish paths, for the reason `published_media` reads both. The reading
    count is distinct posts rather than rows, because a post read on three days
    is one post with numbers, and "no readings for 15 published posts" is the
    sentence this exists to make possible.
    """
    out: dict[str, dict[str, Any]] = {}

    def entry(account_id: Any) -> dict[str, Any]:
        return out.setdefault(
            str(account_id),
            {"published": 0, "last_published_at": None, "readings": 0, "last_reading_at": None},
        )

    for sql, args in (
        (
            "SELECT account_id, COUNT(*), MAX(published_at) FROM queued_posts "
            "WHERE state = ? AND media_id IS NOT NULL GROUP BY account_id",
            (QUEUE_PUBLISHED,),
        ),
        (
            "SELECT account_id, COUNT(*), MAX(COALESCE(published_at, registered_at)) FROM posts "
            "WHERE media_id NOT IN (SELECT media_id FROM queued_posts WHERE media_id IS NOT NULL) "
            "GROUP BY account_id",
            (),
        ),
    ):
        for row in await _all(conn, sql, args):
            seen = entry(row[0])
            seen["published"] += int(row[1])
            seen["last_published_at"] = max(
                (stamp for stamp in (seen["last_published_at"], row[2]) if stamp), default=None
            )
    for row in await _all(
        conn,
        "SELECT account_id, COUNT(DISTINCT media_id), MAX(fetched_at) FROM insights "
        "GROUP BY account_id",
    ):
        seen = entry(row[0])
        seen["readings"] = int(row[1])
        seen["last_reading_at"] = row[2]
    return out


async def tiktok_refresh_expiries(conn: aiosqlite.Connection) -> dict[str, str]:
    """When each TikTok refresh token lapses, keyed by open id.

    The panel read `accounts.token_expires_at` for every platform, which TikTok
    never fills, and printed "?" for a credential this table knows has a year
    left.
    """
    rows = await _all(conn, "SELECT open_id, refresh_expires_at FROM tiktok_credentials")
    return {str(row[0]): str(row[1] or "") for row in rows}


async def last_rendered(
    conn: aiosqlite.Connection, account_ids: Iterable[str], *, include_unowned: bool = False
) -> str | None:
    """The newest render recorded for any of these destinations.

    The only heartbeat the render host leaves on this side. A host that stops
    rendering is invisible from every metric that starts at the queue, and the
    newest `rendered_at` per identity is what can say so days before the feed
    goes dark.
    """
    ids = [str(one) for one in account_ids if one]
    if include_unowned:
        ids.append("")
    if not ids:
        return None
    row = await _one(
        conn,
        "SELECT MAX(rendered_at) FROM rendered_repos "
        f"WHERE account_id IN ({','.join('?' * len(ids))})",
        ids,
    )
    return row[0] if row and row[0] else None


async def search_queue(conn: aiosqlite.Connection, query: str, limit: int = 120) -> list[Any]:
    """Queue rows whose hook, repository, title or file name contains `query`.

    Every row ever queued, published or not, because "which video was the one
    about Cook" is asked about the past more often than about the line.
    """
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{escaped}%"
    return await _all(
        conn,
        """
        SELECT * FROM queued_posts
        WHERE hook LIKE ? ESCAPE '\\' OR repo_full_name LIKE ? ESCAPE '\\'
           OR title LIKE ? ESCAPE '\\' OR video_name LIKE ? ESCAPE '\\'
        ORDER BY COALESCE(published_at, created_at) DESC
        LIMIT ?
        """,
        (pattern, pattern, pattern, pattern, limit),
    )
