"""scripts/changelog_section.py."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts" / "changelog_section.py"
spec = importlib.util.spec_from_file_location("changelog_section", SCRIPT)
changelog = importlib.util.module_from_spec(spec)
spec.loader.exec_module(changelog)

TEXT = """# Unreleased

## Features
- New thing (#2).

# 2.1.0 (2026-12-07)

## Bug fixes
- Fixed thing (#1).

## Features
- Old thing.

# 2.0.0 (2026-12-03)
- First.

# Changes 0.12.0 -> 0.13.0 (2024-06...)
- Ancient.
"""


def test_final_release_gets_its_section():
    assert changelog.section_for(TEXT, "2.1.0") == (
        "## Bug fixes\n- Fixed thing (#1).\n\n## Features\n- Old thing."
    )
    assert changelog.section_for(TEXT, "2.0.0") == "- First."


def test_final_release_without_a_section_fails():
    with pytest.raises(LookupError, match="2.2.0"):
        changelog.section_for(TEXT, "2.2.0")


@pytest.mark.parametrize("heading", ["# 2.0.0", "# 2.0.0 (TBD)"])
def test_final_release_needs_a_dated_heading(heading):
    text = TEXT.replace("# 2.0.0 (2026-12-03)", heading)
    with pytest.raises(LookupError, match="2.0.0"):
        changelog.section_for(text, "2.0.0")
    assert changelog.section_for(text, "2.1.0").endswith("- Old thing.")


def test_final_release_with_an_empty_section_fails():
    text = TEXT.replace("- First.\n", "")
    with pytest.raises(LookupError, match="2.0.0"):
        changelog.section_for(text, "2.0.0")


def test_prerelease_gets_unreleased():
    assert changelog.section_for(TEXT, "2.2.0-rc.1") == "## Features\n- New thing (#2)."


def test_prerelease_after_the_release_pr_gets_its_version():
    text = TEXT.replace(
        "# Unreleased\n\n## Features\n- New thing (#2).\n", "# Unreleased\n"
    )
    assert changelog.section_for(text, "2.1.0-rc.2").startswith("## Bug fixes")
    assert changelog.section_for(text, "0.0.0-alpha.7") == ""


def test_main(tmp_path, capsys):
    path = tmp_path / "CHANGELOG.md"
    path.write_text(TEXT)
    assert changelog.main(["x", str(path), "2.0.0"]) == 0
    assert capsys.readouterr().out == "- First.\n"
    assert changelog.main(["x", str(path), "9.9.9"]) == 1
    assert "::error::" in capsys.readouterr().err
    assert changelog.main(["x", str(path)]) == 2
    (tmp_path / "empty.md").write_text("# Unreleased\n")
    assert changelog.main(["x", str(tmp_path / "empty.md"), "1.0.0-rc.1"]) == 0
    assert capsys.readouterr().out == ""


def test_fenced_lines_are_not_headings():
    text = "# 3.0.0 (2026-12-14)\n- Run:\n  ```sh\n  # a comment\n  worker\n  ```\n- After.\n"
    assert changelog.section_for(text, "3.0.0").endswith("- After.")
