"""Asyncio-native cron scheduler and v1 schedule entries. See docs/ARCHITECTURE.md Section 11.3.

Implements Decision 4 (CHANGELOG): a single asyncio background task computes
the next firing across all `CronEntry` tuples, sleeps until that moment,
enqueues the matching `Job`, then recomputes. No external scheduling library.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from jobs.base import JobProcessor
from jobs.models import Job, JobPriority, JobStatus, JobType
from utils.time import awake_seconds, from_epoch, local_timezone_name, now_epoch, resolve_timezone, to_epoch

if TYPE_CHECKING:
    from jobs.cron_store import UserCronStore

logger = logging.getLogger(__name__)

WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

# Why a firing ran after its slot, kept on the job so the run can say so. A
# sleeping Mac runs nothing: the 07:00 briefings ran at 07:47 and 08:58 on two
# mornings the lid was closed, and were listed at 07:00 as if on time.
ASLEEP = "the computer was asleep"
NORTH_WAS_OFF = "north was not running"
# A wait in which the wall clock ran this far ahead of the awake clock was spent asleep.
_ASLEEP_AFTER = timedelta(seconds=60)


WEEKDAYS = frozenset({0, 1, 2, 3, 4})
WEEKENDS = frozenset({5, 6})
_EVERY_DAY = frozenset(range(7))


def normalise_weekdays(value: object) -> frozenset[int] | None:
    """Coerce a stored or caller-supplied weekday selection to the canonical form.

    ``None`` means every day, and so does any selection that names all seven -
    "Mon through Sun" and "daily" are the same rule, and keeping two spellings of
    it would let ``describe()`` say "every Mon, Tue, Wed, Thu, Fri, Sat, Sun".
    A lone integer is accepted because that is what single-day schedules were
    stored as before this field held a set.
    """
    if value is None:
        return None
    days = frozenset({int(value)}) if isinstance(value, int) else frozenset(int(day) for day in value)
    if not days:
        return None
    for day in days:
        if not 0 <= day <= 6:
            raise ValueError(f"weekday must be in [0, 6], got {day}")
    return None if days == _EVERY_DAY else days


@dataclass(frozen=True)
class CronEntry:
    """One scheduled job. `weekdays` is a set of 0=Mon..6=Sun, or None for daily.

    `hour`/`minute` are wall-clock time in `tz` (an IANA name; None means
    North's configured zone), never UTC. A wall-clock recurrence is a rule, not
    an instant: "07:00 in Asia/Kolkata" stays 07:00 across a DST shift. A fixed
    interval is intentionally different and carries ``interval_minutes`` plus an
    epoch anchor. Every instant either rule produces is rendered in local time.

    `weekdays` is a set rather than a single day because the most ordinary
    request there is - "every weekday at 9:30" - cannot be said with one day and
    is not daily either. Held as one int, that request reached the tool as a list
    and died in `int()`, so north could schedule Tuesdays but not weekdays.
    """

    name: str
    agent: str
    task: str
    hour: int
    minute: int
    # Fixed interval schedules are anchored to their creation instant. When set,
    # hour/minute/weekdays are retained only for storage compatibility and are
    # not used to calculate firings.
    interval_minutes: int | None = None
    anchor_epoch: float | None = None
    weekdays: frozenset[int] | None = None
    tz: str | None = None
    enabled: bool = True
    # A short human title. `name` is the key a schedule is addressed by and
    # `task` is the prompt that runs; before this, one field was all three at
    # once, so a routine could not be given a readable title without changing
    # what it did. Empty on rows written before labels existed - `title` falls
    # back to the prompt for those.
    label: str = ""
    # Optional named skill/playbook to apply when this schedule fires.
    skill: str = ""
    # Optional named declarative flow to execute when this schedule fires.
    flow: str = ""
    # A reminder: delivered to the user as it is when this schedule fires, with no flow and no model.
    message: str = ""
    # What this schedule is for, in a sentence. Only the built-ins carry one:
    # a routine the user wrote explains itself through its prompt, but a
    # built-in whose prompt is an internal slug does not. "task_context_cleanup"
    # told the reader nothing about what runs at 3 a.m. or why they want it to.
    description: str = ""
    # When the schedule was made, for a stored one. A slot before it was never
    # missed: a 03:30 check added at 11:06 ran at 15:16, when north restarted
    # and caught up "today's 03:30". None for the built-ins, which ship with north.
    created_epoch: float | None = None
    # When it last changed what it runs on, or was switched back on.
    effective_epoch: float | None = None

    def __post_init__(self) -> None:
        if not (0 <= self.hour <= 23):
            raise ValueError(f"hour must be in [0, 23], got {self.hour}")
        if not (0 <= self.minute <= 59):
            raise ValueError(f"minute must be in [0, 59], got {self.minute}")
        if self.interval_minutes is not None:
            if self.interval_minutes < 1:
                raise ValueError(f"interval_minutes must be at least 1, got {self.interval_minutes}")
            if self.anchor_epoch is None:
                object.__setattr__(self, "anchor_epoch", now_epoch())
        # Frozen, so the canonical form is written back through object.__setattr__:
        # every reader downstream can then assume "None means daily" without
        # re-deriving it from a set of seven.
        object.__setattr__(self, "weekdays", normalise_weekdays(self.weekdays))

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> CronEntry:
        """Build an entry from a `UserCronStore` row."""
        return cls(
            name=row["name"],
            agent=row["agent"],
            task=row["task"],
            hour=row["hour"],
            minute=row["minute"],
            interval_minutes=row.get("interval_minutes"),
            anchor_epoch=row.get("anchor_epoch"),
            weekdays=row.get("weekdays"),
            tz=row.get("tz"),
            enabled=bool(row.get("enabled", True)),
            label=row.get("label") or "",
            skill=row.get("skill") or "",
            flow=row.get("flow") or "",
            message=row.get("message") or "",
            created_epoch=row.get("created_epoch"),
            effective_epoch=row.get("effective_epoch"),
        )

    @property
    def title(self) -> str:
        """What to call this schedule in a list. The prompt, until it has a name."""
        return self.label or self.task

    @property
    def zone_name(self) -> str:
        """Flow schedules follow settings; legacy non-flow entries retain their zone."""
        if self.flow:
            return local_timezone_name()
        return self.tz or local_timezone_name()

    def describe(self) -> str:
        """One line a person can check: "weekdays at 07:00 (Asia/Kolkata)"."""
        if self.interval_minutes is not None:
            return self.cadence
        return f"{self.cadence} at {self.hour:02d}:{self.minute:02d} ({self.zone_name})"

    @property
    def cadence(self) -> str:
        """How often this runs, in the words a person would use for it."""
        if self.interval_minutes is not None:
            unit = "minute" if self.interval_minutes == 1 else "minutes"
            return f"every {self.interval_minutes} {unit}"
        if self.weekdays is None:
            return "daily"
        if self.weekdays == WEEKDAYS:
            return "weekdays"
        if self.weekdays == WEEKENDS:
            return "weekends"
        if len(self.weekdays) == 6:
            # Six days listed out is a sentence nobody reads to the end of.
            (missing,) = _EVERY_DAY - self.weekdays
            return f"every day except {WEEKDAY_NAMES[missing]}"
        return "every " + ", ".join(WEEKDAY_NAMES[day] for day in sorted(self.weekdays))


def _wall_clock_on(entry: CronEntry, day) -> datetime:
    """Materialise one local date, with an explicit daylight-saving policy.

    A time skipped by the spring transition advances by the size of the gap
    (02:30 becomes 03:30). A repeated time in autumn uses its first occurrence.
    Round-tripping through UTC both detects and normalises the skipped case.
    """
    zone = resolve_timezone(entry.zone_name)
    candidate = datetime(day.year, day.month, day.day, entry.hour, entry.minute, tzinfo=zone, fold=0)
    return candidate.astimezone(UTC).astimezone(zone)


def _instant(dt: datetime) -> datetime:
    """Compare aware datetimes as instants even when both carry the same zone."""
    return dt.astimezone(UTC)


def next_firing(entry: CronEntry, after: datetime) -> datetime:
    """Return the first firing time strictly after `after` for `entry`.

    Pure function - no side effects, no I/O. Same `after` always yields the
    same answer, which makes the scheduler testable without mocking the clock
    in the surrounding async code.

    The arithmetic runs on the wall clock of the entry's zone, so a daily 07:00
    stays 07:00 through a DST shift rather than sliding by an hour. The returned
    datetime is aware, so callers comparing it to a UTC clock compare instants.
    """
    if entry.interval_minutes is not None:
        anchor = float(entry.anchor_epoch or to_epoch(after))
        after_epoch = to_epoch(after)
        period = entry.interval_minutes * 60
        if after_epoch < anchor:
            return from_epoch(anchor)
        periods = int((after_epoch - anchor) // period) + 1
        return from_epoch(anchor + periods * period)

    zone = resolve_timezone(entry.zone_name)
    day = after.astimezone(zone).date()
    candidate = _wall_clock_on(entry, day)
    if _instant(candidate) <= _instant(after):
        day += timedelta(days=1)
        candidate = _wall_clock_on(entry, day)
    if entry.weekdays is None:
        return candidate
    # Step a day at a time rather than computing an offset to one weekday: with a
    # set, the answer is the nearest member, and stepping is the reading of that.
    # Whole days are added to the *wall clock*, so an 07:00 rule stays 07:00 when
    # the walk crosses a DST boundary.
    for _ in range(7):
        if candidate.weekday() in entry.weekdays:
            return candidate
        day += timedelta(days=1)
        candidate = _wall_clock_on(entry, day)
    raise ValueError(f"{entry.name} has no runnable weekday")  # pragma: no cover - normalise_weekdays


def previous_firing(entry: CronEntry, at: datetime) -> datetime:
    """Return the most recent firing time at or before `at` for `entry`.

    The inverse of `next_firing`: used on startup to find the slot a cron should
    have run in, so a firing missed while north was down can be caught up.
    """
    if entry.interval_minutes is not None:
        anchor = float(entry.anchor_epoch or to_epoch(at))
        at_epoch = to_epoch(at)
        period = entry.interval_minutes * 60
        periods = max(0, int((at_epoch - anchor) // period))
        return from_epoch(anchor + periods * period)

    zone = resolve_timezone(entry.zone_name)
    day = at.astimezone(zone).date()
    candidate = _wall_clock_on(entry, day)
    if _instant(candidate) > _instant(at):
        day -= timedelta(days=1)
        candidate = _wall_clock_on(entry, day)
    if entry.weekdays is None:
        return candidate
    for _ in range(7):
        if candidate.weekday() in entry.weekdays:
            return candidate
        day -= timedelta(days=1)
        candidate = _wall_clock_on(entry, day)
    raise ValueError(f"{entry.name} has no runnable weekday")  # pragma: no cover - normalise_weekdays


def next_firing_epoch(entry: CronEntry, after_epoch: float | None = None) -> float:
    """Return the entry's next firing as an epoch - the storage/display currency."""
    return to_epoch(next_firing(entry, from_epoch(after_epoch if after_epoch is not None else now_epoch())))


def next_due_entry(entries: list[CronEntry], after: datetime) -> tuple[CronEntry, datetime] | None:
    """Return the earliest-firing entry across `entries`, or None if empty."""
    if not entries:
        return None
    fired = [(e, next_firing(e, after)) for e in entries]
    fired.sort(key=lambda pair: pair[1])
    return fired[0]


class CronScheduler:
    """Sleep until the next scheduled firing, enqueue, repeat.

    `clock` is injectable for testing. The default uses UTC.
    Accepts an optional `cron_store` for user-defined entries that are loaded
    each iteration so newly added schedules take effect within 60 seconds.
    """

    def __init__(
        self,
        processor: JobProcessor,
        entries: list[CronEntry],
        cron_store: UserCronStore | None = None,
        clock: Callable[[], datetime] | None = None,
        awake_clock: Callable[[], float] = awake_seconds,
    ) -> None:
        self._processor = processor
        self._builtin_entries = list(entries)
        self._cron_store = cron_store
        self._clock = clock or (lambda: datetime.now(UTC))
        self._awake_clock = awake_clock
        # name -> when this north first had it, for schedules that carry no creation time.
        self._first_seen: dict[str, float] = {}

    async def _dated(self, entry: CronEntry) -> CronEntry:
        """*entry* with the time it began to exist here, when it carries none of its own.

        A built-in ships with north, so it had no creation time and counted as there at every
        past slot: a fresh install's first start ran each built-in flow at once, "16 h late:
        north was not running". It exists from when this north first had it, or, if it has fired
        here before, from its earliest firing still in the queue, so an upgraded north keeps its
        catch-up. Without a store to record it in, it stays undated, as before.
        """
        if self._cron_store is None or entry.created_epoch is not None or entry.effective_epoch is not None:
            return entry
        if entry.name not in self._first_seen:
            fired = await self._processor.first_firing_epoch(entry.name)
            now = to_epoch(self._clock())
            self._first_seen[entry.name] = await self._cron_store.first_seen(
                entry.name, min(fired, now) if fired is not None else now
            )
        return dataclasses.replace(entry, created_epoch=self._first_seen[entry.name])

    async def _all_entries(self) -> list[CronEntry]:
        """Every entry that should fire: built-ins, plus the user's own that are not paused.

        A paused entry is dropped here rather than skipped at firing time, so it
        never becomes the "next due" entry the loop sleeps until - otherwise the
        scheduler would wake for work it has already decided not to do.
        """
        entries = list(self._builtin_entries)
        if self._cron_store is not None:
            try:
                entries = merge_entries(entries, await self._cron_store.list())
            except Exception:
                logger.exception("CronScheduler: failed to load user cron entries")
        enabled = [entry for entry in entries if entry.enabled]
        try:
            return [await self._dated(entry) for entry in enabled]
        except Exception:
            logger.exception("CronScheduler: could not date schedules that carry no creation time")
            return enabled

    def build_job(self, entry: CronEntry, scheduled_at: datetime, late_because: str = "") -> Job:
        """Construct the `Job` that will be enqueued for one firing of `entry`.

        *late_because* is why the firing is late (`ASLEEP`, `NORTH_WAS_OFF`), when it is.
        """
        return Job(
            job_id=_firing_id(entry.name, scheduled_at),
            type=JobType.CRON,
            agent=entry.agent,
            task=entry.task,
            payload={
                "cron_entry": entry.name,
                **({"skill": entry.skill} if entry.skill else {}),
                **({"flow": entry.flow} if entry.flow else {}),
                **({"message": entry.message, "label": entry.title} if entry.message else {}),
                **({"late_because": late_because} if late_because else {}),
            },
            priority=JobPriority.MEDIUM,
            scheduled_at=scheduled_at,
        )

    # On startup, catch up any firing missed while north was down within this
    # window - so e.g. the morning briefing runs when you next open north, even
    # hours late. Deduped per slot (see _already_fired) so a restart never re-runs
    # a job that already fired for its scheduled slot.
    _STARTUP_CATCHUP: timedelta = timedelta(hours=24)

    def _cannot_schedule(self) -> bool:
        return not self._builtin_entries and self._cron_store is None

    async def _already_fired(self, entry: CronEntry, slot: datetime) -> bool:
        """True if this entry's slot already ran, or is still running.

        Keeps the wide catch-up window idempotent: a given scheduled slot fires at
        most once, no matter how often north restarts within the window.

        A firing that *failed* does not count, because the slot never produced
        what it was for. Asking only whether a job had been enqueued is how one
        bad morning cost a whole day: the 08:00 briefing died at the planner, and
        every restart that day looked at the failed job, called the slot spent,
        and declined to try again.
        """
        try:
            jobs = await self._processor.list_jobs(limit=200)
        except Exception:
            logger.warning("CronScheduler: could not read job history for catch-up dedup")
            return False
        return any(
            (job.payload or {}).get("cron_entry") == entry.name
            and job.scheduled_at is not None
            and job.scheduled_at >= slot
            and job.status is not JobStatus.FAILED
            for job in jobs
        )

    async def _catch_up(self, entries: list[CronEntry], now: datetime) -> None:
        """On startup, enqueue any firing missed while north was down (within window)."""
        window_start = now - self._STARTUP_CATCHUP
        for entry in entries:
            slot = previous_firing(entry, now)
            if slot < window_start or not _existed_at(entry, slot) or await self._already_fired(entry, slot):
                continue
            logger.info("CronScheduler: catching up missed firing %s (slot %s)", entry.name, slot.isoformat())
            await self._processor.enqueue(self.build_job(entry, slot, late_because=NORTH_WAS_OFF))

    async def _is_already_running(self, entry: CronEntry) -> bool:
        """Return True if a prior firing of this entry is still due or running."""
        try:
            return await self._processor.has_active_firing(entry.name)
        except Exception:
            logger.warning("CronScheduler: could not check for running jobs, proceeding")
        return False

    async def _execute_due_entry(
        self, due: tuple[CronEntry, datetime], now: datetime, entries: list[CronEntry]
    ) -> None:
        entry, firing = due
        delay = max(0.0, (firing - now).total_seconds())
        awake_before = self._awake_clock()
        await asyncio.sleep(min(delay, 60.0))
        now_after_sleep = self._clock()
        asleep_for = (now_after_sleep - now) - timedelta(seconds=self._awake_clock() - awake_before)
        late_because = ASLEEP if asleep_for > _ASLEEP_AFTER else ""
        if firing <= now_after_sleep:
            oldest = now_after_sleep - self._STARTUP_CATCHUP
            for e in entries:
                slot = previous_firing(e, now_after_sleep)
                # Every slot that came due during the wait fires, however long the
                # wait was. A Mac asleep from 00:35 to 08:08 wakes inside a single
                # capped sleep; firing only "the last minute" ran the 03:00 job the
                # loop was waiting on and silently dropped both 07:00 briefings.
                if slot == firing or max(now, oldest) < slot <= now_after_sleep:
                    if not _existed_at(e, slot) or await self._already_fired(e, slot):
                        continue
                    if await self._is_already_running(e):
                        logger.info("CronScheduler: skipping %s - prior run still active", e.name)
                        continue
                    await self._processor.enqueue(self.build_job(e, slot, late_because=late_because))

    async def run(self) -> None:
        """Loop forever: pick the next due entry, sleep, enqueue, repeat.

        Sleep is capped at 60 s so user-added entries take effect within a minute.
        On the first iteration, firings missed while north was down (within
        _STARTUP_CATCHUP) are caught up - each missed slot enqueued once, deduped so
        restarts never double-fire. Returns only on cancellation.
        """
        if self._cannot_schedule():
            return
        first_tick = True
        while True:
            entries = await self._all_entries()
            if not entries:
                await asyncio.sleep(60)
                continue
            now = self._clock()
            if first_tick:
                await self._catch_up(entries, now)
                first_tick = False
            due = next_due_entry(entries, now)
            if due is None:
                await asyncio.sleep(60)
                continue
            await self._execute_due_entry(due, now, entries)


def _existed_at(entry: CronEntry, slot: datetime) -> bool:
    """Whether *entry*, as it is now, was there at *slot*: only a schedule that existed can miss a run.

    Its effective time moves when it is retimed or switched back on. A 09:00 moved to 10:30, and
    a slot passed while paused, used to run at the next start as if north had been off.
    """
    since = entry.effective_epoch if entry.effective_epoch is not None else entry.created_epoch
    return since is None or to_epoch(slot) >= since


def _firing_id(name: str, slot: datetime) -> str:
    """The one job id for this schedule's firing at *slot*, so firing it twice is the same job."""
    return hashlib.sha256(f"{name}:{to_epoch(slot)}".encode()).hexdigest()[:32]


# See docs/ARCHITECTURE.md Section 11.3 and docs/design/schedule-provisioning.md.
# weekday: 0=Mon … 6=Sun, None = daily. tz is unset, so the hours below are the
# user's own local wall clock: a briefing at 08:00 means 08:00 where they live.
#
# There are two kinds of schedule north does not require the user to type out,
# and they are NOT the same thing:
#
#   SYSTEM_CRON_ENTRIES  - self-maintenance north runs on *itself*. Part of the
#       install, not the user's list. Shipped as constants, layered under any
#       stored override by merge_entries, read-only-except-retime/pause, and a
#       delete restores the shipped default rather than removing it.
#
#   PROVISIONED_CRON_ENTRIES - schedules a *fresh install* should start with, but
#       which are the user's own the instant they exist (none are shipped today). They
#       are seeded into user_cron_entries once, by provision_default_schedules(),
#       then behave exactly like a user-created schedule: fully editable, and
#       deletable for good. They are data, not code - so the constant below can be
#       deleted and a north update simply picks the stored row up.
#
# Anything tied to one person's routine that north does NOT seed is theirs to add
# with `create_flow` action `schedule`.

# A fixed start for north's hourly flows, so a restart does not move them: they run at 22 and 52
# minutes past each hour, away from the full hour, where people schedule their own flows.
_HOURLY_ANCHOR = 1_700_000_520.0  # 2023-11-14 22:22:00 UTC

SYSTEM_CRON_ENTRIES: list[CronEntry] = [
    CronEntry(
        name="task_context_cleanup",
        label="Nightly cleanup",
        description=(
            "Housekeeping north runs on itself: closes tasks left half-finished, deletes the databases, "
            "ledger entries, routing records and handoff files of runs that are old enough to have stopped "
            "mattering, and retires learned skills whose tasks keep failing. Without it north's storage "
            "grows for as long as it is installed."
        ),
        agent="system",
        task="Nightly cleanup",
        flow="nightly-cleanup",
        hour=3,
        minute=0,
    ),
    CronEntry(
        name="nightly_check",
        label="Nightly check",
        description=(
            "Checks that your model providers, coding agents, browser profiles, Telegram and MCP servers still "
            "work, and that your schedules can run. Tells you only what you can correct, and how. It asks each "
            "provider and coding agent one small question, which uses a little of your plan."
        ),
        agent="system",
        task="Nightly check",
        flow="nightly-check",
        hour=3,
        minute=30,
    ),
    CronEntry(
        name="waiting_cards_reminder",
        label="Waiting cards reminder",
        description=(
            "Tells you what is still waiting for your answer. Cards never expire, so north reminds "
            "you of them instead. Sends nothing when nothing is waiting."
        ),
        agent="system",
        task="Remind about waiting cards",
        flow="waiting-cards-reminder",
        hour=9,
        minute=0,
    ),
    # North's own work on a clock is a flow, like any other (one mechanism): it was four loops, each
    # with its own timer, that no page showed and no card reported when they failed.
    CronEntry(
        name="fact_upkeep",
        label="Fact upkeep",
        description=(
            "Stops recalling facts whose last day has passed and rewrites your profile from the facts, "
            "so it never says what has stopped being true."
        ),
        agent="system",
        task="Fact upkeep",
        flow="fact-upkeep",
        hour=0,
        minute=5,
    ),
    CronEntry(
        name="rules_to_confirm",
        label="Rules to confirm",
        description=(
            "Asks you about what north's approval model decided for you more than once, so your answer "
            "becomes a rule for all of north."
        ),
        agent="system",
        task="Rules to confirm",
        flow="rules-to-confirm",
        hour=8,
        minute=0,
    ),
    CronEntry(
        name="episode_memory",
        label="Episode memory",
        description="Writes a short note about each finished task, which north recalls in later tasks.",
        agent="system",
        task="Episode memory",
        flow="episode-memory",
        hour=0,
        minute=0,
        interval_minutes=60,
        anchor_epoch=_HOURLY_ANCHOR,
    ),
    CronEntry(
        name="skill_learning",
        label="Skill learning",
        description="Turns tasks that worked into learned skills north can use again.",
        agent="system",
        task="Skill learning",
        flow="skill-learning",
        hour=0,
        minute=0,
        interval_minutes=60,
        anchor_epoch=_HOURLY_ANCHOR + 30 * 60,
    ),
]

# Seeded into the user's own schedule store once (see provision_default_schedules).
# Empty on purpose: a fresh install starts with no schedules of its own. Routines
# such as a daily news briefing are personal - the person who wants one builds it as
# a flow and schedules it - so nothing here may name a flow that north does not
# itself ship. The mechanism stays for a default north ever does want to seed.
PROVISIONED_CRON_ENTRIES: list[CronEntry] = []

# The schedules that fire from code, layered under user overrides by the scheduler.
# Only system upkeep runs this way now; provisioned defaults run as stored rows.
V1_CRON_ENTRIES: list[CronEntry] = list(SYSTEM_CRON_ENTRIES)


# The system built-ins, addressable by name so a stored override row can stand in
# for one. Provisioned defaults are deliberately NOT here: once seeded they are
# plain user rows, so merge_entries / apply_shipped_defaults must not treat them
# as overridable constants (that would pin their description and refuse deletion).
BUILTIN_BY_NAME: dict[str, CronEntry] = {entry.name: entry for entry in SYSTEM_CRON_ENTRIES}

# Provisioned defaults, addressable by name for the one-time seed only.
_PROVISIONED_BY_NAME: dict[str, CronEntry] = {entry.name: entry for entry in PROVISIONED_CRON_ENTRIES}


def merge_entries(builtins: list[CronEntry], user_rows: list[Mapping[str, Any]]) -> list[CronEntry]:
    """The schedules that actually apply: shipped defaults, then what the user changed.

    A stored row whose name matches a built-in *replaces* it rather than sitting
    alongside it, which is what makes a built-in editable at all. Shipping a
    schedule as a constant made it unreachable: the daily briefing was created
    by asking north for it, got written into the source, and from then on could
    not be moved, paused or retimed by the person whose briefing it was.

    Deleting the stored row restores the shipped default, so an edit is always
    reversible and nothing has to be repaired by hand.
    """
    by_name = {entry.name: entry for entry in builtins}
    for row in user_rows:
        try:
            stored = apply_shipped_defaults(CronEntry.from_row(row))
        except (ValueError, TypeError, KeyError) as error:
            logger.error("Schedule %r is unreadable and will not run: %s", row.get("name"), error)
            continue
        by_name[stored.name] = stored
    return list(by_name.values())


def broken_schedules(user_rows: list[Mapping[str, Any]]) -> list[str]:
    """The names of stored schedules that cannot be read, so cannot run."""
    broken = []
    for row in user_rows:
        try:
            CronEntry.from_row(row)
        except (ValueError, TypeError, KeyError):
            broken.append(str(row.get("name")))
    return broken


def apply_shipped_defaults(entry: CronEntry) -> CronEntry:
    """Restore, on a stored override, the fields only the shipped built-in knows.

    An override records what the user changed, and it is written by forms and
    tools that have no field for either a built-in's title or its description.
    Nothing must not beat the shipped value: a built-in edited before schedules
    had names kept showing its slug ("task_context_cleanup") after the update
    that gave it one, because an empty label overrode a good one.

    A description is taken from the shipped entry outright rather than only when
    the override lacks one - it says what the schedule *is*, which retiming or
    pausing it does not change, and there is no way to edit it. So is what it runs.
    """
    shipped = BUILTIN_BY_NAME.get(entry.name)
    if shipped is None:
        return entry
    # What a built-in runs is shipped too: a form cannot change it, and a row
    # written before the built-in ran a flow must not keep pointing at the old way.
    return dataclasses.replace(
        entry,
        label=entry.label or shipped.label,
        description=shipped.description,
        agent=shipped.agent,
        task=shipped.task,
        skill=shipped.skill,
        flow=shipped.flow,
    )


def builtin_default(name: str) -> CronEntry | None:
    """The shipped form of a system built-in *name*, for seeding or restoring an override.

    Provisioned defaults are excluded on purpose: they are seeded once and then
    owned by the user's data, so there is no shipped default to restore them to.
    """
    return BUILTIN_BY_NAME.get(name)


async def provision_default_schedules(cron_store: UserCronStore) -> list[str]:
    """Seed provisioned-default schedules into the user's store, once per name, ever.

    This is what lets the news briefing be *data* rather than a code constant: on a
    fresh install each provisioned default is written into ``user_cron_entries`` as a
    plain, fully-editable user row; on every start after that the provisioning ledger
    says it is already done and nothing is re-seeded. See
    docs/design/schedule-provisioning.md.

    Rules, all idempotent and safe to run on every startup:

    * A name already in the provisioning ledger is skipped - so a provisioned
      schedule the user later deleted is never resurrected.
    * A name that already has a ``user_cron_entries`` row (an upgrader who had
      retimed or paused the old code built-in) is recorded as provisioned WITHOUT
      overwriting the row - their edits are kept.
    * Otherwise the shipped values are inserted and the name is recorded.

    Returns the names newly seeded this run (for logging/tests); an empty list means
    every provisioned default was already accounted for.
    """
    if not PROVISIONED_CRON_ENTRIES:
        return []
    already = await cron_store.provisioned_names()
    existing_rows = {row["name"] for row in await cron_store.list()}
    seeded: list[str] = []
    for entry in PROVISIONED_CRON_ENTRIES:
        if entry.name in already:
            continue
        if entry.name in existing_rows:
            # Upgrader who already edited the old code built-in: adopt their row
            # as-is, just record that provisioning has now happened for this name.
            await cron_store.mark_provisioned(entry.name)
            continue
        await cron_store.add(
            name=entry.name,
            agent=entry.agent,
            task=entry.task,
            hour=entry.hour,
            minute=entry.minute,
            weekdays=entry.weekdays,
            tz=entry.zone_name,
            enabled=entry.enabled,
            label=entry.label,
            skill=entry.skill,
            flow=entry.flow,
        )
        await cron_store.mark_provisioned(entry.name)
        seeded.append(entry.name)
    if seeded:
        logger.info("Provisioned default schedules: %s", ", ".join(seeded))
    return seeded
