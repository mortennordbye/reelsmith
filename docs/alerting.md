# Alerting

This text moved here from `CLAUDE.md`. The rules an agent must follow stay in `CLAUDE.md`.

**Alerting lives in homelab, not in this process.** Prometheus scrapes the
gateway and `k8s/talos/apps/reelsmith/monitoring.yaml` holds the rules;
Alertmanager already has a Discord receiver on `#homelab-alerts`. A Discord
webhook in the gateway was written and thrown away: it duplicated that, needed a
second webhook secret, and had one fatal gap, which is that an in-process
notifier is silent exactly when the process is wedged. `ReelsmithPollerStalled`
and `ReelsmithSchedulerStalled` are the alerts that catch it, and only something
outside the process can raise them.

What this repo owes that arrangement is metrics that move:

- **Every terminal failure has to reach a counter.** The `no video file` path
  never asks Meta for anything and for a while it was also the only failure
  Prometheus could not see, so a post dying for want of a file was invisible to
  `ReelsmithPublishFailing` while every other failure fired it.
- **A claim nobody finished is a terminal failure that never reached one.**
  `claimed` is held for one publish attempt and is deliberately never swept back
  automatically, because Meta may have accepted the post. But a process dying
  between the container and `media_publish` leaves the row there with no
  `failure`, so the admin UI showed it as an ordinary recent post, `cancel`
  refused it as mid-flight, and nothing alerted. Row 55 sat that way for nine
  days with its container already in ERROR at Meta. `claimed_at` (schema 18)
  is what makes a claim held for ninety seconds distinguishable from one held
  for nine days; `CLAIM_STALE_AFTER` is an hour, and past it the row reaches
  `reelsmith_stale_claims` and becomes cancellable from the panel. Still
  nothing automatic: the gauge and the button only make the decision available,
  because only the account can say whether the post went out.
- **`queue_depth` is filled in at scrape time**, in the `/metrics` route rather
  than from the scheduler tick. It is a gauge describing a table, so the honest
  value is what the table says now; and the scheduler is off by default, which
  would have left the gauge empty on exactly the deployments where a stuck post
  goes unnoticed longest.
- **An empty slot is counted by brand, platform and kind**, since 2026-12-12,
  and the rule in homelab decides which ones alert. Two are empty on purpose:
  dumbrenders, whose videos are made by hand and queued with `--adopt`, and
  the `kind=trial` lane, which nothing fills daily yet. Unlabelled, the rule
  could alert on every empty slot or none, and a warning that fires every
  morning for a known reason trains everyone to ignore the one that matters.
  When a daily trial job exists, take `kind!="trial"` out of the rule.
- **Publish a series per state including the empty ones.** A gauge that only
  reports what exists leaves `failed` at its last non-zero value forever, and
  the alert that fired on it never resolves.
