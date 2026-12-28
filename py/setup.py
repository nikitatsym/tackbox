import os
import re
from pathlib import Path

from setuptools import setup

# Code spans and fenced blocks match first, so links inside them stay literal.
_REPO_PATH = re.compile(
    r"(`+).*?\1|(!?)(\[[^\]\n]*\])\((?![A-Za-z][A-Za-z0-9+.-]*:|[/#])([^)\s]+)\)",
    re.DOTALL,
)


def _github_url(match: re.Match) -> str:
    if match[1]:
        return match[0]
    if match[2]:
        base = "https://raw.githubusercontent.com/nikitatsym/tackbox/main/"
    else:
        base = "https://github.com/nikitatsym/tackbox/blob/main/"
    return f"{match[2]}{match[3]}({base}{match[4]})"


# PyPI resolves no repo-relative URLs: the README's repo paths become GitHub URLs on main.
def _long_description() -> str:
    readme = Path(__file__).resolve().parent.parent / "README.md"
    return _REPO_PATH.sub(_github_url, readme.read_text(encoding="utf-8"))


# flake8 hosts pyrules; analyzer bumps are reviewed rule changes.
# Android lacks ast-grep and tree-sitter wheels, so the store builds them from source.
setup(
    version=os.environ.get("TACKBOX_VERSION", "0.0.0"),
    install_requires=[
        "flake8==7.5.0",
        "pyflakes==4.1.0",
        'ast-grep-cli==0.51.4; sys_platform != "android"',
        'tree-sitter==0.27.0; sys_platform != "android"',
        'tree-sitter-pwsh==0.38.1; sys_platform != "android"',
    ],
    long_description=_long_description(),
    long_description_content_type="text/markdown",
)
