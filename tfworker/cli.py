#!/usr/bin/env python
import click
from pydantic import ValidationError

import tfworker.util.log as log
import tfworker.util.terraform as tf_util
from tfworker.app_state import AppState
from tfworker.cli_options import CLIOptionsClean, CLIOptionsRoot, CLIOptionsTerraform
from tfworker.commands.clean import CleanCommand
from tfworker.commands.config import log_limiter
from tfworker.commands.env import EnvCommand
from tfworker.commands.plans import PLAN_STATUSES, PlansCommand
from tfworker.commands.root import RootCommand
from tfworker.commands.terraform import TerraformCommand
from tfworker.exceptions import HandlerError
from tfworker.util.cli import (
    handle_option_error,
    pydantic_to_click,
    validate_deployment,
    validate_host,
)
from tfworker.util.duration import parse_duration


@click.group()
@pydantic_to_click(CLIOptionsRoot)
@click.version_option(package_name="terraform-worker")
@click.pass_context
def cli(ctx: click.Context, **kwargs):
    """
    The terraform worker is a command line utility to orchestrate terraform

    The goal is to reduce the amount of boiler plate terraform code, and allow
    for both a more dynamic execution, as well as a more controlled execution.
    Through a combination of definitions and providers specified in the configuration
    file, the worker can be used to build, destroy, and manage terraform deployments.
    """
    try:
        validate_host()
    except NotImplementedError as e:
        log.msg(str(e), log.LogLevel.ERROR)
        ctx.exit(1)

    try:
        options = CLIOptionsRoot.model_validate(kwargs)
    except ValidationError as e:
        handle_option_error(e)

    log.log_level = log.LogLevel[options.log_level]
    log.log_format = log.LogFormat[options.log_format]
    log.msg(f"set log level to {options.log_level}", log.LogLevel.DEBUG)
    app_state = AppState(root_options=options)
    ctx.obj = app_state
    register_plugins()
    log.trace("initialized root options")


@cli.command()
@pydantic_to_click(CLIOptionsClean)
@click.argument("deployment", envvar="WORKER_DEPLOYMENT", callback=validate_deployment)
@click.pass_context
def clean(ctx: click.Context, deployment: str, **kwargs):  # noqa: E501
    """
    Clean up remnants of a deployment

    Once a deployment is destroyed via terraform, there are traces left in
    the backend such as S3 buckets, DynamoDB tables, etc. This command will
    verify the state is empty, and then remove those traces from the backend.
    """
    RootCommand(deployment=deployment)

    try:
        options = CLIOptionsClean.model_validate(kwargs)
    except ValidationError as e:
        handle_option_error(e)

    ctx.obj.clean_options = options
    log.info(f"cleaning Deployment: {deployment}")
    log_limiter()

    cc = CleanCommand(deployment=deployment)
    cc.exec()


@cli.command()
@pydantic_to_click(CLIOptionsTerraform)
@click.argument("deployment", envvar="WORKER_DEPLOYMENT", callback=validate_deployment)
@click.pass_context
def terraform(ctx: click.Context, deployment: str, **kwargs):
    """
    Execute terraform orchestration on all or a subset of definitions in a deployment

    The terraform command is used to plan, apply, and destroy terraform deployments. It
    dynamically creates and breaks down large states into smaller subsets of deployments
    which can share common parameters and a fixed set of providers.
    """
    # @TODO: Add support for a --target flag to target specific IDs in a definition

    RootCommand(deployment=deployment)

    try:
        options = CLIOptionsTerraform.model_validate(kwargs)
    except ValidationError as e:
        handle_option_error(e)

    ctx.obj.terraform_options = options
    ctx.obj.terraform_version = tf_util.get_terraform_version(
        options.terraform_bin or "terraform"
    )
    # attach run identity to every structured record; central logging otherwise
    # cannot tell concurrent runs of different deployments apart
    log.set_context(
        deployment=deployment,
        run_id=getattr(ctx.obj.root_options, "run_id", None),
    )
    log.info(f"building Deployment: {deployment}")
    log_limiter()
    tfc = TerraformCommand(deployment=deployment)
    tfc.phases.setup(deployment)

    if tfc.app_state.handlers is not None:
        try:
            tfc.app_state.handlers.exec_setup(
                deployment=deployment,
                definitions=tfc.app_state.definitions,
                working_dir=str(tfc.app_state.working_dir),
                terraform_options=tfc.app_state.terraform_options,
            )
        except HandlerError as e:
            log.error(f"handler setup failed: {e}")
            tfc.phases.teardown(deployment)
            ctx.exit(1)

    run_failed = True
    try:
        # Prepare the provider cache
        tfc.prep_providers()
        tfc.terraform_init()
        tfc.terraform_plan()
        tfc.terraform_apply_or_destroy()
        run_failed = False
    finally:
        tfc.phases.teardown(deployment)
        if tfc.app_state.handlers is not None:
            try:
                # when the run already failed, teardown errors are only
                # logged so they cannot replace the original failure
                tfc.app_state.handlers.exec_teardown(
                    deployment=deployment,
                    working_dir=str(tfc.app_state.working_dir),
                    raise_errors=not run_failed,
                )
            except HandlerError:
                # exec_teardown already logged the failure with the handler name
                ctx.exit(1)


@cli.command()
@click.argument("deployment", envvar="WORKER_DEPLOYMENT", callback=validate_deployment)
@click.pass_context
def env(ctx: click.Context, deployment: str, **kwargs):
    """
    Export environment variables for the configured backend

    This command can be useful to setup environment credentials, that the
    worker will use. It handles configuration for the different backends
    allowing you to `eval` the output to have terraform commands work as
    the worker will execute them. This can be helpful when doing manual
    state management
    """
    RootCommand(deployment=deployment)
    env = EnvCommand(deployment=deployment)
    env.exec()


@cli.group()
def plans():
    """
    List, discard and sweep saved plans

    Works on the manifests saved plans get in an S3 backend, under
    `<prefix>/_tfworker/plans/`.
    """


def _deployment(f):
    return click.argument(
        "deployment", envvar="WORKER_DEPLOYMENT", callback=validate_deployment
    )(f)


def _duration(ctx, param, value):
    if value is None:
        return None
    try:
        seconds = parse_duration(value)
    except ValueError as e:
        raise click.BadParameter(str(e))
    if seconds <= 0:
        raise click.BadParameter("must be longer than zero")
    return seconds


@plans.command("list")
@_deployment
@click.option(
    "--status",
    "statuses",
    multiple=True,
    type=click.Choice(PLAN_STATUSES),
    help="Only plans in this status; may be given more than once",
)
@click.option("--definition", "-d", help="Only plans for this definition")
@click.option("--json", "as_json", is_flag=True, help="Print the manifests as JSON")
def plans_list(deployment: str, statuses, definition, as_json):
    """List saved plans, oldest first"""
    RootCommand(deployment=deployment)
    PlansCommand(deployment=deployment).list_plans(statuses, definition, as_json)


@plans.command("discard")
@_deployment
@click.argument("plan_ids", nargs=-1, required=True)
@click.option("--reason", required=True, help="Why the plans are discarded")
@click.option("--definition", "-d", help="Only look for the plans in this definition")
def plans_discard(deployment: str, plan_ids, reason, definition):
    """Discard pending plans so no run can apply them"""
    RootCommand(deployment=deployment)
    PlansCommand(deployment=deployment).discard(plan_ids, reason, definition)


@plans.command("gc")
@_deployment
@click.option(
    "--dry-run",
    is_flag=True,
    help="Report what would be retired or deleted, change nothing",
)
@click.option(
    "--applying-timeout",
    callback=_duration,
    help="Also mark plans applying for longer than this (such as 6h) failed",
)
@click.option(
    "--all-records",
    is_flag=True,
    help="Check every plan record, not only those in the pending index",
)
@click.option(
    "--discard-unconfigured",
    is_flag=True,
    help="Discard plans for definitions missing from the configuration, even when their state exists",
)
@click.option(
    "--json-older-than",
    callback=_duration,
    help="Also delete the plan JSON (s3 handler plan_json) of plans that stopped being appliable longer ago than this (such as 30d)",
)
@click.option("--json", "as_json", is_flag=True, help="Print the result as JSON")
def plans_gc(
    deployment: str,
    dry_run,
    applying_timeout,
    all_records,
    discard_unconfigured,
    json_older_than,
    as_json,
):
    """Retire saved plans that are stale, expired or orphaned"""
    RootCommand(deployment=deployment)
    PlansCommand(deployment=deployment).gc(
        dry_run,
        applying_timeout,
        as_json,
        all_records,
        discard_unconfigured,
        json_older_than,
    )


# @TODO: Command to list all definitions in the backend for a given deployment
# @TODO: Command to pull the remote state for a given deployment


def register_plugins():
    """
    Register the plugins
    """

    # Register Handlers
    log.trace("registering handlers")
    import tfworker.handlers  # noqa: F401

    # from tfworker.handlers.bitbucket import BitbucketHandler  # noqa: F401
    # from tfworker.handlers.s3 import S3Handler  # noqa: F401
    # from tfworker.handlers.trivy import TrivyHandler  # noqa: F401
    # from tfworker.handlers.trivy import SnykHandler  # noqa: F401
    # Register Copiers
    log.trace("registering copiers")
    import tfworker.copier  # noqa: F401


if __name__ == "__main__":
    cli()
