import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Optional

import click
import pyotp
import uvicorn
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError
from tfworker.util.duration import parse_duration
from uvicorn.config import STARTUP_FAILURE

from . import aws, db, logs, version
from .app import create_app
from .auth import (
    METRICS_ROLE,
    RANKS,
    TOKEN_ROLES,
    hash_password,
    new_token,
    new_totp_secret,
    token_hash,
)
from .db import engine_from, session_factory
from .groups import load_groups
from .migrate import MigrationError, check_head, upgrade
from .reconcile import Reconciler
from .security import sign_out_everywhere
from .settings import ConfigError, ConsoleSettings, load_settings
from .stores import load_stores

log = logging.getLogger("tfworker_console.cli")


class ConsoleGroup(click.Group):
    """
    Sets up logging for every command, and logs a configuration or database
    error, or any other a command raised, as one record before exiting 1.
    With JSON logs a usage error is a record too; text logs keep click's.
    """

    def make_context(self, info_name, args, parent=None, **extra):
        try:
            self.log_settings = logs.load_log_settings()
        except ConfigError as e:
            logs.configure()
            log.error(f"configuration: {e}")
            raise click.exceptions.Exit(1)
        config = logs.configure(self.log_settings)
        try:
            ctx = super().make_context(info_name, args, parent, **extra)
        except click.UsageError as e:
            self._usage(e)
        ctx.obj = config
        return ctx

    def _usage(self, error: click.UsageError) -> None:
        # a group run without a command shows its help, which isn't an error
        if self.log_settings.log_format != "json" or isinstance(
            error, click.exceptions.NoArgsIsHelpError
        ):
            raise error
        log.error(f"usage: {error.format_message()}")
        raise click.exceptions.Exit(error.exit_code)

    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except click.UsageError as e:
            self._usage(e)
        except (click.ClickException, click.exceptions.Exit, click.Abort):
            raise
        except ConfigError as e:
            log.error(f"configuration: {e}")
        except MigrationError as e:
            log.error(f"database: {e}")
        except DBAPIError as e:
            log.error(
                f"database: {logs.describe(e)}",
                extra={"error_type": type(e).__name__},
            )
        except Exception as e:
            logs.failure(log, f"{ctx.invoked_subcommand} failed", e)
        ctx.exit(1)


@click.group(cls=ConsoleGroup)
@click.version_option(version(), prog_name="tfworker-console")
def main() -> None:
    """Run the terraform-worker console."""


APP = "tfworker_console.app:create_app"


@main.command()
@click.option("--host", default=None, help="Interface to listen on")
@click.option("--port", default=None, type=int, help="Port to listen on")
@click.option("--reload", is_flag=True, help="Reload on code changes (development)")
@click.option(
    "--demo",
    is_flag=True,
    help="Seed sample data into an empty database (TFWORKER_CONSOLE_DEMO)",
)
def serve(host, port, reload, demo) -> None:
    """Serve the console over HTTP."""
    # the app reads its settings from the environment, so the options go
    # there too; otherwise its checks would judge the default host
    if host:
        os.environ["TFWORKER_CONSOLE_HOST"] = host
    if port:
        os.environ["TFWORKER_CONSOLE_PORT"] = str(port)
    if demo:
        os.environ["TFWORKER_CONSOLE_DEMO"] = "true"
    settings = _settings()
    if reload:
        # the reloader builds the app in a child process, where a bad
        # setting would be a traceback; build it once here to check first.
        # This is development only: the check runs the app's startup work
        # twice, and a setting broken while reloading is still a traceback.
        create_app(settings)
        uvicorn.run(
            APP,
            factory=True,
            host=settings.host,
            port=settings.port,
            reload=True,
            log_config=click.get_current_context().obj,
        )
        return
    config = uvicorn.Config(
        APP,
        factory=True,
        host=settings.host,
        port=settings.port,
        log_config=click.get_current_context().obj,
    )
    # build the app before serving, so a bad setting is reported, not raised
    # from inside the server's startup
    config.load()
    server = uvicorn.Server(config)
    # as uvicorn.run does: Ctrl-C is a clean stop, and a server that never
    # started (a port in use, a failed startup) exits non-zero
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    if not server.started:
        sys.exit(STARTUP_FAILURE)


def _settings() -> ConsoleSettings:
    """The settings, with AWS sessions configured from them."""
    settings = load_settings()
    aws.configure(settings.aws_role_arn)
    return settings


def _engine(settings: ConsoleSettings) -> Engine:
    if not settings.database_url:
        raise ConfigError("set TFWORKER_CONSOLE_DATABASE_URL")
    return engine_from(settings)


@main.group("db")
def database() -> None:
    """Manage the console's database."""


@database.command("upgrade")
def db_upgrade() -> None:
    """Create or migrate the database schema."""
    upgrade(_engine(_settings()))
    log.info("the database is up to date")


@main.command()
@click.option("--store", "stores", multiple=True, help="Only this store (repeatable)")
@click.option(
    "--rebuild", is_flag=True, help="Empty the projection first, then reconcile all"
)
@click.option(
    "--fail-on-store-errors/--no-fail-on-store-errors",
    default=True,
    show_default=True,
    help="Exit 1 when any store had errors; database errors exit 1 either way",
)
def reconcile(stores, rebuild, fail_on_store_errors) -> None:
    """Project the stores' run records, status, plans and locks into the database."""
    settings = _settings()
    if not settings.stores_file:
        # nothing to read, and nothing is forgotten: reconciling an empty list
        # would drop every store's projection. Exit 0, so a scheduled
        # reconcile on a console still being set up doesn't fail every run.
        log.warning("TFWORKER_CONSOLE_STORES_FILE is not set; nothing to reconcile")
        return
    configured = load_stores(settings.stores_file)
    unknown = sorted(set(stores) - {store.name for store in configured})
    if unknown:
        raise click.UsageError(f"unknown store: {', '.join(unknown)}")
    engine = _engine(settings)
    # a rollout's new pods may not have migrated yet
    check_head(engine)
    reconciler = Reconciler(
        configured,
        session_factory(engine),
        groups=load_groups(settings.groups_file),
    )
    if rebuild:
        if stores:
            raise click.UsageError("--rebuild reconciles every store")
        summaries = reconciler.rebuild()
    elif stores:
        summaries = [reconciler.reconcile(name) for name in stores]
    else:
        # every store, and a store no longer configured is forgotten
        summaries = reconciler.reconcile_all()
    for summary in summaries:
        summary.log(log)
    failed = [summary.store for summary in summaries if summary.errors]
    if any(summary.database_errors for summary in summaries):
        raise SystemExit(1)
    if failed and fail_on_store_errors:
        raise SystemExit(1)
    if failed:
        log.warning(f"stores with errors, exiting 0: {', '.join(failed)}")


def _sessions(settings: ConsoleSettings):
    return session_factory(_engine(settings))


def _now() -> datetime:
    return datetime.now(timezone.utc)


ROLE = click.Choice(sorted(RANKS, key=RANKS.__getitem__))
TOKEN_ROLE = click.Choice(TOKEN_ROLES)


def _groups(settings: ConsoleSettings, groups) -> Optional[list]:
    """Grant groups by their configured names, or None for every group."""
    if not groups:
        return None
    known = load_groups(settings.groups_file)
    try:
        return [known.canonical(group) for group in groups]
    except ValueError as e:
        raise click.UsageError(str(e))


@main.group()
def users() -> None:
    """Manage local accounts. The first admin is created here."""


@users.command("create")
@click.argument("username")
@click.option("--role", type=ROLE, required=True, help="viewer, operator or admin")
@click.option(
    "--group",
    "groups",
    multiple=True,
    help="Only in this deployment group (repeatable)",
)
@click.option(
    "--break-glass",
    is_flag=True,
    help="May sign in with a password while SSO is enforced",
)
@click.option("--totp", is_flag=True, help="Require a one-time code; prints its secret")
@click.password_option(prompt="Password", help="Prompted when not given")
def users_create(username, role, groups, break_glass, totp, password) -> None:
    """Create a local account."""
    settings = _settings()
    groups = _groups(settings, groups)
    with _sessions(settings)() as session:
        if session.get(db.User, username) is not None:
            raise click.UsageError(f"{username} already exists")
        secret = new_totp_secret() if totp else None
        session.add(
            db.User(
                username=username,
                source="local",
                password_hash=hash_password(password),
                totp_secret=secret,
                break_glass=break_glass,
                disabled=False,
                created_at=_now(),
            )
        )
        session.flush()
        session.add(db.UserGrant(username=username, role=role, groups=groups))
        session.commit()
    click.echo(f"created {username} ({role})")
    if secret:
        uri = pyotp.TOTP(secret).provisioning_uri(
            name=username, issuer_name="tfworker console"
        )
        click.echo(f"one-time code secret: {secret}\n{uri}")


@users.command("grant")
@click.argument("username")
@click.option("--role", type=ROLE, required=True, help="viewer, operator or admin")
@click.option(
    "--group",
    "groups",
    multiple=True,
    help="Only in this deployment group (repeatable)",
)
@click.option("--replace", is_flag=True, help="Drop the account's other roles first")
def users_grant(username, role, groups, replace) -> None:
    """Give a local account a role, on every group or only some."""
    settings = _settings()
    groups = _groups(settings, groups)
    with _sessions(settings)() as session:
        if session.get(db.User, username) is None:
            raise click.UsageError(f"no user named {username}")
        if replace:
            for row in session.scalars(
                select(db.UserGrant).where(db.UserGrant.username == username)
            ):
                session.delete(row)
        session.add(db.UserGrant(username=username, role=role, groups=groups))
        session.commit()
    click.echo(f"granted {role} to {username}")


@users.command("set-password")
@click.argument("username")
@click.password_option(prompt="New password", help="Prompted when not given")
def users_set_password(username, password) -> None:
    """Set a password; this also lifts a lockout and ends open sessions."""
    with _sessions(_settings())() as session:
        user = session.get(db.User, username)
        if user is None or user.source != "local":
            raise click.UsageError(f"no local user named {username}")
        user.password_hash = hash_password(password)
        user.failed_logins = 0
        user.locked_until = None
        sign_out_everywhere(session, username)
        session.commit()
    click.echo(f"password changed for {username}")


@users.command("disable")
@click.argument("username")
def users_disable(username) -> None:
    """Stop an account signing in; its open sessions end on their next request."""
    with _sessions(_settings())() as session:
        user = session.get(db.User, username)
        if user is None:
            raise click.UsageError(f"no user named {username}")
        user.disabled = True
        session.commit()
    click.echo(f"disabled {username}")


@users.command("sign-out")
@click.argument("username")
def users_sign_out(username) -> None:
    """
    End an account's open sessions. An SSO user's roles are read at sign-in,
    so do this after changing their groups at the identity provider.
    """
    with _sessions(_settings())() as session:
        if session.get(db.User, username) is None:
            raise click.UsageError(f"no user named {username}")
        sign_out_everywhere(session, username)
        session.commit()
    click.echo(f"signed out {username}")


@users.command("list")
def users_list() -> None:
    """List local and SSO accounts with their grants."""
    with _sessions(_settings())() as session:
        for user in session.scalars(select(db.User).order_by(db.User.username)):
            grants = ", ".join(
                grant.role + (f" in {'/'.join(grant.groups)}" if grant.groups else "")
                for grant in session.scalars(
                    select(db.UserGrant).where(db.UserGrant.username == user.username)
                )
            )
            flags = [user.source]
            flags += ["break-glass"] if user.break_glass else []
            flags += ["totp"] if user.totp_secret else []
            flags += ["disabled"] if user.disabled else []
            locked = user.locked_until is not None and _now() < user.locked_until
            flags += ["locked"] if locked else []
            click.echo(f"{user.username}\t{grants or '-'}\t{' '.join(flags)}")


@main.group()
def tokens() -> None:
    """Manage API tokens for integrations."""


@tokens.command("create")
@click.argument("name")
@click.option(
    "--role",
    type=TOKEN_ROLE,
    required=True,
    help="metrics makes a token that can only scrape /metrics",
)
@click.option(
    "--group",
    "groups",
    multiple=True,
    help="Only in this deployment group (repeatable)",
)
@click.option("--expires-in", default=None, help="A duration such as 90d")
@click.option("--created-by", default="cli", help="Recorded as the token's creator")
def tokens_create(name, role, groups, expires_in, created_by) -> None:
    """Create a token; it is shown once."""
    settings = _settings()
    if role == METRICS_ROLE and groups:
        raise click.UsageError("a metrics token reads the whole fleet; drop --group")
    groups = _groups(settings, groups)
    now = _now()
    expires = None
    if expires_in is not None:
        try:
            seconds = parse_duration(expires_in)
        except ValueError as e:
            raise click.UsageError(f"--expires-in: {e}")
        if seconds <= 0:
            raise click.UsageError("--expires-in must be longer than zero")
        expires = now + timedelta(seconds=seconds)
    token = new_token()
    with _sessions(settings)() as session:
        if session.get(db.ApiToken, name) is not None:
            raise click.UsageError(f"a token named {name} already exists")
        session.add(
            db.ApiToken(
                name=name,
                token_hash=token_hash(token),
                role=role,
                groups=groups,
                created_by=created_by,
                created_at=now,
                expires_at=expires,
            )
        )
        session.commit()
    click.echo(token)


@tokens.command("revoke")
@click.argument("name")
def tokens_revoke(name) -> None:
    """Revoke a token; integrations using it are refused at once."""
    with _sessions(_settings())() as session:
        row = session.get(db.ApiToken, name)
        if row is None:
            raise click.UsageError(f"no token named {name}")
        session.delete(row)
        session.commit()
    click.echo(f"revoked {name}")


@tokens.command("list")
def tokens_list() -> None:
    """List tokens with their roles and expiry; never the tokens themselves."""
    with _sessions(_settings())() as session:
        rows = session.scalars(select(db.ApiToken))
        for row in sorted(rows, key=lambda row: row.name):
            expires = row.expires_at.isoformat() if row.expires_at else "never"
            used = row.last_used.isoformat() if row.last_used else "never"
            click.echo(f"{row.name}\t{row.role}\texpires {expires}\tlast used {used}")
