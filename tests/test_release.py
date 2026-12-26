"""The skill, the plugin and the package are released together, so they have to agree."""
import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).parent.parent
SKILL = ROOT / "skills" / "check-release"
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]


def test_versions_agree():
    text = (SKILL / "SKILL.md").read_text()
    assert json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text())["version"] == VERSION
    assert f'version: "{VERSION}"' in text
    for page in (text, (ROOT / "README.md").read_text()):
        pins = re.findall(r"blast-radius(?:@|/blob/)v([0-9][0-9a-z.]*[0-9a-z])", page)
        assert pins and set(pins) == {VERSION}
    assert f"## {VERSION}" in (ROOT / "CHANGELOG.md").read_text()


def test_local_links_work():
    for page in [*ROOT.glob("*.md"), *SKILL.rglob("*.md")]:
        for link in re.findall(r"\]\(([^)#]+)[^)]*\)", page.read_text()):
            assert "://" in link or (page.parent / link).exists(), f"{page.name}: {link}"
