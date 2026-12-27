"""The skill, the plugin and the package are released together, so they have to agree."""
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

from blast_radius import __version__

ROOT = Path(__file__).parent.parent
SKILL = ROOT / "skills" / "check-release"
ICON = ".claude-plugin/icon.png"  # the only file that is not text
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]


def test_versions_agree():
    text = (SKILL / "SKILL.md").read_text()
    assert json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text())["version"] == VERSION
    assert f'version: "{VERSION}"' in text
    assert __version__ == VERSION
    pins = re.findall(r"blast-radius@v([0-9][0-9a-z.]*[0-9a-z])", (ROOT / "README.md").read_text())
    assert pins and set(pins) == {VERSION}
    assert f"## {VERSION}" in (ROOT / "CHANGELOG.md").read_text()


def test_documented_example_is_the_one_that_works():
    example = json.loads((ROOT / "examples" / "flask-login-werkzeug.json").read_text())
    for page in (ROOT / "README.md", SKILL / "references" / "helper.md"):
        blocks = re.findall(r"```json\n(\{.*?)```", page.read_text(), re.DOTALL)
        assert json.loads(blocks[0]) == example, page.name


def test_local_links_work():
    for page in [*ROOT.glob("*.md"), *SKILL.rglob("*.md")]:
        for link in re.findall(r"\]\(([^)#]+)[^)]*\)", page.read_text()):
            assert "://" in link or (page.parent / link).exists(), f"{page.name}: {link}"


def published():
    """Every file that people get, or would get if it were committed now."""
    names = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "-z"], cwd=ROOT,
                           capture_output=True, check=True, text=True).stdout.split("\0")
    return [name for name in names if name and (ROOT / name).exists()]


def test_plugin_adds_only_the_skill():
    """Claude Code runs or loads these by itself, so adding one must be a decision and not an accident."""
    manifest = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text())
    assert set(manifest) <= {"name", "displayName", "version", "description", "author", "homepage",
                             "repository", "license", "keywords",
                             "documentationUrl", "supportUrl", "privacyPolicyUrl"}
    (entry,) = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text())["plugins"]
    assert set(entry) == {"name", "source", "description"} and entry["source"] == "./"
    assert {name.split("/")[0] for name in published()} <= {
        ".claude-plugin", ".github", ".gitignore", "CHANGELOG.md", "LICENSE", "PRIVACY.md", "README.md",
        "SECURITY.md", "benchmark", "examples", "pyproject.toml", "scripts", "skills", "src", "tests"}
    assert [name for name in published() if name.startswith("skills/")] == [
        "skills/check-release/SKILL.md", "skills/check-release/references/helper.md"]


def test_skill_asks_for_no_permission_and_runs_nothing_when_loaded():
    text = (SKILL / "SKILL.md").read_text()
    keys = re.findall(r"^([\w-]+):", text.split("---")[1], re.MULTILINE)
    assert set(keys) == {"name", "description", "license", "compatibility", "metadata"}
    # A "!" before a backtick or a code block makes Claude Code run what follows.
    assert not re.search(r"!\s*`", text)


def test_nothing_is_hidden_in_the_text():
    """Invisible or look-alike characters could show a reviewer one thing and Claude another."""
    for name in published():
        assert not (ROOT / name).is_symlink(), name
        if name == ICON:
            continue
        data = (ROOT / name).read_bytes()
        assert all(byte == 10 or 32 <= byte < 127 for byte in data), name


def test_workflow_actions_are_pinned():
    for path in (ROOT / ".github" / "workflows").iterdir():
        text = path.read_text()
        assert all(re.fullmatch(r"[\w/-]+@[0-9a-f]{40}", used) for used in re.findall(r"uses: (\S+)", text))
        assert "pull_request_target" not in text and "secrets." not in text


def test_helper_runs_from_the_plugin_and_ignores_the_current_folder(tmp_path):
    (tmp_path / "json.py").write_text("raise SystemExit('ran a file from the current folder')")
    done = subprocess.run([ROOT / "scripts" / "blast-radius", "--version"], cwd=tmp_path, text=True,
                          capture_output=True, env={**os.environ, "PYTHONPATH": str(tmp_path)})
    assert done.stdout.strip() == VERSION, done.stderr
