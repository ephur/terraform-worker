import json
from os import environ
from pathlib import Path
from typing import TYPE_CHECKING, Dict, List, Union

import jinja2

import tfworker.util.log as log
from tfworker.constants import (
    LEGACY_WORKER_TFVARS_FILENAME,
    PINNED_PROVIDERS_DIRNAME,
    RESERVED_FILES,
    WORKER_LOCALS_FILENAME,
    WORKER_TF_FILENAME,
    WORKER_TFVARS_FILENAME,
)
from tfworker.copier import Copier, CopyFactory
from tfworker.copier.module_mirror import mirror_env
from tfworker.exceptions import ReservedFileError, TFWorkerException
from tfworker.util.system import pipe_exec_logged, strip_ansi
from tfworker.util.terraform import lock_providers, version_at_least

if TYPE_CHECKING:
    from tfworker.app_state import AppState  # pragma: no cover  # noqa: F401
    from tfworker.definitions import Definition  # pragma: no cover  # noqa: F401


TERRAFORM_TPL = """\
terraform {{
{0}
{1}
}}

"""


class DefinitionPrepare:
    """
    TerraformPrepare is a class that prepares a definition to be ready for terraform init
    """

    def __init__(self, app_state: "AppState"):
        self._app_state: "AppState" = app_state

    def copy_files(self, name: str) -> None:
        """
        Prepare is an orchestration function that prepares a definition to be ready for terraform init
        """
        definition = self._app_state.definitions[name]

        log.trace(
            f"fetching copier for definition {name} with path {definition.path} and repo_path {self._app_state.root_options.repository_path}"
        )
        try:
            c = get_coppier(
                definition.path, self._app_state.root_options.repository_path
            )
        except NotImplementedError as e:
            raise TFWorkerException(
                f"could not handle source path {definition.path} for definition {name}, either file does not exist or could not handle remote URI"
            ) from e

        log.trace(
            f"putting definition {name} in {definition.get_target_path(self._app_state.working_dir)} with copier {c.__class__.__name__}"
        )
        try:
            copy(
                copier=c,
                destination=definition.get_target_path(self._app_state.working_dir),
                options=definition.remote_path_options.model_dump(),
            )
        except (FileNotFoundError, ReservedFileError) as e:
            raise TFWorkerException(e) from e

    def render_templates(self, name: str) -> None:
        """render all the .tf.j2 files in a path, and rename them to .tf"""
        definition = self._app_state.definitions[name]
        template_path = definition.get_target_path(self._app_state.working_dir)
        jinja_env = get_jinja_env(
            template_path=template_path, jinja_globals=self._get_template_vars(name)
        )
        for template_file in jinja_env.list_templates(filter_func=filter_templates):
            write_template_file(
                jinja_env=jinja_env,
                template_path=template_path,
                template_file=template_file,
            )

    def create_local_vars(self, name: str) -> None:
        """Create local vars from remote data sources"""
        definition = self._app_state.definitions[name]
        log.trace(f"creating local vars for definition {name}")
        with open(
            f"{definition.get_target_path(self._app_state.working_dir)}/{WORKER_LOCALS_FILENAME}",
            "w+",
        ) as tflocals:
            tflocals.write("locals {\n")
            for k, v in definition.get_remote_vars(
                global_vars=self._app_state.loaded_config.global_vars.remote_vars
            ).items():
                # Generate Terraform HCL for the value (handles str/dict/list)
                tf_value = self._generate_tf_value(v, indent=1)
                tflocals.write(f"  {k} = {tf_value}\n")
            tflocals.write("}\n\n")

    def _generate_tf_value(self, value: Union[str, Dict, list], indent: int = 0) -> str:
        """
        Recursively generate Terraform HCL for a remote_vars value.

        Args:
            value: The remote_vars value (string ref, dict, or list)
            indent: Current indentation level

        Returns:
            Terraform HCL string

        Raises:
            ValueError: If the value type is unsupported
        """
        from tfworker.util.remote_vars import generate_tf_reference

        if isinstance(value, str):
            # Simple string reference: "state.outputs.key"
            return generate_tf_reference(value)

        elif isinstance(value, dict):
            # Dict: {"k1": "state1.outputs", "k2": "state2.outputs.key"}
            if not value:
                return "{}"
            lines = ["{"]
            for key, val in value.items():
                nested_value = self._generate_tf_value(val, indent + 1)
                lines.append(f'{"  " * (indent + 1)}"{key}" = {nested_value}')
            lines.append(f'{"  " * indent}}}')
            return "\n".join(lines)

        elif isinstance(value, list):
            # List: ["state1.outputs", "state2.outputs.key"]
            if not value:
                return "[]"
            lines = ["["]
            for item in value:
                nested_value = self._generate_tf_value(item, indent + 1)
                lines.append(f'{"  " * (indent + 1)}{nested_value},')
            lines.append(f'{"  " * indent}]')
            return "\n".join(lines)

        else:
            raise ValueError(f"Unsupported remote_vars value type: {type(value)}")

    def create_worker_tf(self, name: str) -> None:
        """Create remote data sources, and required providers"""
        log.trace(f"creating remote data sources for definition {name}")
        remotes = self._get_remotes(name)
        provider_content = self._get_provider_content(name)
        self._write_worker_tf(name, remotes, provider_content)

    def create_terraform_vars(self, name: str) -> None:
        """Create the variable definitions"""
        definition = self._app_state.definitions[name]
        log.trace(f"creating terraform vars for definition {name}")
        target = definition.get_target_path(self._app_state.working_dir)
        terraform_vars = definition.get_terraform_vars(
            global_vars=self._app_state.loaded_config.global_vars.terraform_vars
        )

        # a reused working dir may still hold the HCL file from an earlier
        # version; terraform would load both, so remove it
        legacy = Path(target) / LEGACY_WORKER_TFVARS_FILENAME
        if legacy.exists():
            log.debug(f"removing legacy tfvars file {legacy}")
            legacy.unlink()

        with open(f"{target}/{WORKER_TFVARS_FILENAME}", "w") as varfile:
            # values keep their YAML types; anything JSON can't represent
            # (e.g. dates) is written as its string form, as before
            json.dump(terraform_vars, varfile, indent=2, default=str)
            varfile.write("\n")

    def create_terraform_lockfile(self, name: str) -> None:
        """
        Lock the definition's providers to the configured versions

        Runs after download_modules, so terraform sees every module the
        definition loads. prep_providers builds the pinned mirror it reads.
        """
        from tfworker.commands.terraform import terraform_env

        if (
            not self._app_state.providers
            or self._app_state.terraform_options.provider_cache is None
        ):
            log.trace(
                f"no providers or provider cache, skipping lockfile creation for {name}"
            )
            return

        definition = self._app_state.definitions[name]
        log.trace(f"creating terraform lockfile for definition {name}")
        lock_providers(
            terraform_bin=self._app_state.terraform_options.terraform_bin,
            definition_path=str(
                definition.get_target_path(self._app_state.working_dir)
            ),
            mirror_dir=str(
                Path(self._app_state.working_dir) / PINNED_PROVIDERS_DIRNAME
            ),
            env=terraform_env(self._app_state),
            name=name,
            plugin_cache=version_at_least(
                self._app_state.terraform_version
                or self._app_state.terraform_options.terraform_bin,
                1,
                8,
            ),
        )

    def download_modules(self, name: str, stream_output: bool = True) -> None:
        """Download the modules"""
        from tfworker.commands.terraform import TerraformResult, terraform_env

        definition = self._app_state.definitions[name]
        target_path = definition.get_target_path(self._app_state.working_dir)
        env = terraform_env(self._app_state)
        if self._app_state.terraform_options.module_mirror:
            env = mirror_env(str(target_path), env)
        log.trace(f"downloading modules for definition {name}")
        log.debug(
            {
                "message": f"running terraform get for {name}",
                "definition": name,
                "terraform_action": "get",
            }
        )

        result: TerraformResult = TerraformResult(
            *pipe_exec_logged(
                f"{self._app_state.terraform_options.terraform_bin} get",
                label="terraform get",
                cwd=target_path,
                # same binary and environment as init/plan/apply, so module
                # sources that need authenticator credentials resolve the same
                env=env,
                stream_output=stream_output,
                stream_log_level=log.LogLevel.DEBUG,
                success_level=log.LogLevel.DEBUG,
                extra={"definition": name, "terraform_action": "get"},
                message=f"terraform get output for {name}",
                debug_when_not_streaming=True,
            )
        )
        if result.exit_code != 0:
            raise TFWorkerException(
                f"could not download modules for definition {name}: {strip_ansi(result.stderr.decode())}"
            )

    def _get_provider_content(self, name: str) -> str:
        """Get the provider content"""
        definition = self._app_state.definitions[name]
        provider_names = definition.get_used_providers(self._app_state.working_dir)

        if provider_names is not None:
            return ""
        return self._app_state.providers.required_hcl(provider_names)

    def _get_remotes(self, name: str) -> list:
        """Get the remote data sources"""
        from tfworker.util.remote_vars import extract_remote_states

        definition = self._app_state.definitions[name]
        log.trace(f"getting remotes for definition {name}")
        if self._app_state.terraform_options.backend_use_all_remotes:
            log.trace(f"using all remotes for definition {name}")
            remotes = self._app_state.backend.remotes
        else:
            # Extract state names from all remote_vars values (recursive)
            remote_states = set()
            for value in definition.get_remote_vars(
                global_vars=self._app_state.loaded_config.global_vars.remote_vars
            ).values():
                remote_states.update(extract_remote_states(value))
            remotes = list(remote_states)
            log.trace(f"using remotes {remotes} for definition {name}")
        return remotes

    def _write_worker_tf(self, name: str, remotes: list, provider_content: str) -> None:
        """Write the worker.tf file"""
        definition = self._app_state.definitions[name]

        with open(
            f"{definition.get_target_path(self._app_state.working_dir)}/{WORKER_TF_FILENAME}",
            "w+",
        ) as tffile:
            # Write out the provider configurations for each provider
            tffile.write(
                f"{self._app_state.providers.provider_hcl(includes=definition.get_used_providers(self._app_state.working_dir))}\n\n"
            )
            tffile.write(
                TERRAFORM_TPL.format(
                    # the backend configuration
                    f"{self._app_state.backend.hcl(name)}",
                    # the required providers
                    provider_content,
                )
            )
            tffile.write(self._app_state.backend.data_hcl(remotes))

    def _get_template_vars(self, name: str) -> Dict[str, str]:
        """
        Prepares the vars for rendering in a jinja template

        Creates a dictionary of vars from the following sources:
        - definition vars
        - root_command config-vars
        - OS environment vars
        - root_command template-vars

        Args:
            name (str): the name of the definition

        Returns:
            Dict[str, str]: the template vars
        """
        definition: "Definition" = self._app_state.definitions[name]
        template_vars = definition.get_template_vars(
            self._app_state.loaded_config.global_vars.template_vars
        ).copy()

        for item in self._app_state.root_options.config_var:
            k, v = item.split("=", 1)
            template_vars[k] = v

        return {
            "var": template_vars,
            "env": dict(environ),
        }


def get_coppier(
    path: str, root_path: str, conflicts: Union[List[str], None] = None
) -> Copier:
    """
    Returns an appropriate copier for the definition path

    Args:
        path (str): the path to the definition
        root_path (str): the root path of the repository
        conflicts (List[str]): files that must not exist in the source; defaults to RESERVED_FILES

    Returns:
        Copier: the copier to use

    Raises:
        NotImplementedError: if there is no copier to handle the path
    """
    if conflicts is None:
        conflicts = RESERVED_FILES
    copier = CopyFactory.create(path, root_path=root_path, conflicts=conflicts)
    return copier


def copy(
    copier: Copier, destination: str, options: Union[Dict[str, str], None]
) -> None:
    """
    Copy the source to the destination

    Args:
        copier (Copier): the copier to use
        destination (str): the destination to copy to
        options (Dict[str, str]): the options to pass to the copier

    Raises:
        FileNotFoundError: if the source file does not exist
    """
    if options is None:
        options = {}

    try:
        copier.copy(destination=destination, **options)
    except FileNotFoundError:
        raise


def get_jinja_env(
    template_path: str, jinja_globals: Dict[str, str]
) -> jinja2.Environment:
    """
    Get a jinja environment

    Args:
        jinja_globals (Dict[str, str]): the globals to add to the environment

    Returns:
        jinja2.Environment: the jinja environment
    """
    jinja_env = jinja2.Environment(
        undefined=jinja2.StrictUndefined,
        loader=jinja2.FileSystemLoader(template_path),
    )
    jinja_env.globals = jinja_globals
    return jinja_env


def write_template_file(
    jinja_env: jinja2.Environment, template_path: str, template_file: str
) -> None:
    """
    Write a template file to disk

    Args:
        jinja_env (jinja2.Environment): the jinja environment
        template_path (str): the path to the template
        template_file (str): the file to render

    Raises:
        TFWorkerException: if the file already exists, or contains invalid template substitutions
    """
    template_target = f"{template_path}/{'.'.join(template_file.split('.')[:-1])}"

    try:
        with open(template_target, "x") as f:
            try:
                f.writelines(jinja_env.get_template(template_file).generate())
                log.debug(f"rendered {template_file} into {template_target}")
            except (
                jinja2.exceptions.UndefinedError,
                jinja2.exceptions.TemplateSyntaxError,
            ) as e:
                raise TFWorkerException(
                    f"{template_path}/{template_file} could not be rendered: {e}"
                ) from e
    except FileExistsError as e:
        raise TFWorkerException(
            f"{template_target} already exists! Make sure there's not a .tf and .tf.j2 copy of this file"
        ) from e


def filter_templates(filename):
    """a small function to filter the list of files down to only j2 templates"""
    return filename.endswith(".tf.j2")
