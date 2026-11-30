"""Optional coverage configuration stays opt-in (RM03; RM16; docs/TESTING.md).

Coverage is a diagnostic: it must not enter the default execution budget, a CI
gate or the runtime dependencies.
"""

import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

REPO = Path(__file__).resolve().parent.parent
PYPROJECT = REPO / "pyproject.toml"

COVERAGE_EXTRA = "coverage"
COVERAGE_TOOL = canonicalize_name("pytest-cov")
COVERAGE_PACKAGES = {canonicalize_name("coverage"), COVERAGE_TOOL}


def _project():
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))


def _requirement_name(requirement):
    return canonicalize_name(Requirement(requirement).name)


def test_coverage_tool_is_an_optional_extra_not_a_dev_dependency():
    extras = _project()["project"]["optional-dependencies"]
    assert any(
        _requirement_name(requirement) == COVERAGE_TOOL for requirement in extras[COVERAGE_EXTRA]
    )
    assert not any(
        _requirement_name(requirement) in COVERAGE_PACKAGES for requirement in extras["dev"]
    )


def test_coverage_tools_are_not_runtime_dependencies():
    dependencies = _project()["project"]["dependencies"]
    assert not any(
        _requirement_name(requirement) in COVERAGE_PACKAGES for requirement in dependencies
    )


def test_coverage_run_configuration_collects_branch_coverage_for_the_package():
    run = _project()["tool"]["coverage"]["run"]
    assert run["source"] == ["src/relaymind"]
    assert run["branch"] is True
    assert run["relative_files"] is True


def test_coverage_report_configuration_is_diagnostic_not_a_gate():
    coverage = _project()["tool"]["coverage"]
    report = coverage["report"]
    assert report["show_missing"] is True
    assert report.get("fail_under", 0) == 0
    assert coverage["html"]["directory"] == "coverage-html"


def test_default_pytest_options_do_not_enable_coverage():
    addopts = _project()["tool"]["pytest"]["ini_options"]["addopts"]
    assert "--cov" not in addopts
