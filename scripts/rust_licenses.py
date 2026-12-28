"""Collect notices for crates linked into tackbox-mdlint, refusing unreviewed licenses."""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path
from urllib.request import urlopen

from build_wheels import CRATE_DIR, ENGINES_DIR, REPO, RUST_NOTICES, RUST_TARGETS

OUT = ENGINES_DIR / "licenses" / "rust"
# The musl that Rust's src/ci/docker/scripts/musl.sh builds into the toolchain.
MUSL_VERSION = "1.2.5"

# Defining clauses of each license an inventory names; a short notice holds none.
LICENSE_CLAUSES = {
    "MIT": ("Permission is hereby granted, free of charge, to any person obtaining a copy",
            "THE SOFTWARE IS PROVIDED"),
    "BSD-3-Clause": ("Redistribution and use in source and binary forms",
                     "may be used to endorse or promote products", "IN NO EVENT SHALL"),
    "Apache-2.0": ("TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION",
                   "Grant of Patent License", "END OF TERMS AND CONDITIONS"),
    "Unicode-3.0": ("UNICODE LICENSE V3", "THE DATA FILES AND SOFTWARE ARE PROVIDED"),
    "Zlib": ("This software is provided 'as-is', without any express or implied warranty",
             "must not be misrepresented"),
    "LicenseRef-PMD": ("Redistribution and use in source and binary forms",
                       "may be used to endorse or promote products",
                       "Defense Advanced Research Project Agency (DARPA)"),
}

# The licenses tackbox takes from each expression a crate declares.
TAKEN = {
    "MIT": ("MIT",),
    "MIT OR Apache-2.0": ("MIT",),
    "Apache-2.0 OR MIT": ("MIT",),
    "MIT/Apache-2.0": ("MIT",),
    "Apache-2.0/MIT": ("MIT",),
    "Unlicense OR MIT": ("MIT",),
    "Unlicense/MIT": ("MIT",),
    "Zlib OR Apache-2.0 OR MIT": ("MIT",),
    "Apache-2.0": ("Apache-2.0",),
    "Apache-2.0 OR BSD-2-Clause": ("Apache-2.0",),
    "Unicode-3.0": ("Unicode-3.0",),
    "Zlib": ("Zlib",),
    "(MIT OR Apache-2.0) AND Unicode-3.0": ("MIT", "Unicode-3.0"),
    "(Apache-2.0 OR MIT) AND BSD-3-Clause": ("MIT", "BSD-3-Clause"),
}

# Repositories whose crates are packaged without their license text.
UPSTREAM_TEXTS = {
    "https://github.com/oxc-project/oxc":
        "https://raw.githubusercontent.com/oxc-project/oxc/crates_v{version}/LICENSE",
}


# Crates that split their notices over several files, all of which must ship.
SPLIT_TEXTS = {
    "granit-parser": {"NOTICE": "LICENSE", "ChenYuheng-MIT": ".licenses/ChenYuheng-MIT",
                      "Ethiraric-MIT": ".licenses/Ethiraric-MIT"},
}


def lacks(text: str, license_id: str) -> list[str]:
    flat = " ".join(text.split())
    return [clause for clause in LICENSE_CLAUSES[license_id] if clause not in flat]


def _cargo(*args: str) -> str:
    return subprocess.run(["cargo", *args], cwd=CRATE_DIR, check=True, stdout=subprocess.PIPE,
                          text=True, encoding="utf-8").stdout


def linked_crates() -> set[tuple[str, str]]:
    """Exclude proc macros, build scripts and test dependencies from the shipped inventory."""
    crates = set()
    for target in sorted(set(RUST_TARGETS.values())):
        tree = _cargo("tree", "--locked", "--target", target, "--edges", "normal,no-proc-macro",
                      "--prefix", "none", "--format", "{p}")
        crates.update((line.split()[0], line.split()[1].removeprefix("v")) for line in tree.splitlines() if line)
    return {crate for crate in crates if crate[0] != "tackbox-mdlint"}


def _tidy(text: str) -> str:
    return "\n".join(line.rstrip() for line in text.strip("\r\n").splitlines()) + "\n"


def _texts(package: dict) -> dict[str, str]:
    name, version, root = package["name"], package["version"], Path(package["manifest_path"]).parent
    if name in SPLIT_TEXTS:
        return {label: (root / file).read_text(encoding="utf-8") for label, file in SPLIT_TEXTS[name].items()}
    if package["license"] not in TAKEN:
        raise SystemExit(f"{name} {version}: decide in TAKEN which license of {package['license']!r} to take")
    url = UPSTREAM_TEXTS.get(package["repository"])
    if url:
        with urlopen(url.format(version=version)) as response:
            packaged = [response.read().decode("utf-8")]
    else:
        packaged = [path.read_text(encoding="utf-8") for path in root.iterdir()
                    if path.is_file() and path.name.lower().startswith(("licen", "copying", "copyright"))]
    texts = {}
    for license_id in TAKEN[package["license"]]:
        holding = [text for text in packaged if not lacks(text, license_id)]
        if not holding:
            raise SystemExit(f"{name} {version}: its package holds no {license_id} text")
        # The shortest text that holds a license holds the fewest others.
        texts[license_id] = min(holding, key=len)
    return texts


def _component(package: dict, files: dict[str, str]) -> dict:
    name, version = package["name"], package["version"]
    paths = []
    for label, text in _texts(package).items():
        path = f"{name}.{label}.LICENSE.txt"
        if path in files.values():
            path = f"{name}-{version}.{label}.LICENSE.txt"
        paths.append(files.setdefault(_tidy(text), path))
    component = {
        "id": name, "version": version, "license": " AND ".join(TAKEN[package["license"]]),
        "license_path": paths[0],
        "source": f"https://static.crates.io/crates/{name}/{name}-{version}.crate",
    }
    if paths[1:]:
        component["additional_license_paths"] = paths[1:]
    return component


def _runtime() -> list[dict]:
    toolchain = tomllib.loads((REPO / "rust-toolchain.toml").read_text(encoding="utf-8"))
    rust = toolchain["toolchain"]["channel"]
    return [
        {"id": "rust", "version": rust, "license": "MIT", "license_path": RUST_NOTICES,
         "source": f"https://static.rust-lang.org/dist/rustc-{rust}-src.tar.xz", "kind": "runtime"},
        {"id": "musl", "version": MUSL_VERSION, "license": "MIT", "license_path": "musl.LICENSE.txt",
         "source": f"https://musl.libc.org/releases/musl-{MUSL_VERSION}.tar.gz", "kind": "runtime"},
    ]


def main() -> int:
    linked = linked_crates()
    packages = json.loads(_cargo("metadata", "--locked", "--format-version", "1"))["packages"]
    files: dict[str, str] = {}
    components = [_component(package, files)
                  for package in sorted(packages, key=lambda p: (p["name"], p["version"]))
                  if (package["name"], package["version"]) in linked]
    for stale in OUT.glob("*.LICENSE.txt"):
        if stale.name != "musl.LICENSE.txt":
            stale.unlink()
    for text, name in files.items():
        (OUT / name).write_text(text, encoding="utf-8", newline="\n")
    (OUT / "inventory.json").write_text(json.dumps({"components": _runtime() + components}, indent=2) + "\n",
                                        encoding="utf-8", newline="\n")
    print(f"{len(components)} crates, {len(files)} license texts", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
