"""The README stays a working first page (RM16; docs/TESTING.md)."""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
README = (REPO / "README.md").read_text("utf-8")
PICTURE = "docs/images/architecture.svg"


def section(title: str) -> str:
    (found,) = [part for part in README.split("\n## ") if part.startswith(title + "\n")]
    return found


def test_the_readme_shows_the_architecture_picture():
    pictures = re.findall(r"!\[[^\]]*\]\(([^)\s]+)\)", README)
    assert PICTURE in pictures
    svg = (REPO / PICTURE).read_text("utf-8")
    assert "<svg" in svg and "<title" in svg and "<desc" in svg
    # The picture carries its own background, a filled shape over the whole canvas, so it reads
    # the same on a light and a dark page.
    assert re.search(r'<rect x="0" y="0"[^>]*\bfill="#[0-9a-fA-F]{3,8}"', svg)
    for name in ("OpenClaw", "RelayMind gateway", "magpie-picker", "Local model", "External model"):
        assert name in svg, name


def test_the_install_steps_are_the_documented_commands_in_order():
    """RM45, section 14.1: the starter file, the gateway, then the one host command."""
    install = section("Install")
    commands = [
        "pip install -e .",
        "cp relaymind.openclaw.example.toml relaymind.toml",
        "relaymind serve --config relaymind.toml",
        "relaymind openclaw guidance",
        "RELAYMIND_APP_TOKEN",
        "openclaw config unset skills.limits.maxSkillsInPrompt",
    ]
    places = [install.index(command) for command in commands]
    assert places == sorted(places)
    assert (REPO / "relaymind.openclaw.example.toml").is_file()


def test_the_readme_says_what_a_better_selector_adds_and_names_its_source():
    better = section("Better selection with magpie-picker")
    assert "https://github.com/LHCWN/magpie-picker" in better
    assert "docs/EVIDENCE.md#" in better  # the word-match numbers come from a recorded run
    assert "docs/guidance.md#connect-your-own-algorithm" in better
    assert "`[guidance]`" in better


def test_the_gateway_reference_moved_whole_and_old_anchors_still_land():
    gateway = (REPO / "docs/gateway.md").read_text("utf-8")
    headings = re.findall(r"^#{2,3} (.+)$", gateway, re.M)
    assert headings == [
        "Configure",
        "Without a local model",
        "Loopback HTTP selector",
        "Start",
        "Use",
    ]
    for anchor in ("start", "use", "loopback-http-selector", "without-a-local-model"):
        assert f'<a id="{anchor}"></a>' in README, anchor
    for title in ("Install", "Configure", "Supported OpenClaw releases", "Scope and evidence"):
        section(title)
    assert "docs/gateway.md" in section("Configure")


def test_the_readme_says_how_to_use_the_gateway_without_openclaw():
    """RM19, RM34, RM45: the gateway's three interfaces are plain HTTP and need no OpenClaw."""
    import json

    from relaymind.guidance import parse_guidance_request, validate_guidance_result

    beyond = section("Use it without OpenClaw")
    for needed in (
        "/relay/v1/guidance",
        "/relay/v1/guidance/feedback",
        "/relay/v1/recommendations",
        "http://127.0.0.1:8080/v1",
        "docs/gateway.md",
        "docs/asset-selection.md",
        "src/relaymind/guidance/schemas/guidance_request.v1.json",
        "src/relaymind/guidance/schemas/guidance_result.v1.json",
        "integrations/openclaw/guidance-plugin/index.js",
    ):
        assert needed in beyond, needed
    request, answer = (
        json.loads(block) for block in re.findall(r"```json\n(.*?)```", beyond, re.S)
    )
    parse_guidance_request(request)
    validate_guidance_result(answer)
    # The opening still says where the focus is, and points here.
    opening = README.split("\n## ")[0]
    assert "OpenClaw" in opening and "(#use-it-without-openclaw)" in opening
