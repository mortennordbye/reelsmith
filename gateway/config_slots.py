"""The declared schedule, `GATEWAY_SLOTS`, brought into the database.

Read at boot, and again when a destination is registered: a `brand=` line
covers every platform a brand has, and a channel registered between two
restarts had no slot, so everything queued to it waited with nothing to say so.
"""

from __future__ import annotations

import logging

import aiosqlite

from gateway import db, schedule
from gateway.config import GatewaySettings

log = logging.getLogger(__name__)


async def apply_config_slots(conn: aiosqlite.Connection, cfg: GatewaySettings) -> None:
    """Bring the declared schedule into the database, or refuse to start.

    A typo in `GATEWAY_SLOTS` fails the boot rather than starting with a
    schedule that quietly lost a line. The pod crashlooping with the offending
    line in the log is a much shorter debug than an account that stopped
    posting on Saturdays for no visible reason.
    """
    if not cfg.slots.strip():
        return

    specs = schedule.parse_slots(
        cfg.slots,
        default_tz=cfg.default_timezone,
        default_jitter=cfg.default_jitter_minutes,
    )
    # A line may name its own destination, which is how one config holds
    # several channels. Lines that do not belong to GATEWAY_SLOTS_ACCOUNT, or
    # to the single registered Instagram account when that is unambiguous.
    by_account: dict[str, list[schedule.SlotSpec]] = {}
    for spec in (s for s in specs if s.account):
        by_account.setdefault(spec.account, []).append(spec)

    unresolved = False

    # A `brand=` line is every destination that identity holds, which is what
    # makes registering a fifth platform cost no edit to this config. It is
    # resolved here rather than at fire time so that a brand naming nothing
    # fails the same way an unnamed line does, at boot, loudly.
    for spec in (s for s in specs if s.brand):
        found = await db.accounts_for_brand(conn, spec.brand)
        if not found:
            # The same reasoning as the unnamed case below, and the same
            # answer. A brand matching no account is "I could not work out
            # whose this is", not "nobody claims these, delete them", and the
            # difference matters because the sweep reads an account's absence
            # from the config as an instruction to delete its slots. Freezing
            # costs a schedule that stays as it was until somebody fixes the
            # spelling. Not freezing costs every slot of every account whose
            # only line was this one, at boot, on a pod that comes up healthy.
            unresolved = True
            log.error(
                "The slot line for brand %r matches no registered account, so the "
                "schedule is frozen at whatever is already in the database. Check "
                "the spelling against `GET /api/accounts`, or register that "
                "destination first.",
                spec.brand,
            )
            continue
        for account in found:
            by_account.setdefault(account, []).append(spec)

    unnamed = [s for s in specs if not s.account and not s.brand]
    if unnamed:
        account = cfg.slots_account.strip()
        if not account:
            # Instagram rows only. Registering a channel would otherwise take
            # the count past one and stop applying a schedule that had worked
            # for months, which is the failure this function exists to prevent.
            accounts = await db.all_accounts(conn, platform=db.PLATFORM_INSTAGRAM)
            if len(accounts) == 1:
                account = str(accounts[0]["account_id"])
        if account:
            by_account.setdefault(account, []).extend(unnamed)
        else:
            # Only the ambiguous lines are dropped. The ones naming an account
            # are not ambiguous and applying them is strictly better than
            # applying nothing.
            unresolved = True
            log.error(
                "%d slot line(s) name no account and it could not be resolved, so "
                "the schedule is frozen at whatever is already in the database. "
                "Set GATEWAY_SLOTS_ACCOUNT, or add account=<id> to those lines.",
                len(unnamed),
            )

    # An account whose lines were all removed from config keeps its rows unless
    # it is visited with an empty list, and would go on publishing on a
    # schedule nobody can see any more.
    #
    # **Not while a line is unresolved.** The sweep reads an account's absence
    # from the config as an instruction to delete its slots, and an unresolved
    # line is an account this function could not name rather than an account
    # nobody named. Registering a second Instagram account is enough to make
    # the difference: the resolve-by-count above stops firing, the unnamed
    # lines are dropped, and then account 1 is visited with an empty list and
    # its three slots are deleted at boot. The pod comes up healthy and the
    # feed stops, which is the loudest thing here failing the quietest way.
    # Reproduced on 2026-08-26 and written up as F0 in
    # docs/multi-destination-audit.md.
    #
    # Freezing is the conservative half of the trade and it is not free: an
    # account whose lines really were deleted keeps posting until the config is
    # fixed. That is recoverable and visible in the panel, where deleting a
    # working schedule is neither.
    if not unresolved:
        for account in await db.config_slot_accounts(conn):
            by_account.setdefault(account, [])

    for account, group in by_account.items():
        # Trial Reels are an Instagram feature. A trial line on a brand covers
        # its other destinations too, where the slot could only ever starve, so
        # those get the line's normal slots and not this one.
        row = await db.get_account(conn, account)
        platform = str(row["platform"] or db.PLATFORM_INSTAGRAM) if row is not None else ""
        if platform and platform != db.PLATFORM_INSTAGRAM:
            group = [s for s in group if not s.trial]
        applied, removed = await db.sync_config_slots(conn, account, group)
        # The deletion said "Applied 0 slot(s)" at INFO, next to a warning
        # describing a different symptom, which is how it went unnoticed. It
        # says what it did now.
        if removed:
            log.warning(
                "Removed %d config slot(s) for %s, which GATEWAY_SLOTS no longer declares.",
                removed, account,
            )
        log.info("Applied %d slot(s) from config for %s", applied, account)
