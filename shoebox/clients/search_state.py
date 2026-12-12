"""Local state for the saved-search watcher, plus the durable BigQuery log.

Modelled on ``clients/image_log.py`` (local cache for dedup + append log that
flushes GCS → BigQuery → clear), with two deliberate differences:

1. ``ImageLogClient`` rewrites its entire cache file on every single upsert.
   That is O(n) per item and O(n²) per run, which is fine for a few hundred
   image uploads and not fine here. This appends one line per item and compacts
   once, at the end of a run.
2. ``ImageLogClient`` builds ``storage.Client``/``bigquery.Client`` eagerly in
   ``__init__``, which is why it has no test coverage. Here the cloud clients
   are built lazily inside ``flush_append_log`` so everything else is testable
   with nothing but a ``tmp_path``.

Layout under ``<exports_dir>/jsonl/searches/``::

    search_state.json          per-search last_run_at / seeded_at / status
    <scope>_seen.jsonl         append-only SeenEntry log, last line wins
    search_hits_append.jsonl   shared buffer -> one GCS object + one BQ load
    quota_state.json           Browse quota pause + last getRateLimits reading
    .lock                      advisory guard against overlapping scheduled runs

**Scope vs search name.** Run state is per *search* — intervals and seeding are
a property of one search. The seen-cache is keyed by an opaque *scope* string
the caller chooses; ``watch_searches`` passes the Slack channel, so several
searches posting to one channel share a cache and a listing matching more than
one of them alerts once. Nothing here interprets the scope beyond using it as a
filename, and each ``SeenEntry`` still records the ``search_name`` that saw it,
which is what makes a per-search reseed possible inside a shared file.
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO

from pydantic_core import to_jsonable_python

from ..models.saved_search import ResolvedSearch
from ..models.search_hit import SearchHit, SeenEntry
from ..settings import Settings, get_settings

logger = logging.getLogger(__name__)

STATE_FILENAME = "search_state.json"
HITS_APPEND_FILENAME = "search_hits_append.jsonl"
QUOTA_FILENAME = "quota_state.json"
LOCK_FILENAME = ".lock"

BQ_TABLE = "search_hits"
GCS_PREFIX = "logs/search_hits"

# Compact a seen file once it holds this many times more lines than unique items.
_COMPACT_RATIO = 2

# Sentinel for mark(): "keep the stored value" — distinct from an explicit None,
# which clears it. (`seeded_at=None` must be expressible, so None can't be the
# default.)
UNCHANGED = object()

# A search whose last_run_at is this many intervals stale (asleep machine,
# long-disabled search) re-seeds silently instead of alerting: those listings
# are hours or days old and no longer actionable.
STALE_INTERVAL_MULTIPLIER = 6


# ----------------------------------------------------------------------
# Cross-platform file locking
# ----------------------------------------------------------------------
# ``fcntl`` is Unix-only and does not exist on Windows, so importing it at
# module scope would break every search command on a Windows host -- including
# --list and preview-search, which never take the lock at all.
#
# Both backends give the same guarantee the watcher needs: a non-blocking,
# handle-owned exclusive lock, released when the handle closes (so a killed run
# cannot wedge the scheduler). Locks are advisory on both, which is fine -- the
# only writers are watch-searches runs, and they all go through here.
# The inactive branch is still exercised on the other platform: TestWindowsLockBackend
# re-imports this module with sys.platform patched and fcntl made unimportable.
if sys.platform == "win32":
    import msvcrt

    # msvcrt locks a byte range from the *current* file position, so both calls
    # seek to 0 and lock the same single byte. The file's contents are
    # irrelevant; only the lock on byte 0 matters.
    def _acquire(handle: IO[str]) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

    def _release(handle: IO[str]) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _acquire(handle: IO[str]) -> None:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _release(handle: IO[str]) -> None:
        fcntl.flock(handle, fcntl.LOCK_UN)


def _schema_path() -> Path:
    """Resolve the BQ schema relative to the repo, not the CWD.

    Every other pipeline hardcodes ``Path("configs/bigquery/schemas/...")``,
    which only works when invoked from the repo root. This one runs from cron,
    where that is not a safe assumption.
    """
    return (
        Path(__file__).resolve().parents[2]
        / "configs"
        / "bigquery"
        / "schemas"
        / (f"{BQ_TABLE}.json")
    )


@dataclass(frozen=True)
class SearchRunState:
    """Bookkeeping for one search between runs."""

    last_run_at: datetime | None = None
    seeded_at: datetime | None = None
    last_status: str = "unknown"
    last_error: str | None = None
    last_new_count: int = 0
    # How many items the seed recorded. Compared against the live cache size to
    # detect a lost seen-file -- see SearchStateStore.cache_was_lost.
    seed_count: int = 0
    # Last deep price-drop sweep (price_drop_sweep_every).
    last_sweep_at: datetime | None = None

    def to_json(self) -> dict:
        return {
            "last_run_at": _iso(self.last_run_at),
            "seeded_at": _iso(self.seeded_at),
            "last_status": self.last_status,
            "last_error": self.last_error,
            "last_new_count": self.last_new_count,
            "seed_count": self.seed_count,
            "last_sweep_at": _iso(self.last_sweep_at),
        }

    @classmethod
    def from_json(cls, raw: dict) -> SearchRunState:
        return cls(
            last_run_at=_parse_dt(raw.get("last_run_at")),
            seeded_at=_parse_dt(raw.get("seeded_at")),
            last_status=raw.get("last_status") or "unknown",
            last_error=raw.get("last_error"),
            last_new_count=int(raw.get("last_new_count") or 0),
            seed_count=int(raw.get("seed_count") or 0),
            last_sweep_at=_parse_dt(raw.get("last_sweep_at")),
        )


@dataclass(frozen=True)
class QuotaState:
    """Run-wide Browse quota bookkeeping, shared by every search.

    ``paused_until`` is set when eBay's daily Browse allowance runs out (or
    nearly does): runs before it skip without calling eBay, and the first run
    after it posts a one-line "resumed" note. The reading fields hold the last
    ``getRateLimits`` answer, kept so a 429 can be paused until eBay's own
    reset time rather than a guess.
    """

    paused_until: datetime | None = None
    paused_at: datetime | None = None
    pause_reason: str | None = None
    checked_at: datetime | None = None
    limit: int | None = None
    remaining: int | None = None
    reset: datetime | None = None

    def to_json(self) -> dict:
        return {
            "paused_until": _iso(self.paused_until),
            "paused_at": _iso(self.paused_at),
            "pause_reason": self.pause_reason,
            "checked_at": _iso(self.checked_at),
            "limit": self.limit,
            "remaining": self.remaining,
            "reset": _iso(self.reset),
        }

    @classmethod
    def from_json(cls, raw: dict) -> QuotaState:
        def _opt_int(value: object) -> int | None:
            try:
                return int(value)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return None

        return cls(
            paused_until=_parse_dt(raw.get("paused_until")),
            paused_at=_parse_dt(raw.get("paused_at")),
            pause_reason=raw.get("pause_reason"),
            checked_at=_parse_dt(raw.get("checked_at")),
            limit=_opt_int(raw.get("limit")),
            remaining=_opt_int(raw.get("remaining")),
            reset=_parse_dt(raw.get("reset")),
        )


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _parse_dt(value: object) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    # Everything is stored UTC-aware; tolerate a naive value from a hand edit.
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def open_search_state_store(settings: Settings | None = None) -> SearchStateStore:
    """The store ``paths.searches_state_uri`` asks for: GCS when it is set,
    ``<exports_dir>/jsonl/searches/`` on local disk otherwise."""
    settings = settings or get_settings()
    uri = settings.paths.searches_state_uri
    if uri:
        from .search_state_gcs import GCSSearchStateStore

        return GCSSearchStateStore(uri, settings=settings)
    return SearchStateStore(settings=settings)


class SearchStateStore:
    """Seen-cache, run state, and the hits append log."""

    def __init__(
        self,
        *,
        base_dir: Path | None = None,
        settings: Settings | None = None,
    ) -> None:
        if base_dir is None:
            settings = settings or get_settings()
            base_dir = Path(settings.paths.exports_dir) / "jsonl" / "searches"
        self.base_dir = Path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._settings = settings

        self.state_path = self.base_dir / STATE_FILENAME
        self.hits_path = self.base_dir / HITS_APPEND_FILENAME
        self.quota_path = self.base_dir / QUOTA_FILENAME
        self.lock_path = self.base_dir / LOCK_FILENAME

    # ------------------------------------------------------------------
    # Locking
    # ------------------------------------------------------------------
    @contextmanager
    def lock(self) -> Iterator[bool]:
        """Non-blocking exclusive lock. Yields False if another run holds it.

        A run posting to Slack at ~1 message/sec can outlast the scheduler's
        period. Without this, two processes would both see a search as due, both
        alert, and their state writes would clobber each other.
        """
        # "a" rather than "w": on Windows the truncation "w" performs is a write
        # to a byte range a running holder has locked, which fails outright --
        # the second run would raise instead of yielding False.
        handle = self.lock_path.open("a")
        try:
            try:
                _acquire(handle)
            except OSError:
                yield False
                return
            try:
                yield True
            finally:
                _release(handle)
        finally:
            handle.close()

    def limit_to_scopes(self, scopes: set[str]) -> None:
        """Hint which seen-cache scopes this run can touch. A no-op here; the
        GCS-backed store uses it to skip downloading caches nothing reads."""

    def checkpoint(self) -> None:
        """Make everything written so far durable.

        A no-op here: every write already lands on local disk. The GCS-backed
        store (``search_state_gcs``) works on a scratch copy and overrides this
        to upload it, and the watcher calls it after each search so a killed
        run loses at most the search it was in the middle of.
        """

    # ------------------------------------------------------------------
    # Run state
    # ------------------------------------------------------------------
    def load_state(self) -> dict[str, SearchRunState]:
        if not self.state_path.exists():
            return {}
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            # A corrupt state file must not be fatal: treat it as "no state",
            # which re-seeds silently rather than alerting on everything.
            logger.warning("Unreadable %s; treating every search as unseeded", self.state_path)
            return {}
        return {name: SearchRunState.from_json(v) for name, v in raw.items()}

    def save_state(self, state: dict[str, SearchRunState]) -> None:
        payload = {name: s.to_json() for name, s in state.items()}
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self.state_path)

    def mark(
        self,
        name: str,
        *,
        last_run_at: datetime,
        status: str,
        error: str | None = None,
        new_count: int = 0,
        seeded_at: datetime | None | object = UNCHANGED,
        seed_count: int | None | object = UNCHANGED,
        swept_at: datetime | None | object = UNCHANGED,
    ) -> None:
        """Record a run. ``seeded_at``/``seed_count`` keep their previous value
        unless passed; passing ``None`` explicitly *clears* them (a reseed must
        be able to forget the old seed, or a crash between clearing the cache
        and re-seeding leaves the state claiming "seeded")."""
        state = self.load_state()
        previous = state.get(name, SearchRunState())
        state[name] = SearchRunState(
            last_run_at=last_run_at,
            seeded_at=previous.seeded_at if seeded_at is UNCHANGED else seeded_at,
            last_status=status,
            last_error=(error[:500] if error else None),
            last_new_count=new_count,
            seed_count=previous.seed_count if seed_count is UNCHANGED else seed_count,
            last_sweep_at=previous.last_sweep_at if swept_at is UNCHANGED else swept_at,
        )
        self.save_state(state)

    def load_quota(self) -> QuotaState:
        """The Browse quota state; an empty one if missing or unreadable.

        Unreadable is not fatal for the same reason as ``load_state``: the
        worst case is one run that calls eBay and finds out the hard way.
        """
        if not self.quota_path.exists():
            return QuotaState()
        try:
            raw = json.loads(self.quota_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            logger.warning("Unreadable %s; treating the Browse quota as unknown", self.quota_path)
            return QuotaState()
        return QuotaState.from_json(raw) if isinstance(raw, dict) else QuotaState()

    def save_quota(self, quota: QuotaState) -> None:
        tmp = self.quota_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(quota.to_json(), indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self.quota_path)

    def cache_was_lost(self, name: str, scope: str) -> bool:
        """True when a search believes it is seeded but its cache is gone.

        ``search_state.json`` and the ``*_seen.jsonl`` caches are separate files,
        so a stray ``rm exports/jsonl/*.jsonl`` wipes the caches while leaving
        the state behind — and every listing would then look brand new. The
        seed count distinguishes that from a search that legitimately seeded
        zero matches and is now seeing its first genuine hit.

        Deliberately a question about the *file*, not about this search's own
        entries. Scopes are shared and the last writer to touch an item owns it,
        so a search whose entries were all re-owned by a sibling still dedups
        perfectly well against them — treating that as a loss would make it
        reseed silently and swallow the alert it should have posted.
        """
        state = self.load_state().get(name)
        if state is None or state.seeded_at is None or state.seed_count == 0:
            return False
        return not self.seen_path(scope).exists() or not self.load_seen(scope)

    # ------------------------------------------------------------------
    # Due check
    # ------------------------------------------------------------------
    def is_due(
        self,
        search: ResolvedSearch,
        now: datetime,
        *,
        state: dict[str, SearchRunState] | None = None,
        force: bool = False,
    ) -> bool:
        if force:
            return True

        run_state = (state if state is not None else self.load_state()).get(search.name)
        if run_state is None or run_state.last_run_at is None:
            return True

        elapsed = now - run_state.last_run_at
        if elapsed < timedelta(0):
            # Clock moved backwards (NTP correction, restored VM). Without this
            # the search would never run again.
            logger.warning(
                "%s: last_run_at is in the future (%s > %s); running now",
                search.name,
                run_state.last_run_at,
                now,
            )
            return True

        # Cron fires on a fixed tick, so requiring the full interval to elapse
        # rounds every search up to the next tick and the drift compounds.
        # Allow a half-tick of slack.
        return elapsed >= search.interval * 0.9

    def is_stale(self, search: ResolvedSearch, now: datetime) -> bool:
        """True when last_run_at is so old that alerting would be noise."""
        run_state = self.load_state().get(search.name)
        if run_state is None or run_state.last_run_at is None:
            return False
        return (now - run_state.last_run_at) > search.interval * STALE_INTERVAL_MULTIPLIER

    # ------------------------------------------------------------------
    # Seen cache
    # ------------------------------------------------------------------
    def seen_path(self, scope: str) -> Path:
        return self.base_dir / f"{scope}_seen.jsonl"

    def load_seen(self, scope: str) -> dict[str, SeenEntry]:
        """Item id -> entry. Later lines win, so appends act as updates."""
        path = self.seen_path(scope)
        if not path.exists():
            return {}

        entries: dict[str, SeenEntry] = {}
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = SeenEntry(**json.loads(line))
                except Exception:
                    # One malformed line shouldn't cost the whole cache -- that
                    # would re-alert everything this search has ever matched.
                    continue
                entries[entry.item_id] = entry
        return entries

    def append_seen(self, scope: str, entries: Iterable[SeenEntry]) -> None:
        entries = list(entries)
        if not entries:
            return
        with self.seen_path(scope).open("a", encoding="utf-8") as handle:
            for entry in entries:
                handle.write(json.dumps(to_jsonable_python(entry)) + "\n")

    def _rewrite_seen(self, scope: str, entries: dict[str, SeenEntry]) -> int:
        """Atomically replace a seen file with exactly ``entries``."""
        path = self.seen_path(scope)
        tmp = path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as handle:
            for entry in entries.values():
                handle.write(json.dumps(to_jsonable_python(entry)) + "\n")
        tmp.replace(path)
        return len(entries)

    def compact_seen(self, scope: str, *, prune_before: datetime | None = None) -> int:
        """Rewrite the seen file to one line per item. Returns lines written.

        Called once at the end of a run rather than per item.
        """
        path = self.seen_path(scope)
        if not path.exists():
            return 0

        line_count = sum(
            1 for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
        )
        entries = self.load_seen(scope)

        if prune_before is not None:
            kept = {
                item_id: entry
                for item_id, entry in entries.items()
                if entry.last_seen_at >= prune_before
            }
            pruned = len(entries) - len(kept)
            entries = kept
            if pruned:
                logger.info("%s: pruned %d seen entries older than %s", scope, pruned, prune_before)
        elif line_count <= len(entries) * _COMPACT_RATIO:
            return line_count

        return self._rewrite_seen(scope, entries)

    def clear_seen(self, scope: str) -> None:
        self.seen_path(scope).unlink(missing_ok=True)

    def clear_seen_for(self, scope: str, name: str) -> int:
        """Drop one search's entries from a shared scope. Returns lines kept.

        A reseed must not blank the whole file: siblings sharing the channel
        would then re-alert everything they already reported. Entries carry the
        search that recorded them, so only that search's are removed.
        """
        path = self.seen_path(scope)
        if not path.exists():
            return 0
        entries = self.load_seen(scope)
        kept = {i: e for i, e in entries.items() if e.search_name != name}
        dropped = len(entries) - len(kept)
        if dropped:
            logger.info("%s: cleared %d seen entries owned by %s", scope, dropped, name)
        return self._rewrite_seen(scope, kept)

    # ------------------------------------------------------------------
    # Hits append log -> GCS -> BigQuery
    # ------------------------------------------------------------------
    def append_hits(self, hits: Iterable[SearchHit]) -> None:
        hits = list(hits)
        if not hits:
            return
        with self.hits_path.open("a", encoding="utf-8") as handle:
            for hit in hits:
                handle.write(json.dumps(hit.to_bq_json()) + "\n")

    def clear_hits(self) -> None:
        self.hits_path.unlink(missing_ok=True)

    def flush_append_log(
        self, *, gcs=None, bq=None, clear_after_success: bool = True
    ) -> str | None:
        """Ship buffered hits to GCS then BigQuery. Returns the object name.

        Returns None when there is nothing buffered. The buffer survives a
        failure on purpose: it retries on the next run, and because dedup runs
        off the local seen cache, a BigQuery outage can never cause a duplicate
        or a missed Slack alert.
        """
        if not self.hits_path.exists() or self.hits_path.stat().st_size == 0:
            return None

        # Imported and constructed lazily so the rest of this class needs no
        # GCP credentials -- that is what makes it testable.
        from .bigquery import BigQueryClient
        from .gcs import GCSClient

        settings = self._settings or get_settings()
        gcs = gcs or GCSClient(settings)
        bq = bq or BigQueryClient(settings)

        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H-%M-%SZ")
        object_name = f"{GCS_PREFIX}/{BQ_TABLE}_{stamp}.jsonl"

        gcs.upload_text(
            bucket=settings.gcs.ebay_bucket,
            object_name=object_name,
            text=self.hits_path.read_text(encoding="utf-8"),
            content_type="application/json",
        )
        bq.load_jsonl_from_gcs(
            bucket=settings.gcs.ebay_bucket,
            object_name=object_name,
            dataset=settings.bigquery.ebay_dataset,
            table=BQ_TABLE,
            schema_path=_schema_path(),
            write_disposition="WRITE_APPEND",
        )

        if clear_after_success:
            self.clear_hits()
        return object_name
