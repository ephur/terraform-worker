import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Dict, List, Optional, Tuple, Union
from uuid import uuid4
from zipfile import ZipFile

import boto3
import botocore
import click
from pydantic import Field

import tfworker.util.log as log
from tfworker.backends import Backends
from tfworker.custom_types.terraform import TerraformAction, TerraformStage
from tfworker.exceptions import BackendError, HandlerError, PlanRefusedError
from tfworker.report import BackendLocation, new_ulid
from tfworker.report.plan_json import encode, redact
from tfworker.report.plans import PlanManifest
from tfworker.util.duration import parse_duration
from tfworker.util.plan_manifest import (
    S3ManifestStore,
    mark_pending_stale,
    move,
    new_manifest,
    refusal,
)
from tfworker.util.provenance import current_run_id, plan_module_sources, run_provenance

from .base import BaseConfig, BaseHandler
from .registry import HandlerRegistry

if TYPE_CHECKING:
    from tfworker.commands.terraform import TerraformResult
    from tfworker.definitions.model import Definition

FINISH_ATTEMPTS = 3


class _Slot:
    """What a plan slot holds: a pointer to a manifest, or nothing."""

    def __init__(
        self, pointer: str, key: Optional[str], manifest: Optional[PlanManifest]
    ):
        self.pointer = pointer
        self.key = key
        self.manifest = manifest

    @property
    def empty(self) -> bool:
        return self.key is None

    @property
    def unreadable(self) -> bool:
        return self.key is not None and self.manifest is None


class S3Config(BaseConfig):
    plan_json: bool = Field(
        False,
        description="Also upload the resource and output changes of each plan saved "
        "in the backend as JSON, with the values terraform marks sensitive removed, "
        "for the console's full plan view.",
    )


@HandlerRegistry.register("s3", always=True)
class S3Handler(BaseHandler):
    """
    Save plans in the state bucket so a later run can apply them.

    Each saved plan has a `tfworker.plan/v1` manifest. A plan is applied only
    while its manifest is pending and unexpired, its file matches the
    manifest's sha256, it is the kind of plan (apply or destroy) the run is
    for, and it was made against the current state; the run that applies it
    first takes it with a conditional write.
    """

    actions = [TerraformAction.PLAN, TerraformAction.APPLY, TerraformAction.DESTROY]
    config_model = S3Config
    _ready = False
    default_priority = {
        TerraformAction.PLAN: 10,
        TerraformAction.APPLY: 10,
        TerraformAction.DESTROY: 10,
    }

    def __init__(self, config: Optional[S3Config] = None):
        self.config = config if isinstance(config, S3Config) else S3Config()
        # defer properties until they are loaded

        self._bucket = None
        self._prefix = None
        self._s3_client = None
        self._app_state = None
        self._store = None
        self._provenance = None
        # the slot of the plan each definition will apply
        self._plans: Dict[str, _Slot] = {}
        # plans this run has taken and not yet finished applying: slot,
        # manifest key and manifest
        self._taken: Dict[str, Tuple[str, str, PlanManifest]] = {}
        # S3 version of each definition's state when its plan started
        self._base_versions: Dict[str, Optional[str]] = {}
        self._lock = threading.Lock()

        self.execution_functions = {
            TerraformAction.PLAN: {
                TerraformStage.PRE: self._check_plan,
                TerraformStage.POST: self._post_plan,
            },
            TerraformAction.APPLY: {
                TerraformStage.PRE: self._pre_apply,
                TerraformStage.POST: self._post_apply,
                TerraformStage.ERROR: self._apply_failed,
            },
            TerraformAction.DESTROY: {
                TerraformStage.PRE: self._pre_destroy,
                TerraformStage.POST: self._post_apply,
                TerraformStage.ERROR: self._apply_failed,
            },
        }

    @property
    def bucket(self):
        if self._bucket is None:
            self._bucket = self.app_state.root_options.backend_bucket
        return self._bucket

    @property
    def prefix(self):
        if self._prefix is None:
            self._prefix = self.app_state.root_options.backend_prefix
        return self._prefix

    @property
    def s3_client(self):
        if self._s3_client is None:
            self._s3_client = self.app_state.authenticators[
                "aws"
            ].backend_session.client("s3")
        return self._s3_client

    @property
    def app_state(self):
        if self._app_state is None:
            self._app_state = click.get_current_context().obj
        return self._app_state

    @property
    def store(self) -> S3ManifestStore:
        if self._store is None:
            self._store = S3ManifestStore(self.s3_client, self.bucket, self.prefix)
        return self._store

    @property
    def run_id(self) -> str:
        return current_run_id(self.app_state)[0]

    @staticmethod
    def _now() -> datetime:
        return datetime.now(timezone.utc)

    def slot_key(self, name: str) -> str:
        """The slot naming the plan a run with this run id applies."""
        return self.store.slot_key(name, self.app_state.root_options.run_id)

    def _slot(self, pointer: str) -> _Slot:
        """Read the manifest the slot at `pointer` points to."""
        try:
            key = self.store.current(pointer)
            if key is None:
                return _Slot(pointer, None, None)
            found = self.store.read(key)
        except BackendError as e:
            raise HandlerError(f"Error reading plan manifest: {e}")
        return _Slot(pointer, key, found[0] if found else None)

    def _slots(self, name: str) -> List[_Slot]:
        """
        The slots that can hold this run's plan for `name`: the live/history
        layout's, then the one workers before it wrote. An old slot that
        can't be read counts as empty, and one naming a missing or finished
        record is removed, so it is read once.
        """
        live = self._slot(self.slot_key(name))
        run_id = self.app_state.root_options.run_id
        pointer = self.store.old_slot_key(name, run_id)
        try:
            old = self._slot(pointer)
        except HandlerError as e:
            log.warn(f"unable to read the old plan slot {pointer}: {e}")
            return [live, _Slot(pointer, None, None)]
        if old.unreadable or (not old.empty and old.manifest.status != "pending"):
            self.store.clear_old_slot(pointer, old.key)
            old = _Slot(pointer, None, None)
        return [live, old]

    def _current(self, name: str) -> _Slot:
        """
        The slot holding the plan a run applies for `name`. When both layouts
        hold a pending plan, the newer one is used and the other superseded.
        """
        slots = self._slots(name)
        live = slots[0]
        pending = [
            s
            for s in slots
            if not s.empty and not s.unreadable and s.manifest.status == "pending"
        ]
        if live.unreadable or not pending:
            return live
        if not live.empty and live.manifest.status == "applying":
            return live
        newest = max(pending, key=lambda s: s.manifest.plan_id)
        for slot in pending:
            if slot is not newest:
                self._retire(
                    slot,
                    "superseded",
                    reason=f"replaced by the newer plan {newest.manifest.plan_id}",
                )
        return newest

    def _move(self, key: str, status: str, manifest=None, **kwargs):
        """Move a manifest, logging rather than failing when the store errors."""
        try:
            return move(
                self.store,
                key,
                status,
                self._now(),
                run_id=self.run_id,
                plan_id=manifest.plan_id if manifest else None,
                **kwargs,
            )
        except BackendError as e:
            log.warn(f"unable to mark saved plan {key} {status}: {e}")
            return None

    def _retire(self, slot: _Slot, status: str, reason: Optional[str] = None):
        """Move a pending plan to a terminal status and remove its file."""
        moved = self._move(
            slot.key, status, slot.manifest, expect={"pending"}, reason=reason
        )
        if moved is not None:
            self.store.retire(slot.key, moved)
        return moved

    def is_ready(self) -> bool:
        """
        is_ready performs a test to ensure that the handler is able to perform
        the required operations in s3
        """
        if self.app_state.root_options.backend != Backends.S3:
            return False
        if self.app_state.root_options.backend_plans is not True:
            return False
        if self.app_state.authenticators.get("aws") is None:
            return False

        if self._ready is not True:
            filename = str(uuid4().hex[:6].upper())
            if self.s3_client.list_objects(
                Bucket=self.bucket,
                Prefix=f"{self.prefix}/{filename}",
            ).get("Contents"):
                raise HandlerError(
                    f"Error initializing S3Handler, remote file already exists: {filename}"
                )
            try:
                self.s3_client.upload_file(
                    "/dev/null",
                    self._bucket,
                    f"{self.prefix}/{filename}",
                )
            except boto3.exceptions.S3UploadFailedError as e:
                raise HandlerError(
                    f"Error initializing S3Handler, could not create file: {e}"
                )
            try:
                self.s3_client.delete_object(
                    Bucket=self.bucket,
                    Key=f"{self.prefix}/{filename}",
                )
            except boto3.exceptions.S3UploadFailedError as e:
                raise HandlerError(
                    f"Error initializing S3Handler, could not delete file: {e}"
                )
            self._ready = True
        return self._ready

    def has_plan(self, definition: "Definition") -> bool:
        """
        has_plan checks if a remote plan file exists for the given definition.
        This allows the system to skip init/plan if a plan is already available.

        Only a pending, unexpired plan is offered. A manifest that can't be
        read is logged and treated as no plan, never as a reason to stop.
        """
        if not self.is_ready():
            return False

        try:
            slot = self._current(definition.name)
        except HandlerError as e:
            log.warn(f"saved plan of {definition.name} is not offered: {e}")
            return False
        if slot.empty:
            return False
        if slot.unreadable or slot.manifest.storage == "preview":
            return False
        plan_key = slot.manifest.plan_key
        if slot.manifest.status != "pending":
            log.debug(f"saved plan {plan_key} is {slot.manifest.status}; ignoring it")
            return False
        if slot.manifest.is_expired(self._now()):
            log.info(f"saved plan {plan_key} has expired")
            self._retire(slot, "expired")
            return False
        try:
            response = self.s3_client.head_object(Bucket=self.bucket, Key=plan_key)
            return response.get("ContentLength", 0) > 0
        except botocore.exceptions.ClientError as e:
            if e.response.get("Error", {}).get("Code") not in ("404", "NoSuchKey"):
                log.warn(f"unable to check saved plan {plan_key}: {e}")
            return False

    def execute(
        self,
        action: "TerraformAction",
        stage: "TerraformStage",
        deployment: str,
        definition: "Definition",
        working_dir: str,
        result: Union["TerraformResult", None] = None,
    ) -> None:  # pragma: no cover
        # save a copy of the planfile to the backend state bucket
        if action in self.execution_functions.keys():
            if stage in self.execution_functions[action].keys():
                self.execution_functions[action][stage](
                    deployment=deployment,
                    definition=definition,
                    working_dir=working_dir,
                    result=result,
                )

    def _force_plan(self) -> bool:
        """Whether this run plans regardless of any saved plan."""
        return bool(getattr(self.app_state.terraform_options, "force_plan", False))

    def _check_plan(self, deployment: str, definition: "Definition", **kwargs):
        """check_plan runs while the plan is being checked, it should fetch a file from the backend and store it in the local location"""
        planfile = Path(definition.plan_file)
        with self._lock:
            self._base_versions[definition.name] = self._state_version_id(
                definition.name
            )

        if self._force_plan():
            # A forced plan supersedes the saved one, so drop it now rather than
            # relying on the upload: _post_plan only uploads when terraform
            # reports changes, so a forced plan that finds none would otherwise
            # leave the superseded plan in place for a later apply to run.
            if planfile.exists():
                planfile.unlink()
            for slot in self._slots(definition.name):
                if slot.empty or slot.unreadable:
                    continue
                if self._retire(
                    slot,
                    "superseded",
                    reason=f"replaced by a forced plan in run {self.run_id}",
                ):
                    log.info(
                        f"forced plan: saved plan {slot.manifest.plan_key} is now superseded"
                    )
            return None

        # ensure planfile does not exist or is zero bytes if it does
        if planfile.exists():
            if planfile.stat().st_size == 0:
                planfile.unlink()
            else:
                raise HandlerError(f"planfile already exists: {planfile}")

        self.get_plan(definition)
        return None

    def get_plan(self, definition: "Definition") -> bool:
        """
        Download the saved plan has_plan reported and leave it at the
        definition's plan file, refusing one that fails the apply gate.

        Returns:
            bool: True if a usable plan is in place for this definition
        """
        statefile = f"{self.prefix}/{definition.name}/terraform.tfstate"
        planfile = Path(definition.plan_file)

        slot = self._current(definition.name)
        if slot.empty:
            log.debug(f"no saved plan in {slot.pointer}")
            return False
        if slot.unreadable:
            log.warn(f"saved plan {slot.key} has an unreadable manifest; not using it")
            return False
        remotefile = slot.manifest.plan_key
        if slot.manifest.status != "pending":
            log.debug(f"saved plan {remotefile} is {slot.manifest.status}")
            return False

        if not self._s3_get_plan(planfile.resolve(), remotefile):
            return False
        if not planfile.exists():
            raise HandlerError(f"planfile not found after download: {planfile}")

        reason = refusal(slot.manifest, planfile, self._now())
        if reason:
            log.warn(f"saved plan {remotefile} refused: {reason}")
            planfile.unlink()
            expired = slot.manifest.is_expired(self._now())
            self._retire(slot, "expired" if expired else "discarded", reason)
            return False

        # verify the lineage and serial from the planfile matches the statefile
        if not self._verify_lineage(planfile, statefile):
            log.warn(
                f"planfile {remotefile} lineage does not match statefile, remote plan is unsuitable and will be removed"
            )
            self._retire(
                slot, "stale", reason="the state changed after the plan was made"
            )
            planfile.unlink()
            return False

        with self._lock:
            self._plans[definition.name] = slot
        log.info(
            f"remote planfile downloaded: s3://{self.bucket}/{remotefile} -> {planfile}"
        )
        return True

    def _post_plan(
        self,
        definition: "Definition",
        result: "TerraformResult",
        working_dir: Optional[str] = None,
        **kwargs,
    ):
        """
        Upload the plan, then record it, then point its slot to it, so a record
        never names a plan file that is not there and a slot never names a
        record that is not there. A plan whose slot can't be pointed is
        discarded, since no run could find it.
        """
        planfile = Path(definition.plan_file)
        logfile = planfile.with_suffix(".log")
        name = definition.name

        result.log_file(logfile.resolve())
        try:
            if (
                planfile.exists()
                and planfile.stat().st_size > 0
                and result.exit_code == 2
            ):
                manifest = self._new_manifest(definition, planfile, working_dir)
                self.store.upload(planfile, manifest.plan_key)
                log.info(
                    f"remote planfile uploaded: {planfile} -> s3://{self.bucket}/{manifest.plan_key}"
                )
                key = self._write_manifest(manifest)
                self._upload_log(logfile, manifest)
                pointer = self.slot_key(name)
                try:
                    self.store.point(pointer, key)
                except BackendError:
                    self._retire(
                        _Slot(pointer, key, manifest),
                        "discarded",
                        reason="its slot could not be written",
                    )
                    raise
                with self._lock:
                    self._plans[name] = _Slot(pointer, key, manifest)
                if self.config.plan_json:
                    self._upload_plan_json(planfile, manifest)
            return None
        except HandlerError:
            raise
        except Exception as e:
            raise HandlerError(f"Error uploading planfile: {e}")
        finally:
            logfile.unlink()

    def _new_manifest(
        self,
        definition: "Definition",
        planfile: Path,
        working_dir: Optional[str] = None,
    ) -> PlanManifest:
        """Describe the plan about to be uploaded, superseding a pending one it replaces."""
        name = definition.name
        modules = plan_module_sources(definition, working_dir)
        for slot in self._slots(name):
            if not slot.empty and not slot.unreadable:
                self._retire(
                    slot,
                    "superseded",
                    reason=f"replaced by a plan from run {self.run_id}",
                )
        options = self.app_state.terraform_options
        ttl = parse_duration(getattr(options, "plan_ttl", None) or 0)
        if self._provenance is None:
            self._provenance = run_provenance(self.app_state)
        with self._lock:
            version_id = self._base_versions.get(name)
        plan_id = new_ulid()
        manifest = new_manifest(
            run_id=self.run_id,
            deployment=self.app_state.deployment,
            definition=name,
            planfile=planfile,
            plan_id=plan_id,
            plan_key=self.store.plan_key(name, plan_id),
            storage="backend",
            now=self._now(),
            ttl_seconds=ttl,
            destroy=_destroy_plan(options),
            state=self._location(name),
            provenance=self._provenance,
            base_state_version_id=version_id,
            module_sources=modules,
        )
        return manifest

    def _write_manifest(self, manifest: PlanManifest) -> str:
        """Record an uploaded plan; its file is removed if it can't be recorded."""
        key = self.store.record_key(manifest.definition, manifest.plan_id)
        try:
            self.store.write(key, manifest, create_only=True)
        except BackendError as e:
            self.store.retire(key, manifest)
            raise HandlerError(f"Error writing plan manifest: {e}")
        log.debug(f"plan manifest written for {manifest.plan_key}: {key}")
        return key

    def _upload_plan_json(self, planfile: Path, manifest: PlanManifest) -> None:
        """Keep the plan's redacted JSON beside its record, if it can be."""
        key = self.store.json_key(manifest.definition, manifest.plan_id)
        try:
            # the file holds terraform's stderr after the JSON, when it wrote any
            text = planfile.with_suffix(".tfplan.json").read_text().lstrip()
            plan, _ = json.JSONDecoder().raw_decode(text)
            self.store.put(key, encode(redact(plan)), "application/gzip")
        except Exception as e:
            log.warn(f"unable to upload the plan JSON of {manifest.definition}: {e}")
            return
        log.debug(f"plan JSON uploaded: s3://{self.bucket}/{key}")

    def _upload_log(self, logfile: Path, manifest: PlanManifest) -> None:
        """Keep terraform's plan output beside the plan record, if it can be."""
        remotelog = self.store.log_key(manifest.definition, manifest.plan_id)
        try:
            self.store.upload(logfile, remotelog)
        except Exception as e:
            log.warn(f"unable to upload plan log {remotelog}: {e}")
            return
        log.debug(
            f"remote logfile uploaded: {logfile} -> s3://{self.bucket}/{remotelog}"
        )

    def _location(self, name: str):
        try:
            location = self.app_state.backend.location(name)
        except Exception as e:
            log.debug(f"unable to describe the state location of {name}: {e}")
            return None
        return location if isinstance(location, BackendLocation) else None

    def _state_version_id(self, name: str) -> Optional[str]:
        try:
            head = self.s3_client.head_object(
                Bucket=self.bucket, Key=f"{self.prefix}/{name}/terraform.tfstate"
            )
        except (botocore.exceptions.ClientError, botocore.exceptions.BotoCoreError):
            return None
        version = head.get("VersionId")
        return None if version in (None, "null") else version

    def _pre_destroy(self, definition: "Definition", **kwargs):
        self._pre_apply(definition, destroy=True)

    def _pre_apply(self, definition: "Definition", destroy: bool = False, **kwargs):
        """
        Take the saved plan before it is applied, refusing one that fails the
        gate. A plan already on disk is checked against the slot's manifest
        too, as when `--plan-file-path` keeps a copy of a backend plan.
        """
        name = definition.name
        with self._lock:
            slot = self._plans.pop(name, None)
        if slot is None:
            try:
                slot = self._current(name)
            except HandlerError as e:
                raise PlanRefusedError(f"saved plan of {name}: {e}")
        if slot.unreadable:
            raise PlanRefusedError(f"saved plan {slot.key} has an unreadable manifest")
        if slot.empty:
            return None

        manifest = slot.manifest
        remotefile = manifest.plan_key
        if manifest.destroy != destroy:
            kind = "a destroy plan" if manifest.destroy else "not a destroy plan"
            raise PlanRefusedError(
                f"saved plan {remotefile}: it is {kind}, and this run is "
                f"{'destroying' if destroy else 'applying'}"
            )
        reason = refusal(manifest, Path(definition.plan_file), self._now())
        if reason:
            if manifest.status == "pending" and manifest.is_expired(self._now()):
                self._retire(slot, "expired", reason)
            raise PlanRefusedError(f"saved plan {remotefile}: {reason}")
        try:
            taken = move(
                self.store,
                slot.key,
                "applying",
                self._now(),
                run_id=self.run_id,
                expect={"pending"},
                plan_id=manifest.plan_id,
            )
        except BackendError as e:
            raise PlanRefusedError(f"saved plan {remotefile}: unable to take it: {e}")
        if taken is None:
            raise PlanRefusedError(
                f"saved plan {remotefile}: it is no longer pending; another run may have taken it"
            )
        with self._lock:
            self._taken[name] = (slot.pointer, slot.key, taken)
        log.debug(f"took saved plan {remotefile} ({taken.plan_id})")
        return None

    def _post_apply(self, definition: "Definition", **kwargs):
        """Mark the plan applied and every other pending plan for the definition stale."""
        self._finish(definition.name, "applied")
        mark_pending_stale(
            self.store,
            definition.name,
            self._now(),
            self.run_id,
            f"the state was changed by run {self.run_id}",
        )

    def _apply_failed(
        self, definition: "Definition", result: "TerraformResult" = None, **kwargs
    ):
        """
        A plan whose apply never reached terraform (a refusal or a failed
        hook) is released back to pending; otherwise it failed.
        """
        if result is not None and getattr(result, "outside_terraform", False) is True:
            self._finish(
                definition.name,
                "pending",
                reason="released: terraform did not start",
                retire=False,
            )
        else:
            self._finish(definition.name, "failed", reason="terraform did not finish")

    def _finish(
        self,
        name: str,
        status: str,
        reason: Optional[str] = None,
        retire: bool = True,
    ) -> None:
        with self._lock:
            taken = self._taken.pop(name, None)
        if taken is None:
            return
        _, key, manifest = taken
        for attempt in range(FINISH_ATTEMPTS):
            try:
                moved = move(
                    self.store,
                    key,
                    status,
                    self._now(),
                    run_id=self.run_id,
                    reason=reason,
                    expect={"applying"},
                    plan_id=manifest.plan_id,
                )
                break
            except BackendError as e:
                log.warn(
                    f"unable to mark saved plan {manifest.plan_key} {status} "
                    f"(attempt {attempt + 1} of {FINISH_ATTEMPTS}): {e}"
                )
        else:
            return
        if moved is None:
            return
        log.debug(f"saved plan {manifest.plan_key} is now {status}")
        if retire:
            self.store.retire(key, moved)

    def teardown(self, deployment: str, working_dir: str) -> None:
        """Mark any plan this run took but never finished applying as failed."""
        for name in list(self._taken):
            self._finish(
                name, "failed", reason="the run ended before the apply finished"
            )

    def _s3_get_plan(self, planfile: Path, remotefile: str) -> bool:
        """_get_plan downloads the file from s3"""
        # fetch the planfile from the backend
        downloaded = False
        try:
            self.s3_client.download_file(self.bucket, remotefile, planfile)
            # make sure the local file exists, and is greater than 0 bytes
            downloaded = True
        except botocore.exceptions.ClientError as e:
            if e.response["Error"]["Code"] == "404":
                log.debug(f"remote plan {remotefile} not found")
                pass
            else:
                raise HandlerError(f"Error downloading planfile: {e}")
        return downloaded

    def _verify_lineage(self, planfile: Path, statefile: str) -> bool:
        # load the statefile as a json object from the backend
        state = None
        try:
            state = json.loads(
                self.s3_client.get_object(Bucket=self.bucket, Key=statefile)[
                    "Body"
                ].read()
            )
        except botocore.exceptions.ClientError as e:
            if e.response["Error"]["Code"] not in ("NoSuchKey", "404"):
                raise HandlerError(f"Error downloading statefile: {e}")
            # no prior state; only a plan made against empty state is valid
            state = None

        # load the planfile as a json object
        plan = None
        try:
            with ZipFile(str(planfile), "r") as zip:
                with zip.open("tfstate") as f:
                    plan = json.loads(f.read())
        except Exception as e:
            raise HandlerError(f"Error loading planfile: {e}")

        if state is None:
            return bool(plan) and plan.get("serial") == 0 and not plan.get("lineage")

        # compare the lineage and serial from the planfile to the statefile
        if not (state and plan):
            return False
        if state["serial"] != plan["serial"]:
            return False
        if state["lineage"] != plan["lineage"]:
            return False

        return True


def _destroy_plan(options) -> bool:
    """Whether terraform made a destroy plan, as it does for either flag."""
    return bool(getattr(options, "destroy", False)) or bool(
        getattr(options, "plan_destroy", False)
    )
