# This file contains functions primarily used by the "TerraformCommand" class
# the goal of moving these functions here is to reduce the responsibility of
# the TerraformCommand class, making it easier to test and maintain
import pathlib
import re
import shutil
from functools import lru_cache
from tempfile import TemporaryDirectory
from typing import Dict, List, Tuple, Union

import click

import tfworker.util.log as log
import tfworker.util.terraform_helpers as tfhelpers
from tfworker.constants import (
    TF_PROVIDER_DEFAULT_HOSTNAME,
    TF_PROVIDER_DEFAULT_LOCKFILE,
    TF_PROVIDER_DEFAULT_NAMESPACE,
)
from tfworker.exceptions import TFWorkerException
from tfworker.providers import ProviderGID, ProvidersCollection
from tfworker.util.system import get_platform, pipe_exec, pipe_exec_logged, strip_ansi


@lru_cache
def get_terraform_version(terraform_bin: str, validation=False) -> tuple[int, int]:
    """
    Get the terraform version and return the major and minor version.

    Args:
        terraform_bin (str): The path to the terraform binary.
        validation (bool, optional): A boolean indicating if the function should raise an error if the version cannot be determined. Defaults to False.
    """

    # @TODO: instead of exiting, raise an error to handle it in the caller
    def click_exit():
        log.error(f"unable to get terraform version from {terraform_bin} version")
        click.get_current_context().exit(1)

    def validation_exit():
        raise ValueError(
            f"unable to get terraform version from {terraform_bin} version"
        )

    return_code, stdout, stderr = pipe_exec(f"{terraform_bin} version")
    if return_code != 0:
        if validation:
            validation_exit()
        click_exit()
    version = stdout.decode("UTF-8").split("\n")[0]
    version_search = re.search(r".*\s+v(\d+)\.(\d+)\.(\d+)", version)
    if version_search:
        log.debug(
            f"Terraform Version Result: {version}, using major:{version_search.group(1)}, minor:{version_search.group(2)}",
        )
        return (int(version_search.group(1)), int(version_search.group(2)))
    else:
        if validation:
            validation_exit()
        click_exit()


def version_at_least(
    terraform_bin: str | Tuple[int, int], major: int, minor: int
) -> bool:
    """Return True if the terraform version is at least the given version."""

    if isinstance(terraform_bin, tuple):
        current_major, current_minor = terraform_bin
    else:
        current_major, current_minor = get_terraform_version(terraform_bin)

    return (current_major, current_minor) >= (major, minor)


def mirror_providers(
    providers: ProvidersCollection, terraform_bin: str, working_dir: str, cache_dir: str
) -> None:
    """
    Mirror the providers in the cache directory.

    Args:
        providers (ProvidersCollection): The providers to mirror.
        terraform_bin (str): The path to the terraform binary.
        working_dir (str): The working directory.
        cache_dir (str): The cache directory.
    """
    log.debug(f"Mirroring providers to {cache_dir}")
    try:
        with tfhelpers._write_mirror_configuration(
            providers, working_dir, cache_dir
        ) as temp_dir:
            return_code, stdout, stderr = pipe_exec_logged(
                f"{terraform_bin} providers mirror {cache_dir}",
                label="terraform providers mirror",
                cwd=temp_dir,
                extra={"cache_dir": cache_dir},
            )
            if return_code != 0:
                raise TFWorkerException(f"Unable to mirror providers: {stderr}")
    except IndexError:
        log.debug("All providers in cache")


def link_pinned_providers(
    providers: ProvidersCollection, cache_dir: str, mirror_dir: str
) -> None:
    """
    Build a filesystem mirror that holds only the pinned version of each provider.

    mirror_dir is rebuilt from scratch, and each provider's package in the
    provider cache is linked into it, so
    `terraform providers lock -fs-mirror=<mirror_dir>` can only select the
    versions the configuration pins, whatever else the cache holds.

    Args:
        providers (ProvidersCollection): The configured providers.
        cache_dir (str): The provider cache, already populated by mirror_providers.
        mirror_dir (str): The directory to build the mirror in.

    Raises:
        TFWorkerException: If a provider version is not a single version, or its
            package for this platform is not in the provider cache.
    """
    opsys, arch = get_platform()
    cache = pathlib.Path(cache_dir).absolute()
    shutil.rmtree(mirror_dir, ignore_errors=True)
    for provider in providers.values():
        version = tfhelpers.ensure_concrete_version_for_lockfile(
            provider.config.requirements.version
        )
        gid = provider.gid
        package = f"terraform-provider-{gid.type}_{version}_{opsys}_{arch}.zip"
        source = tfhelpers._get_provider_cache_dir(gid, str(cache)) / package
        if not source.is_file():
            raise TFWorkerException(
                f"provider {gid} {version} for {opsys}_{arch} is not in the provider cache {cache}"
            )
        target_dir = pathlib.Path(mirror_dir) / gid.hostname / gid.namespace / gid.type
        target_dir.mkdir(parents=True, exist_ok=True)
        link = target_dir / package
        link.symlink_to(source)
        log.trace(f"pinned provider {gid} {version} at {link}")


def lock_providers(
    terraform_bin: str,
    definition_path: str,
    mirror_dir: str,
    env: Dict[str, str],
    name: str,
    plugin_cache: bool = False,
) -> None:
    """
    Write the definition's lock file with `terraform providers lock`.

    Terraform reads the configuration, including the modules `terraform get`
    fetched, to find every provider it needs, and locks the version it finds in
    mirror_dir. With plugin_cache, it hashes the copy fill_plugin_cache put in
    the plugin cache instead of unpacking the package again. Any lock file
    already in the definition is replaced.

    Args:
        terraform_bin (str): The path to the terraform binary.
        definition_path (str): The prepared definition directory.
        mirror_dir (str): A mirror holding only the pinned providers.
        env (Dict[str, str]): The environment for terraform.
        name (str): The definition name, for logs and errors.
        plugin_cache (bool): Pass -enable-plugin-cache, which needs terraform 1.8.

    Raises:
        TFWorkerException: If terraform cannot lock the providers, for example
            when a module needs a provider the configuration does not pin, or a
            version constraint excludes the pinned version.
    """
    lockfile = pathlib.Path(definition_path) / TF_PROVIDER_DEFAULT_LOCKFILE
    lockfile.unlink(missing_ok=True)
    opsys, arch = get_platform()
    cache_flag = " -enable-plugin-cache" if plugin_cache else ""
    return_code, _, stderr = pipe_exec_logged(
        f"{terraform_bin} providers lock{cache_flag} "
        f"-fs-mirror={mirror_dir} -platform={opsys}_{arch}",
        label="terraform providers lock",
        cwd=definition_path,
        env=env,
        stream_output=False,
        success_level=log.LogLevel.DEBUG,
        extra={"definition": name, "terraform_action": "providers lock"},
        message=f"terraform providers lock output for {name}",
        debug_when_not_streaming=True,
    )
    if return_code != 0:
        raise TFWorkerException(
            f"could not lock providers for definition {name}; every provider it uses "
            "must be pinned under providers in the config, at a version its "
            f"constraints allow: {strip_ansi((stderr or b'').decode(errors='replace'))}"
        )


def fill_plugin_cache(
    providers: ProvidersCollection,
    terraform_bin: str,
    working_dir: str,
    mirror_dir: str,
    env: Dict[str, str],
) -> None:
    """
    Install every pinned provider into the plugin cache with one terraform init.

    Terraform does not support concurrent writes to TF_PLUGIN_CACHE_DIR. Once
    each pinned provider is in it, the definitions' inits, which run in
    parallel, only read the cache and link to it.

    The init runs without TF_PLUGIN_CACHE_MAY_BREAK_DEPENDENCY_LOCK_FILE and
    without a lock file, so Terraform cannot verify an existing cache entry and
    installs each provider from the pinned mirror again, replacing a stale or
    damaged copy. The definitions' lock files are then hashed from cache entries
    that match the pinned packages.

    Args:
        providers (ProvidersCollection): The configured providers.
        terraform_bin (str): The path to the terraform binary.
        working_dir (str): The working directory, for the temporary configuration.
        mirror_dir (str): A mirror holding only the pinned providers.
        env (Dict[str, str]): The environment for terraform, with TF_PLUGIN_CACHE_DIR set.

    Raises:
        TFWorkerException: If terraform init fails, or its configuration cannot
            be written.
    """
    fill_env = {
        k: v
        for k, v in env.items()
        if k != "TF_PLUGIN_CACHE_MAY_BREAK_DEPENDENCY_LOCK_FILE"
    }
    try:
        return_code, stderr = _run_fill_init(
            providers, terraform_bin, working_dir, mirror_dir, fill_env
        )
    except OSError as e:
        raise TFWorkerException(f"could not fill the plugin cache: {e}") from e
    if return_code != 0:
        raise TFWorkerException(
            f"could not fill the plugin cache: {strip_ansi((stderr or b'').decode(errors='replace'))}"
        )


def _run_fill_init(
    providers: ProvidersCollection,
    terraform_bin: str,
    working_dir: str,
    mirror_dir: str,
    env: Dict[str, str],
) -> Tuple[int, bytes]:
    with TemporaryDirectory(dir=working_dir) as config_dir:
        pathlib.Path(config_dir, "terraform.tf").write_text(
            f"terraform {{\n{providers.required_hcl()}\n}}\n"
        )
        return_code, _, stderr = pipe_exec_logged(
            f"{terraform_bin} init -input=false -backend=false -plugin-dir={mirror_dir}",
            label="terraform init",
            cwd=config_dir,
            env=env,
            stream_output=False,
            success_level=log.LogLevel.DEBUG,
            extra={"plugin_cache_dir": env.get("TF_PLUGIN_CACHE_DIR")},
            message="terraform init output for the plugin cache",
            debug_when_not_streaming=True,
        )
    return return_code, stderr


@lru_cache
def get_provider_gid_from_source(source: str) -> ProviderGID:
    """
    Get the source address from the source string.

    See https://developer.hashicorp.com/terraform/language/providers/requirements#source-addresses
    for details.

    Args:
        source (str): The source string.

    Returns:
        ProviderGID: A named tuple containing hostname, namespace, and type.

    Raises:
        ValueError: If the source string is invalid.
    """
    if source is None or len(source) == 0:
        raise ValueError(
            f"Invalid source string, must contain between 1 and 3 parts: {source}"
        )
    parts = source.split("/")
    if len(parts) > 3 or len(parts) < 1:
        raise ValueError(
            f"Invalid source string, must contain between 1 and 3 parts: {source}"
        )

    # Assign parts with defaults for hostname and namespace
    ptype = parts[-1]
    namespace = parts[-2] if len(parts) > 1 else TF_PROVIDER_DEFAULT_NAMESPACE
    hostname = parts[-3] if len(parts) > 2 else TF_PROVIDER_DEFAULT_HOSTNAME

    return ProviderGID(hostname=hostname, namespace=namespace, type=ptype)


# @lru_cache
def find_required_providers(
    search_dir: str,
) -> Union[None, Dict[str, List[Dict[str, str]]]]:
    """
    Find all the required providers in the search directory.

    Args:
        search_dir (str): The directory to search.

    Returns:
        Dict[str, [Dict[str, str]]]: A dictionary of required providers, with the provider name
        as the key and the provider details as the value.
    """
    required_providers = tfhelpers._find_required_providers(search_dir)
    if len(required_providers) == 0:
        return None
    return required_providers


@lru_cache
def quote_index_brackets(resource: str) -> str:
    return re.sub(r'\[([^\[\]"]+)\]', r'["\1"]', resource)
