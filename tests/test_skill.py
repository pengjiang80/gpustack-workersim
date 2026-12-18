"""The agent skill must keep working across releases without edits."""

import importlib.util
import re
from pathlib import Path

from scripts.release_metadata import release_metadata

SKILL = Path(__file__).resolve().parents[1] / "skills" / "gpustack-workersim"
spec = importlib.util.spec_from_file_location(
    "workersim_helper", SKILL / "scripts" / "workersim_helper.py"
)
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


def test_skill_text_names_no_versions():
    # Versions come from published tags and the image at run time, not from SKILL.md.
    text = (SKILL / "SKILL.md").read_text()
    assert not re.findall(r"\bv?\d+\.\d+\.\d+\b", text)


def test_helper_understands_the_published_tags():
    data = release_metadata()
    names = [
        line.split(":", 1)[1] for key in ("tags", "native_tags") for line in data[key].splitlines()
    ]
    rows = helper.parse_tags(names)
    assert {(r["mode"], r["workersim"], r["gpustack"]) for r in rows} == {
        ("protocol", data["version"], data["target_version"]),
        ("native", data["version"], data["target_version"]),
    }
    for row in rows:
        assert helper.source_tag(f"gpustack/workersim:{row['tag']}") == data["release_tag"]
        assert helper.pick(rows, "v" + data["target_version"], row["mode"])["image"] == row


def test_pick_prefers_exact_newest_build_and_never_guesses():
    rows = helper.parse_tags(
        [
            "0.1.6-native-gpustack2.3.1",
            "0.1.7-native-gpustack2.3.1",
            "0.2.0-native-gpustack2.4.0",
            "0.2.1-native-gpustack2.4.0",
            "0.2.0-gpustack2.4.0",
            "0.2.2-native-gpustack2.5.0rc1",
            "latest",
            "0.1.7-native",
        ]
    )
    assert helper.pick(rows, "2.3.1", "native")["image"]["tag"] == "0.1.7-native-gpustack2.3.1"
    missing = helper.pick(rows, "2.4.1", "native")
    assert missing["match"] == "none"
    assert missing["nearest_older"]["tag"] == "0.2.1-native-gpustack2.4.0"
    assert missing["nearest_newer"]["tag"] == "0.2.2-native-gpustack2.5.0rc1"
    assert helper.pick(rows, "2.3.1", "protocol")["match"] == "none"
    assert helper.vkey("2.5.0rc1") < helper.vkey("2.5.0") < helper.vkey("2.5.1")
