from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
import build_wheels  # noqa: E402

from tackbox import engines, store  # noqa: E402


@pytest.mark.parametrize("tools,refusal", [
    ({"opengrep": {"version": "2.2.0", "source_url": "u", "bin_name": "opengrep"}},
     "the opengrep pin lacks archive_sha256"),
    ({"wheel_plat": "manylinux_2_28_x86_64"}, "the wheel_plat pin is not an object"),
])
def test_a_malformed_pin_fails_the_build_before_it_starts(tools, refusal):
    with pytest.raises(store.EnginesStoreError, match=refusal):
        store.platform_tools("linux-x86_64", {"wheel_plat": "manylinux_2_28_x86_64", "tools": tools})


@pytest.mark.parametrize("platform,refusal", [
    ({"wheel_plat": "win_amd64", "tools": []}, "the windows-x86_64 platform's tools are not an object"),
    ({"wheel_plat": "win_amd64"}, "the windows-x86_64 platform's tools are not an object"),
    ("win_amd64", "the windows-x86_64 platform is not an object"),
])
def test_a_malformed_platform_is_refused_by_name(platform, refusal):
    with pytest.raises(store.EnginesStoreError, match=refusal):
        store.platform_tools("windows-x86_64", platform)


@pytest.mark.parametrize("key", sorted(build_wheels.load_manifest()["platforms"]))
def test_every_platform_pins_complete_engines_and_a_supported_node(key):
    tools = store.platform_tools(key, build_wheels.load_manifest()["platforms"][key])
    assert {"opengrep", "jscpd"} <= set(tools)
    # Android has no nodejs.org build: its wheel requires a system Node.js.
    if key == "android-aarch64":
        assert "node" not in tools and tools["ast-grep"]["version"] == engines.AST_GREP_VERSION
    else:
        assert engines.node_fits(tools["node"]["version"])
        assert "ast-grep" not in tools
