from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
import build_wheels  # noqa: E402

from tackbox import engines, store  # noqa: E402


def test_an_incomplete_pin_fails_the_build_before_it_starts():
    manifest = {"platforms": {"linux-x86_64": {
        "wheel_plat": "manylinux_2_28_x86_64",
        "opengrep": {"version": "2.2.0", "source_url": "u", "bin_name": "opengrep"},
    }}}
    with pytest.raises(store.EnginesStoreError, match="the opengrep pin lacks archive_sha256"):
        build_wheels.platform_tools(manifest, "linux-x86_64")


@pytest.mark.parametrize("key", sorted(build_wheels.load_manifest()["platforms"]))
def test_every_platform_pins_complete_engines_and_a_supported_node(key):
    tools = build_wheels.platform_tools(build_wheels.load_manifest(), key)
    assert {"opengrep", "jscpd"} <= set(tools)
    # Android has no nodejs.org build: its wheel requires a system Node.js.
    if key == "android-aarch64":
        assert "node" not in tools and tools["ast_grep"]["version"] == engines.AST_GREP_VERSION
    else:
        assert engines.node_fits(tools["node"]["version"])
        assert "ast_grep" not in tools
