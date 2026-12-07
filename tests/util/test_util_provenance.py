import json
import subprocess

import pytest

from tfworker.util import provenance
from tfworker.util.provenance import module_sources, repository_state


def git(cwd, *args):
    subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
            "HOME": str(cwd),
            "PATH": "/usr/bin:/bin:/usr/local/bin",
        },
    )


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    (path / "worker.yaml").write_text("definitions: {}\n")
    git(path, "add", ".")
    git(path, "commit", "-q", "-m", "one")
    return path


class TestRepositoryState:
    def test_not_a_repo(self, tmp_path):
        assert repository_state(tmp_path) is None

    def test_clean_checkout(self, repo):
        state = repository_state(repo)
        assert len(state.sha) == 40
        assert state.branch == "main"
        assert state.dirty is False
        assert set(state.model_dump()) == {"sha", "branch", "dirty"}

    def test_temp_branch_with_changes(self, repo):
        git(repo, "checkout", "-q", "-b", "temp")
        (repo / "worker.yaml").write_text("dirty: true\n")
        state = repository_state(repo)
        assert state.branch == "temp"
        assert state.dirty is True

    def test_untracked_files_are_dirty(self, repo):
        (repo / "new.tf").write_text("")
        assert repository_state(repo).dirty is True

    def test_detached_head(self, repo):
        git(repo, "checkout", "-q", "--detach")
        assert repository_state(repo).branch is None

    def test_git_missing(self, tmp_path, mocker):
        mocker.patch("subprocess.run", side_effect=FileNotFoundError("git"))
        assert repository_state(tmp_path) is None


def write_manifest(target, modules):
    path = target / ".terraform" / "modules"
    path.mkdir(parents=True)
    (path / "modules.json").write_text(json.dumps({"Modules": modules}))


class TestModuleSources:
    def test_no_manifest(self, tmp_path):
        assert module_sources(tmp_path) == []

    def test_classifies_sources(self, tmp_path, repo):
        target = tmp_path / "def"
        clone = target / ".terraform" / "modules" / "app"
        write_manifest(
            target,
            [
                {"Key": "", "Source": "", "Dir": "."},
                {
                    "Key": "app",
                    "Source": "git::https://example.com/mods.git//app?ref=v1.2.0",
                    "Dir": ".terraform/modules/app",
                },
                {
                    "Key": "app.child",
                    "Source": "./child",
                    "Dir": ".terraform/modules/app/child",
                },
                {"Key": "inner", "Source": "./modules/inner", "Dir": "modules/inner"},
                {
                    "Key": "mounted",
                    "Source": "/terraform-modules/net",
                    "Dir": "/terraform-modules/net",
                },
                {
                    "Key": "mounted.sub",
                    "Source": "./sub",
                    "Dir": "/terraform-modules/net/sub",
                },
                {
                    "Key": "vpc",
                    "Source": "registry.terraform.io/terraform-aws-modules/vpc/aws",
                    "Version": "5.1.0",
                    "Dir": ".terraform/modules/vpc",
                },
                {
                    "Key": "zip",
                    "Source": "s3::https://b/x.zip",
                    "Dir": ".terraform/modules/zip",
                },
                {
                    "Key": "nogit",
                    "Source": "git@example.com:o/r.git",
                    "Dir": ".terraform/modules/nogit",
                },
            ],
        )
        clone.mkdir(parents=True)
        git(clone, "init", "-q")
        git(clone, "commit", "-q", "--allow-empty", "-m", "m")
        found = {m.key: m for m in module_sources(target)}
        assert found["app"].kind == "git"
        assert found["app"].ref == "v1.2.0"
        assert len(found["app"].sha) == 40
        assert found["app.child"].kind == "git"
        assert found["app.child"].sha == found["app"].sha
        assert found["inner"].kind == "bundled"
        assert found["mounted"].kind == "local"
        assert found["mounted.sub"].kind == "local"
        assert found["vpc"].kind == "registry"
        assert found["vpc"].ref == "5.1.0"
        assert found["zip"].kind == "other"
        assert found["nogit"].kind == "git"
        assert found["nogit"].sha is None
        assert "" not in found

    def test_git_subdirectory_source_uses_clone_root(self, tmp_path):
        target = tmp_path / "def"
        write_manifest(
            target,
            [
                {
                    "Key": "net",
                    "Source": "git::https://example.com/mods.git//modules/net?ref=v2",
                    "Dir": ".terraform/modules/net/modules/net",
                },
                {
                    "Key": "iam",
                    "Source": "terraform-aws-modules/iam/aws//modules/iam-user",
                    "Version": "5.0.0",
                    "Dir": ".terraform/modules/iam/modules/iam-user",
                },
            ],
        )
        clone = target / ".terraform" / "modules" / "net"
        (clone / "modules" / "net").mkdir(parents=True)
        git(clone, "init", "-q")
        git(clone, "commit", "-q", "--allow-empty", "-m", "m")
        found = {m.key: m for m in module_sources(target)}
        assert len(found["net"].sha) == 40
        assert found["net"].ref == "v2"
        assert found["iam"].kind == "registry"
        assert found["iam"].ref == "5.0.0"

    def test_git_module_without_clone_has_no_sha(self, tmp_path, repo):
        """Never report the sha of a checkout that encloses the definition."""
        target = repo / "def"
        write_manifest(
            target,
            [
                {
                    "Key": "m",
                    "Source": "git::https://x/m.git",
                    "Dir": ".terraform/modules/m",
                }
            ],
        )
        (target / ".terraform" / "modules" / "m").mkdir()
        assert module_sources(target)[0].sha is None

    def test_unreadable_manifest(self, tmp_path):
        path = tmp_path / ".terraform" / "modules"
        path.mkdir(parents=True)
        (path / "modules.json").write_text("{")
        assert module_sources(tmp_path) == []

    @pytest.mark.parametrize(
        "source,kind",
        [
            ("github.com/o/r", "git"),
            ("hashicorp/consul/aws", "registry"),
            ("..", "local"),
            ("https://example.com/m.zip", "other"),
        ],
    )
    def test_classify(self, source, kind):
        assert provenance._classify(source) == kind


def test_generated_run_id_is_shared_across_threads(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    monkeypatch.setattr(provenance, "_generated_run_id", None)
    state = SimpleNamespace(root_options=SimpleNamespace(run_id=None))
    with ThreadPoolExecutor(8) as pool:
        ids = set(pool.map(lambda _: provenance.current_run_id(state)[0], range(32)))
    assert len(ids) == 1


class TestRunProvenance:
    def _app_state(self, reporting):
        from types import SimpleNamespace

        return SimpleNamespace(
            root_options=SimpleNamespace(run_label=None, config_file=None),
            loaded_config=SimpleNamespace(reporting=reporting),
            terraform_options=SimpleNamespace(plan_file_path=None),
        )

    def test_metadata_from_reporting(self):
        from tfworker.custom_types.config_file import ReportingOptions

        reporting = ReportingOptions(metadata={"pipeline": "4821", "flag": True})
        result = provenance.run_provenance(self._app_state(reporting))
        assert result.metadata == {"pipeline": "4821", "flag": True}

    def test_no_reporting_no_metadata(self):
        assert provenance.run_provenance(self._app_state(None)).metadata == {}
