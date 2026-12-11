"""
Project what the worker writes beside each run's state into the console's database.

For each store the reconciler finds deployments by listing the prefix
template, lists each deployment's prefix once, and:

- fetches run records, status snapshots and plan manifests under
  ``_tfworker/`` whose ETag changed since the last reconcile, and removes
  rows whose object is gone
- records each definition that has a state object, without reading it
- reads every ``.tflock`` object, and its holder's worker lease, so the
  lock table shows what is held now
- where the deployment shows full plans, keeps each saved plan's JSON the
  first time it is seen; a kept copy outlives the worker's and the projection

State bodies are never read. A deployment is identified by its prefix
segment, which never changes; the name its newest run record gives is kept
beside it as ``record_name``. Deployments whose prefix is gone or empty,
definitions whose state object is gone, and stores no longer configured leave
the projection.

Each store reconciles in one transaction. Each deployment and each object is
projected in a savepoint, so one that cannot be read or stored is reported
and the rest still land.
"""

import logging
import threading
import time
import zlib
from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Tuple
from urllib.parse import quote

import botocore.exceptions
from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from tfworker.backends.lock import LockInfo, WorkerLease
from tfworker.report import DefinitionStatus, PlanManifest, RunRecord
from tfworker.report.models import LOCAL_MODULE_TAG
from tfworker.report.plan_json import PLAN_JSON_DIR, PLAN_JSON_SUFFIX

from . import db, plans
from .groups import Groups
from .logs import describe, failure
from .stores import StoreConfig, list_keys, list_segments

log = logging.getLogger(__name__)

STATE_FILE = "terraform.tfstate"
LOCK_SUFFIX = ".tflock"
LEASE_SUFFIX = ".tfworker-lease."
MISSING = ("NoSuchKey", "404", "NotFound")
REPORT_DIR = "_tfworker/"
KINDS = {"runs": "run", "status": "status", "plans": "plan"}
# every table keyed by store and deployment, children before parents
PROJECTED = (
    db.Definition,
    db.Lock,
    db.RunDefinition,
    db.Run,
    db.Status,
    db.PlanResource,
    db.Plan,
    db.SeenObject,
)


@dataclass
class StoreSummary:
    store: str
    deployments: int = 0
    fetched: int = 0
    # objects read from deployments whose changes were rolled back
    discarded: int = 0
    skipped: int = 0
    removed: int = 0
    locks: int = 0
    errors: List[str] = field(default_factory=list)
    # errors of the console's database rather than the store's
    database_errors: int = 0

    def add(self, other: "StoreSummary") -> None:
        self.deployments += other.deployments
        self.fetched += other.fetched
        self.discarded += other.discarded
        self.skipped += other.skipped
        self.removed += other.removed
        self.locks += other.locks
        self.errors.extend(other.errors)
        self.database_errors += other.database_errors


@dataclass
class _Listing:
    """One deployment prefix, sorted into what the reconciler reads."""

    reports: Dict[str, Tuple[str, str]] = field(default_factory=dict)
    states: Dict[str, str] = field(default_factory=dict)
    locks: Dict[str, str] = field(default_factory=dict)
    leases: Dict[str, str] = field(default_factory=dict)
    plan_json: Dict[str, "_PlanJsonObject"] = field(default_factory=dict)


@dataclass
class _PlanJsonObject:
    definition: str
    key: str
    size: Optional[int] = None
    written: Optional[datetime] = None


def classify(prefix: str, keys: Iterable[tuple]) -> _Listing:
    """Sort (key, etag) or (key, etag, size, last modified) entries of a prefix."""
    listing = _Listing()
    base = prefix + "/"
    for key, etag, *meta in keys:
        rest = key[len(base) :]
        if rest.startswith(PLAN_JSON_DIR + "/") and rest.endswith(PLAN_JSON_SUFFIX):
            definition, _, name = rest[len(PLAN_JSON_DIR) + 1 :].rpartition("/")
            plan_id = name[: -len(PLAN_JSON_SUFFIX)]
            if definition and "/" not in definition and plan_id:
                listing.plan_json[plan_id] = _PlanJsonObject(definition, key, *meta)
            continue
        if rest.startswith(REPORT_DIR):
            kind = KINDS.get(rest[len(REPORT_DIR) :].split("/", 1)[0])
            if kind and key.endswith(".json"):
                listing.reports[key] = (kind, etag)
            continue
        parts = rest.split("/")
        if len(parts) != 2:
            continue
        definition, name = parts
        if name == STATE_FILE:
            listing.states[definition] = key
        elif name == STATE_FILE + LOCK_SUFFIX:
            listing.locks[definition] = key
        elif name.startswith(STATE_FILE + LEASE_SUFFIX):
            listing.leases[key] = etag
    return listing


class Reconciler:
    def __init__(
        self,
        stores: List[StoreConfig],
        sessions: sessionmaker,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        groups: Optional[Groups] = None,
    ):
        self.stores = {store.name: store for store in stores}
        self.groups = groups or Groups()
        self.sessions = sessions
        self.now = now
        # told of each store's summary and how many seconds it took, such as
        # by the metrics; an observer's error never reaches the reconcile
        self.observers: List[Callable[[StoreSummary, float], None]] = []
        # one reconcile or event of a store at a time in this process; across
        # replicas the store's row lock does the same
        self._turns: Dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._turns_lock = threading.Lock()
        # plan JSON objects each store may still read in its current reconcile
        self._plan_json_budget: Dict[str, int] = {}

    def reconcile_all(self) -> List[StoreSummary]:
        self._forget_unconfigured()
        summaries = []
        for name in self.stores:
            try:
                summaries.append(self.reconcile(name))
            except Exception as e:  # the next store still reconciles
                failure(
                    log,
                    f"unable to record the reconcile of store {name}",
                    e,
                    store=name,
                )
                summaries.append(
                    StoreSummary(store=name, errors=[describe(e)], database_errors=1)
                )
        return summaries

    @contextmanager
    def turn(self, name: str, wait: bool = True) -> Iterator[bool]:
        """
        Hold this process's turn at a store, saying whether it was had.

        SQLite ignores row locks, so this is what keeps the schedule and the
        event consumer of one console from writing a store at once.
        """
        with self._turns_lock:
            lock = self._turns[name]
        had = lock.acquire(blocking=wait)
        try:
            yield had
        finally:
            if had:
                lock.release()

    def reconcile(self, name: str) -> StoreSummary:
        """
        Reconcile one store in one transaction.

        The store's row is locked for the transaction, so two reconcilers of
        the same store (the schedule and the CLI, or two replicas) take turns.
        """
        with self.turn(name):
            started = time.monotonic()
            try:
                summary = self._reconcile(name)
            except Exception as e:
                self._observe(StoreSummary(store=name, errors=[describe(e)]), started)
                raise
        self._observe(summary, started)
        return summary

    def _observe(self, summary: StoreSummary, started: float) -> None:
        seconds = time.monotonic() - started
        for observer in self.observers:
            try:
                observer(summary, seconds)
            except Exception as e:
                log.warning(f"a reconcile observer failed: {e}", exc_info=True)

    def _reconcile(self, name: str) -> StoreSummary:
        store = self.stores[name]
        summary = StoreSummary(store=name)
        with self.sessions() as session:
            session.merge(self._store_row(store))
            session.commit()
            row = session.execute(
                select(db.Store)
                .where(db.Store.name == name)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalar_one()
            try:
                # events written before this are seen by this reconcile
                row.reconcile_started_at = self.now()
                self._store(session, store, summary)
                row.last_error = "; ".join(summary.errors)[:2048] or None
                row.reconciled_at = self.now()
                session.commit()
            except Exception as e:  # the next store still reconciles
                failure(log, f"unable to reconcile store {name}", e, store=name)
                session.rollback()
                error = f"{e.__class__.__name__}: {describe(e)}"
                summary.errors.append(error)
                summary.database_errors += isinstance(e, SQLAlchemyError)
                row = session.get(db.Store, name)
                row.last_error = error[:2048]
                row.reconciled_at = self.now()
                session.commit()
        return summary

    def rebuild(self) -> List[StoreSummary]:
        """Empty the projection and reconcile every store from scratch."""
        with self.sessions() as session:
            for table in reversed(db.Base.metadata.sorted_tables):
                if table.name in db.PROJECTION:
                    session.execute(delete(table))
            session.commit()
        return self.reconcile_all()

    @staticmethod
    def _store_row(store: StoreConfig) -> db.Store:
        return db.Store(
            name=store.name,
            region=store.region,
            bucket=store.bucket,
            prefix=store.prefix,
            credentials=store.credentials.kind,
        )

    def _forget_unconfigured(self) -> None:
        """Drop every row of a store that is no longer in the stores file."""
        with self.sessions() as session:
            gone = session.scalars(
                select(db.Store.name).where(db.Store.name.not_in(list(self.stores)))
            ).all()
            for name in gone:
                log.info(f"store {name} is no longer configured, forgetting it")
                for model in PROJECTED + (db.Deployment,):
                    session.execute(delete(model).where(model.store == name))
                session.execute(delete(db.Store).where(db.Store.name == name))
            session.commit()

    def _store(self, session: Session, store: StoreConfig, summary) -> None:
        client = store.session().client("s3")
        segments = sorted(
            set(list_segments(client, store.bucket, store.listing_prefix))
        )
        kept = set()
        self._plan_json_budget[store.name] = store.plan_json.fetch_limit
        for segment in segments:
            counts = StoreSummary(store=store.name)
            try:
                with session.begin_nested():
                    if self._deployment(session, client, store, segment, counts):
                        kept.add(segment)
                summary.add(counts)
            except Exception as e:  # keep what the last reconcile projected
                summary.errors.extend(counts.errors)
                summary.discarded += counts.fetched
                summary.skipped += counts.skipped
                summary.database_errors += isinstance(e, SQLAlchemyError)
                kept.add(segment)
                summary.errors.append(
                    f"{store.render(segment)}: {e.__class__.__name__}"
                )
                log.warning(
                    f"unable to reconcile {store.render(segment)}: {describe(e)}"
                )
        for name in session.scalars(
            select(db.Deployment.name).where(
                db.Deployment.store == store.name, db.Deployment.name.not_in(kept)
            )
        ).all():
            log.info(f"deployment {name} in store {store.name} is gone")
            self._forget_deployment(session, store.name, name)
        cutoff = self._plan_json_cutoff(store)
        if cutoff:
            session.execute(
                delete(db.PlanJson).where(
                    db.PlanJson.store == store.name, db.PlanJson.written_at < cutoff
                )
            )

    def _plan_json_cutoff(self, store: StoreConfig) -> Optional[datetime]:
        if not store.plan_json.keep:
            return None
        return self.now() - timedelta(seconds=store.plan_json.keep)

    @staticmethod
    def _forget_deployment(session: Session, store: str, name: str) -> None:
        for model in PROJECTED:
            session.execute(
                delete(model).where(model.store == store, model.deployment == name)
            )
        session.execute(
            delete(db.Deployment).where(
                db.Deployment.store == store, db.Deployment.name == name
            )
        )

    def _deployment(
        self,
        session: Session,
        client,
        store: StoreConfig,
        segment: str,
        summary: StoreSummary,
    ) -> bool:
        """Project one deployment, and say whether it still has anything in it."""
        prefix = store.render(segment)
        listing = classify(prefix, list_keys(client, store.bucket, prefix + "/"))
        if not (listing.reports or listing.states or listing.locks):
            return False
        now = self.now()
        row = session.get(db.Deployment, (store.name, segment))
        if row is None:
            row = db.Deployment(
                store=store.name,
                name=segment,
                prefix=prefix,
                discovered_from="template",
                first_seen=now,
                last_seen=now,
            )
            session.add(row)
            session.flush()
        row.prefix = prefix
        row.last_seen = now
        row.group_name = self.groups.of(store.name, segment)
        summary.deployments += 1

        self._reports(session, client, store, segment, listing, summary)
        self._states(session, store.name, segment, listing, now)
        self._locks(session, client, store, segment, listing, summary)
        if listing.plan_json and self.groups.full_plans(store, segment):
            self._plan_json(session, client, store, segment, listing, summary)
        row.record_name = self._record_name(session, store.name, segment)
        row.discovered_from = "record" if row.record_name else "template"
        return True

    @staticmethod
    def _record_name(session: Session, store: str, segment: str) -> Optional[str]:
        """The name the newest run record gives, when it is not the segment."""
        record_id = session.scalar(
            select(db.Run.record_id)
            .where(db.Run.store == store, db.Run.deployment == segment)
            .order_by(db.Run.started_at.desc(), db.Run.record_id.desc())
            .limit(1)
        )
        run = session.get(db.Run, (store, record_id)) if record_id is not None else None
        name = run.body.get("deployment") if run else None
        return name if name and name != segment else None

    def _reports(self, session, client, store, deployment, listing, summary):
        seen = {
            row.key: row
            for row in session.scalars(
                select(db.SeenObject).where(
                    db.SeenObject.store == store.name,
                    db.SeenObject.deployment == deployment,
                )
            )
        }
        for key, (kind, etag) in sorted(listing.reports.items()):
            previous = seen.get(key)
            if previous is not None and previous.etag == etag:
                summary.skipped += 1
                continue
            try:
                text = _get(client, store.bucket, key)
                with session.begin_nested():
                    ref = self._project(session, store.name, deployment, kind, text)
                    session.merge(
                        db.SeenObject(
                            store=store.name,
                            key=key,
                            etag=etag,
                            kind=kind,
                            deployment=deployment,
                            ref=ref,
                        )
                    )
            except Exception as e:  # one bad object never stops the rest
                if _gone(e):
                    continue
                summary.errors.append(f"{key}: {e.__class__.__name__}")
                log.warning(f"unable to project {key}: {describe(e)}")
                continue
            summary.fetched += 1
        for key, row in seen.items():
            if key not in listing.reports:
                self._remove(session, row)
                summary.removed += 1

    def _plan_json(self, session, client, store, deployment, listing, summary):
        limits = store.plan_json
        done, retry = set(), set()
        for plan_id, size, unpacked, missing in session.execute(
            select(
                db.PlanJson.plan_id,
                db.PlanJson.size,
                db.PlanJson.unpacked,
                db.PlanJson.body.is_(None),
            ).where(
                db.PlanJson.store == store.name, db.PlanJson.deployment == deployment
            )
        ):
            if (
                missing
                and size <= limits.max_size
                and (unpacked or 0) <= limits.max_json_size
            ):
                retry.add(plan_id)
            else:
                done.add(plan_id)
        cutoff = self._plan_json_cutoff(store)
        wanted = [
            (plan_id, found)
            for plan_id, found in listing.plan_json.items()
            if plan_id not in done
            and not (cutoff and found.written and found.written < cutoff)
        ]
        wanted.sort(key=lambda item: (item[1].written is not None, item[1].written))
        for plan_id, found in reversed(wanted):
            if self._plan_json_budget.get(store.name, 0) <= 0:
                return
            self._plan_json_budget[store.name] -= 1
            try:
                size, written, unpacked, body = self._read_plan_json(
                    client, store, found
                )
            except Exception as e:
                if _gone(e):
                    continue
                summary.errors.append(f"{found.key}: {e.__class__.__name__}")
                log.warning(f"unable to read plan JSON {found.key}: {describe(e)}")
                continue
            try:
                with session.begin_nested():
                    row = session.get(db.PlanJson, (store.name, plan_id))
                    if row is None:
                        row = db.PlanJson(store=store.name, plan_id=plan_id)
                        session.add(row)
                    row.deployment = deployment
                    row.definition = found.definition
                    row.written_at = written
                    row.size = size
                    row.unpacked = unpacked
                    row.body = body
                    session.flush()
            except SQLAlchemyError as e:
                summary.errors.append(f"{found.key}: {e.__class__.__name__}")
                summary.database_errors += 1
                log.warning(f"unable to keep plan JSON {found.key}: {describe(e)}")
                continue
            summary.fetched += 1

    @staticmethod
    def _read_plan_json(client, store: StoreConfig, found: "_PlanJsonObject"):
        """
        Size, time written, unpacked size and body of a plan JSON object. A
        body over a limit is left out, and its unpacked size is only known to
        be over `max_json_size`.
        """
        limits = store.plan_json
        if found.size is not None and found.size > limits.max_size:
            return found.size, found.written, None, None
        response = client.get_object(Bucket=store.bucket, Key=found.key)
        with closing(response["Body"]) as stream:
            size = response["ContentLength"]
            if size > limits.max_size:
                return size, response["LastModified"], None, None
            body = stream.read()
        unpacked = _unpacked_size(body, limits.max_json_size)
        if unpacked > limits.max_json_size:
            body = None
        return size, response["LastModified"], unpacked, body

    def _states(self, session, store, deployment, listing, now) -> None:
        for definition, key in listing.states.items():
            self._definition(session, store, deployment, definition, key, now)
        for row in session.scalars(
            select(db.Definition).where(
                db.Definition.store == store,
                db.Definition.deployment == deployment,
                db.Definition.state_key.is_not(None),
            )
        ):
            if row.name not in listing.states:
                row.state_key = None

    def _project(
        self, session, store: str, deployment: str, kind: str, text: str
    ) -> str:
        now = self.now()
        if kind == "run":
            record = RunRecord.model_validate_json(text)
            session.merge(
                db.Run(
                    store=store,
                    record_id=record.record_id,
                    run_id=record.run_id,
                    deployment=deployment,
                    status=record.status,
                    started_at=record.started_at,
                    finished_at=record.finished_at,
                    body=record.model_dump(mode="json", by_alias=True),
                )
            )
            session.execute(
                delete(db.RunDefinition).where(
                    db.RunDefinition.store == store,
                    db.RunDefinition.record_id == record.record_id,
                )
            )
            for result in record.definitions:
                self._definition(
                    session, store, deployment, result.definition, None, now
                )
                session.merge(
                    db.RunDefinition(
                        store=store,
                        record_id=record.record_id,
                        definition=result.definition,
                        deployment=deployment,
                        started_at=record.started_at,
                        phases={
                            action: phase.model_dump(mode="json")
                            for action, phase in result.phases.items()
                        },
                        module_sources=[
                            source.model_dump(mode="json")
                            for source in result.module_sources
                        ],
                        tags=list(result.tags),
                        local_modules=LOCAL_MODULE_TAG in result.tags,
                    )
                )
            return record.record_id
        if kind == "status":
            status = DefinitionStatus.model_validate_json(text)
            session.merge(
                db.Status(
                    store=store,
                    deployment=deployment,
                    definition=status.definition,
                    updated_at=status.updated_at,
                    body=status.model_dump(mode="json", by_alias=True),
                )
            )
            self._definition(session, store, deployment, status.definition, None, now)
            return status.definition
        manifest = PlanManifest.model_validate_json(text)
        plans.project(session, store, deployment, manifest)
        return manifest.plan_id

    def _remove(self, session: Session, seen: db.SeenObject) -> None:
        model, key = {
            "run": (db.Run, (seen.store, seen.ref)),
            "status": (db.Status, (seen.store, seen.deployment, seen.ref)),
            "plan": (db.Plan, (seen.store, seen.ref)),
        }[seen.kind]
        if seen.kind == "plan":
            session.execute(
                delete(db.PlanResource).where(
                    db.PlanResource.store == seen.store,
                    db.PlanResource.plan_id == seen.ref,
                )
            )
        if seen.kind == "run":
            session.execute(
                delete(db.RunDefinition).where(
                    db.RunDefinition.store == seen.store,
                    db.RunDefinition.record_id == seen.ref,
                )
            )
        row = session.get(model, key)
        if row is not None:
            session.delete(row)
        session.delete(seen)

    def _definition(self, session, store, deployment, name, state_key, now) -> None:
        existing = session.get(db.Definition, (store, deployment, name))
        if existing is not None:
            existing.last_seen = now
            if state_key:
                existing.state_key = state_key
            return
        session.add(
            db.Definition(
                store=store,
                deployment=deployment,
                name=name,
                state_key=state_key,
                last_seen=now,
            )
        )
        session.flush()

    def _locks(self, session, client, store, deployment, listing, summary) -> None:
        held = set()
        for definition, key in sorted(listing.locks.items()):
            try:
                lock = LockInfo.model_validate_json(_get(client, store.bucket, key))
            except Exception as e:
                if _gone(e):
                    continue
                summary.errors.append(f"{key}: {e.__class__.__name__}")
                log.warning(f"unable to read lock {key}: {describe(e)}")
                continue
            held.add(definition)
            session.merge(
                db.Lock(
                    store=store.name,
                    deployment=deployment,
                    definition=definition,
                    lock_id=lock.id,
                    who=lock.who,
                    operation=lock.operation,
                    created=lock.created,
                    lease=self._lease(client, store, key, lock, listing),
                    observed_at=self.now(),
                )
            )
            summary.locks += 1
        session.execute(
            delete(db.Lock).where(
                db.Lock.store == store.name,
                db.Lock.deployment == deployment,
                db.Lock.definition.not_in(held),
            )
        )

    @staticmethod
    def _lease(client, store, lock_key, lock: LockInfo, listing) -> Optional[dict]:
        if not lock.host:
            return None
        state_key = lock_key[: -len(LOCK_SUFFIX)]
        key = f"{state_key}{LEASE_SUFFIX}{quote(lock.host, safe='')}"
        if key not in listing.leases:
            return None
        try:
            lease = WorkerLease.model_validate_json(_get(client, store.bucket, key))
        except Exception as e:
            log.warning(f"unable to read lease {key}: {e}")
            return None
        return lease.model_dump(mode="json")


def _unpacked_size(body: bytes, limit: int) -> int:
    """
    The unpacked size of a whole gzip, without keeping it; past `limit` it
    stops, and the size returned is only known to be over it.
    """
    inflater = zlib.decompressobj(wbits=31)
    total, data = 0, body
    while data:
        total += len(inflater.decompress(data, 1024**2))
        if total > limit:
            return total
        data = inflater.unconsumed_tail
    if not inflater.eof:
        raise ValueError("the gzip stream is truncated")
    return total


def _gone(error: Exception) -> bool:
    """Whether a read failed because the object was deleted after listing."""
    return (
        isinstance(error, botocore.exceptions.ClientError)
        and client_error_code(error) in MISSING
    )


def client_error_code(error: botocore.exceptions.ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code", ""))


def _get(client, bucket: str, key: str) -> str:
    return client.get_object(Bucket=bucket, Key=key)["Body"].read().decode()
