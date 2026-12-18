import pytest

from scripts.release_metadata import release_metadata


def test_release_separates_product_and_protocol_versions():
    data = release_metadata()
    assert data["version"] == "0.1.6"
    assert data["release_tag"] == "v0.1.6-gpustack2.3.1"
    assert data["tags"].splitlines() == [
        "gpustack/workersim:0.1.6",
        "gpustack/workersim:0.1.6-gpustack2.3.1",
    ]
    assert data["native_tags"].splitlines() == [
        "gpustack/workersim:0.1.6-native",
        "gpustack/workersim:0.1.6-native-gpustack2.3.1",
    ]
    release_metadata("gpustack/workersim", event="push", ref=data["release_tag"])
    with pytest.raises(ValueError, match="Expected release tag"):
        release_metadata("gpustack/workersim", event="push", ref="v0.1.6")
    latest = release_metadata("gpustack/workersim", update_latest=True)
    assert latest["tags"].endswith(":latest")
    assert "latest" not in latest["native_tags"]


def test_image_override_remains_available_for_forks():
    assert release_metadata("example/workersim")["tags"].splitlines() == [
        "example/workersim:0.1.6", "example/workersim:0.1.6-gpustack2.3.1",
    ]
