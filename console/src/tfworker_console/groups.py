"""
Deployment groups, such as Production, Non-prod and Sandbox.

Groups live in a YAML file named by ``TFWORKER_CONSOLE_GROUPS_FILE``, beside
the stores file, so they survive a rebuild of the projection:

.. code-block:: yaml

    groups:                 # listed in fleet sort order
      - name: Production
        plan_ttl: 1d        # pending saved plans older than this are flagged
        force_unlock: admins
        full_plans: false   # unset uses the store's full_plans
      - name: Sandbox
        force_unlock: operators
    rules:                  # first match wins
      - match: "prod-*"     # a case-sensitive glob (*, ?, [...])
        group: Production
      - store: dev          # optionally only in one store
        match: "*"
        group: Sandbox
    deployments:            # by hand; wins over every rule
      prod/legacy-app: Production

A deployment belongs to exactly one group. One that no rule or assignment
names is in Unassigned, which comes last and has the default policy.
"""

from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Dict, Iterable, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from tfworker.util.duration import parse_duration

from .settings import load_config_file

if TYPE_CHECKING:  # pragma: no cover
    from .stores import StoreConfig

UNASSIGNED = "Unassigned"


GLOB = set("*?[")


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan_ttl: Optional[float] = Field(
        None,
        description="Pending saved plans older than this are flagged `over_ttl`; "
        "seconds or a duration such as `1d`.",
    )
    force_unlock: Literal["operators", "admins"] = Field(
        "admins", description="Who may force-unlock a dead state lock in the group."
    )
    full_plans: Optional[bool] = Field(
        None,
        description="Keep and show full plans, output values included, in the "
        "group; the store's `full_plans` when unset.",
    )

    @field_validator("plan_ttl", mode="before")
    @classmethod
    def _duration(cls, value):
        if value is None:
            return None
        seconds = parse_duration(value)
        if seconds <= 0:
            raise ValueError("plan_ttl must be longer than zero")
        return seconds


class Group(Policy):
    name: str = Field(
        min_length=1,
        max_length=64,
        description="The group's name, compared without regard to case. `Unassigned` "
        "is built in.",
    )

    @field_validator("name")
    @classmethod
    def _trimmed(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("group names cannot start or end with spaces")
        return value


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    match: str = Field(
        min_length=1,
        description="Case-sensitive glob (`*`, `?` and `[...]`) on the deployment.",
    )
    store: Optional[str] = Field(None, description="Only match in this store.")
    group: str = Field(description="A group from `groups`.")

    @field_validator("match")
    @classmethod
    def _trimmed(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("patterns cannot start or end with spaces")
        return value

    def matches(self, store: str, deployment: str) -> bool:
        return (self.store is None or self.store == store) and fnmatchcase(
            deployment, self.match
        )


class GroupsFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    groups: List[Group] = Field(
        default_factory=list, description="The groups, in fleet sort order."
    )
    rules: List[Rule] = Field(
        default_factory=list,
        description="Assign deployments to groups; first match wins.",
    )
    deployments: Dict[str, str] = Field(
        default_factory=dict,
        description="`store/deployment: group` assignments by hand; they win over every rule.",
    )

    @model_validator(mode="after")
    def _consistent(self) -> "GroupsFile":
        names = [group.name for group in self.groups]
        folded = [name.casefold() for name in names]
        if UNASSIGNED.casefold() in folded:
            raise ValueError(f"{UNASSIGNED} is built in and cannot be defined")
        duplicates = sorted({n for n in names if folded.count(n.casefold()) > 1})
        if duplicates:
            raise ValueError(
                f"duplicate groups (names ignore case): {', '.join(duplicates)}"
            )
        known = set(names)
        for rule in self.rules:
            if rule.group not in known:
                raise ValueError(
                    f"rule {rule.match!r} names unknown group {rule.group}"
                )
        for key, group in self.deployments.items():
            if key.count("/") != 1 or not all(key.split("/")):
                raise ValueError(f"{key!r} must be store/deployment")
            if GLOB & set(key):
                raise ValueError(f"{key!r} is a name, not a pattern; use a rule")
            if group not in known:
                raise ValueError(f"{key} names unknown group {group}")
        return self

    def stores(self) -> set:
        """Every store a rule or assignment names."""
        named = {rule.store for rule in self.rules if rule.store}
        return named | {key.split("/")[0] for key in self.deployments}


class Groups:
    """Resolves deployments to groups, and groups to policy and sort order."""

    def __init__(self, config: Optional[GroupsFile] = None):
        self.config = config or GroupsFile()
        self._by_name = {group.name: group for group in self.config.groups}
        self._unassigned = Group(name=UNASSIGNED)

    @property
    def names(self) -> List[str]:
        """Every group in sort order, Unassigned last."""
        return [group.name for group in self.config.groups] + [UNASSIGNED]

    def canonical(self, name: str) -> str:
        """A group's configured name, given any case of it; ValueError if unknown."""
        for known in self.names:
            if known.casefold() == name.strip().casefold():
                return known
        raise ValueError(
            f"no deployment group named {name!r}; the groups are "
            + ", ".join(self.names)
        )

    def rank(self, name: str) -> int:
        names = self.names
        return names.index(name) if name in names else len(names)

    def of(self, store: str, deployment: str) -> str:
        manual = self.config.deployments.get(f"{store}/{deployment}")
        if manual:
            return manual
        for rule in self.config.rules:
            if rule.matches(store, deployment):
                return rule.group
        return UNASSIGNED

    def group(self, name: str) -> Group:
        return self._by_name.get(name, self._unassigned)

    def policy(self, store: str, deployment: str) -> Group:
        return self.group(self.of(store, deployment))

    def full_plans(self, store: "StoreConfig", deployment: str) -> bool:
        """Whether a deployment shows full plans: its group's choice, else its store's."""
        chosen = self.policy(store.name, deployment).full_plans
        return store.full_plans if chosen is None else chosen

    def assign(self, session) -> None:
        """Store every deployment's group, so scopes can filter in SQL."""
        from sqlalchemy import select

        from . import db

        for row in session.scalars(select(db.Deployment)):
            row.group_name = self.of(row.store, row.name)
        session.commit()

    def unknown_stores(self, configured: Iterable[str]) -> List[str]:
        return sorted(self.config.stores() - set(configured))


def load_groups(path: Optional[str]) -> Groups:
    if not path:
        return Groups()
    return Groups(load_config_file(path, "GROUPS_FILE", GroupsFile))
