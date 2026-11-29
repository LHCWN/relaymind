"""The OpenClaw starter launch file starts as it is (RM26, RM45; sections 7.7 and 14.1)."""

import dataclasses
import tomllib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from relaymind.launcher import build_app, load_config

ROOT = Path(__file__).resolve().parent.parent
STARTER = ROOT / "relaymind.openclaw.example.toml"
GUIDES = ["README.md", "docs/guidance.md", "docs/guidance.zh-CN.md"]
BODY = dict(
    schema_version=1,
    task_text="merge these pdf files",
    assets=[
        dict(name="pdf-merge", kind="skill", description="Merge pdf documents"),
        dict(name="weather", kind="skill", description="Read the weather forecast"),
    ],
)


@pytest.fixture
def starter(monkeypatch):
    """The starter file, loaded from the repository root as its first line says."""
    monkeypatch.chdir(ROOT)
    return load_config(STARTER)


def test_the_starter_file_needs_no_local_model(starter):
    """RM26, section 14.1: no [local_model] table, so no artifact and no runtime to install."""
    assert starter.manifest is None and starter.artifact is None
    assert starter.external is not None


def test_the_starter_file_turns_guidance_on_without_a_model_stage(starter):
    """RM45, section 7.7: guidance is on and neither stage names a model."""
    assert starter.guidance.enabled
    assert (starter.guidance.keywords, starter.guidance.picker) == ("none", "none")
    assert starter.guidance.primary == "builtin"


def test_the_starter_file_holds_no_credential():
    """Section 14.1: a launch file names a variable and never holds a key."""
    tables = tomllib.loads(STARTER.read_text("utf-8"))
    assert set(tables["external_model"]) == {"base_url", "model", "context_limit", "api_key_env"}
    assert tables["external_model"]["base_url"] == "https://api.example.com/v1"


def test_a_gateway_from_the_starter_file_answers_guidance_with_no_key(
    starter, tmp_path, monkeypatch
):
    """RM45, AC38: with the placeholder model and no credential, word match still answers."""
    monkeypatch.delenv(starter.external.api_key_env, raising=False)
    config = dataclasses.replace(
        starter, store_path=tmp_path / "relaymind.sqlite3", sandbox_dir=tmp_path / "sandbox"
    )
    launched = build_app(config)
    token = launched.app.state.application_token
    with TestClient(launched.app) as http:
        answer = http.post(
            "/relay/v1/guidance", json=BODY, headers={"Authorization": f"Bearer {token}"}
        )
    assert answer.status_code == 200
    result = answer.json()
    assert result["picks"] == [dict(name="pdf-merge", kind="skill")]
    assert result["chosen_by"] == "word_match" and result["degraded"] is False
    assert [stage["stage"] for stage in result["stages"]] == ["word_match"]


@pytest.mark.parametrize("guide", GUIDES)
def test_the_guides_name_the_starter_file(guide):
    assert STARTER.name in (ROOT / guide).read_text("utf-8")
