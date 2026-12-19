"""Build the tackbox wheel for one or more platforms.

The wheel carries tackbox's own analyzers (the Go commands cross-compiled for
the platform and the platform-independent javalint.jar), the rules, the
license texts of the libraries compiled into those analyzers, and the pins of
the third-party engines the runtime fetches from upstream into the per-user
store: engines.json `tools`, and the npm lockfile under tackbox/vendor. It
ships no third-party binary, so every platform builds on any host.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ENGINES_DIR = REPO / "engines"
PY_DIR = REPO / "py"

sys.path.insert(0, str(PY_DIR))
from tackbox import store  # noqa: E402
from tackbox.hashing import sha256_file  # noqa: E402

GO_COMMANDS = ("erclint", "erclint-opengrep", "tackbox-jscpd")
# GOOS=linux probes executables with faccessat2, which Android kills via SIGSYS.
GO_TARGETS = {
    "linux-x86_64": ("linux", "amd64"),
    "linux-aarch64": ("linux", "arm64"),
    "android-aarch64": ("android", "arm64"),
    "macos-aarch64": ("darwin", "arm64"),
    "windows-x86_64": ("windows", "amd64"),
}


def load_manifest() -> dict:
    return json.loads((ENGINES_DIR / "manifest.json").read_text())


def build_javalint_jar() -> Path:
    """Build the shaded, platform-independent javalint.jar via maven.

    Tests already ran in dev.py check, so packaging skips them.
    """
    print("mvn package javalint.jar", file=sys.stderr)
    mvn = shutil.which("mvn") or "mvn"
    subprocess.run(
        [mvn, "-q", "-B", "-f", str(REPO / "java" / "pom.xml"), "-DskipTests", "package"],
        cwd=REPO, check=True, stdout=sys.stderr,
    )
    jar = REPO / "java" / "target" / "javalint.jar"
    if not jar.is_file():
        raise SystemExit(f"expected shaded jar at {jar} after mvn package")
    return jar


def stage_licenses(root: Path, name: str) -> tuple[Path, dict]:
    source = ENGINES_DIR / "licenses" / name
    destination = root / "third_party" / "licenses" / name
    shutil.copytree(source, destination)
    inventory = json.loads((source / "inventory.json").read_text())
    for component in inventory["components"]:
        texts = [component["license_path"], *component.get("additional_license_paths", ())]
        if component.get("notice_path"):
            texts.append(component["notice_path"])
        for text in texts:
            if not (destination / text).is_file():
                raise SystemExit(f"missing license text for {component['id']}: {destination / text}")
    return destination, inventory


def dependency_entries(
    root: Path, package: str, engine: str, destination: Path, components: list[dict]
) -> list[dict]:
    """Use the license text to checksum a dependency without its own payload file."""
    entries = []
    for component in components:
        license_file = destination / component["license_path"]
        notice_path = component.get("notice_path")
        entries.append({
            "id": f"{engine}-dependency/{component['id']}",
            "kind": "dependency",
            "version": component["version"],
            "sha256": sha256_file(license_file),
            "path": f"{package}/{license_file.relative_to(root).as_posix()}",
            "license": component["license"],
            "license_path": f"{package}/{license_file.relative_to(root).as_posix()}",
            "source": component["source"],
            "notice_path": f"{package}/{(destination / notice_path).relative_to(root).as_posix()}"
                if notice_path else "",
        })
    return entries


def stage_engine_licenses(thin_root: Path, engine: str) -> list[dict]:
    destination, inventory = stage_licenses(thin_root, engine)
    return dependency_entries(thin_root, "tackbox", engine, destination, inventory["components"])


def _reset_generated_dir(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)


def platform_tools(manifest: dict, key: str) -> dict:
    """The engine pins a platform's wheel carries, each complete for its kind."""
    tools = {name: pin for name, pin in manifest["platforms"][key].items() if name != "wheel_plat"}
    for name, pin in tools.items():
        store.validate_pin(name.replace("_", "-"), pin)
    return tools


def prepare_thin(key: str, manifest: dict, jar: Path, version: str) -> Path:
    tools = platform_tools(manifest, key)
    pins = manifest["platforms"][key]
    thin_root = PY_DIR / "tackbox"
    for sub in ("bin", "rules", "third_party", "vendor"):
        _reset_generated_dir(thin_root / sub)
    (thin_root / "bin").mkdir(parents=True)
    (thin_root / "rules" / "bin").mkdir(parents=True)
    (thin_root / "third_party" / "licenses").mkdir(parents=True)
    (thin_root / "vendor").mkdir(parents=True)

    entries: list[dict] = []
    entries.extend(stage_engine_licenses(thin_root, "go"))
    entries.extend(stage_engine_licenses(thin_root, "javalint"))

    exe_suffix = ".exe" if key == "windows-x86_64" else ""
    goos, goarch = GO_TARGETS[key]
    toolchain = "go" + next(line.split()[1] for line in (REPO / "go.mod").read_text().splitlines()
                           if line.startswith("go "))
    for cmd in GO_COMMANDS:
        out = thin_root / "bin" / f"{cmd}{exe_suffix}"
        print(f"go build {cmd} -> {out.relative_to(REPO)} ({key})", file=sys.stderr)
        env = {**os.environ, "GOOS": goos, "GOARCH": goarch, "CGO_ENABLED": "0", "GOTOOLCHAIN": toolchain}
        subprocess.run(
            [
                "go", "build",
                "-trimpath",
                "-ldflags", f"-s -w -X main.version={version}",
                "-o", str(out),
                f"./go/cmd/{cmd}",
            ],
            cwd=REPO, env=env, check=True, stdout=sys.stderr,
        )
        entries.append({
            "id": cmd,
            "kind": "binary",
            "version": version,
            "sha256": sha256_file(out),
            "path": f"tackbox/bin/{cmd}{exe_suffix}",
            "license": "MIT AND BSD-3-Clause",
            "license_path": "tackbox/third_party/licenses/go/NOTICE.txt",
        })

    # javalint runs on the system `java`; doctor checksums the jar like a binary.
    jar_dest = thin_root / "bin" / "javalint.jar"
    shutil.copyfile(jar, jar_dest)
    entries.append({
        "id": "javalint",
        "kind": "binary",
        "version": version,
        "sha256": sha256_file(jar_dest),
        "path": "tackbox/bin/javalint.jar",
        "license": "MIT AND Apache-2.0 AND BSD-3-Clause AND LicenseRef-PMD",
        "license_path": "tackbox/third_party/licenses/javalint/NOTICE.txt",
    })

    # The runtime runs `npm ci --ignore-scripts` from this lockfile into the store.
    for name in ("package.json", "package-lock.json"):
        dest = thin_root / "vendor" / name
        shutil.copyfile(ENGINES_DIR / "vendor" / name, dest)
        entries.append({"id": f"vendor/{name}", "kind": "pins", "sha256": sha256_file(dest),
                        "path": f"tackbox/vendor/{name}"})
    entries.append({"id": "tools", "kind": "pins",
                    "sha256": hashlib.sha256(json.dumps(tools, sort_keys=True).encode()).hexdigest()})

    # Rules layout mirrors the dev tree so the node scripts keep their relative
    # require paths (`../eslint.config.preset.js` etc).
    (thin_root / "rules" / "opengrep").mkdir(parents=True, exist_ok=True)
    (thin_root / "rules" / "js" / "rules").mkdir(parents=True, exist_ok=True)
    (thin_root / "rules" / "js" / "markdownlint-rules").mkdir(parents=True, exist_ok=True)

    for yaml in (REPO / "go" / "cmd" / "erclint-opengrep" / "rules").glob("*.yaml"):
        shutil.copyfile(yaml, thin_root / "rules" / "opengrep" / yaml.name)

    shutil.copyfile(REPO / "eslint.config.preset.js", thin_root / "rules" / "eslint.config.preset.js")
    shutil.copyfile(REPO / "js" / "eslint-plugin.js", thin_root / "rules" / "js" / "eslint-plugin.js")
    for r in (REPO / "js" / "rules").iterdir():
        if r.is_file():
            shutil.copyfile(r, thin_root / "rules" / "js" / "rules" / r.name)
    for r in (REPO / "js" / "markdownlint-rules").iterdir():
        if r.is_file():
            shutil.copyfile(r, thin_root / "rules" / "js" / "markdownlint-rules" / r.name)
    shutil.copyfile(REPO / "bin" / "tackbox-eslint.js", thin_root / "rules" / "bin" / "tackbox-eslint.js")
    shutil.copyfile(REPO / "bin" / "tackbox-mdlint.js", thin_root / "rules" / "bin" / "tackbox-mdlint.js")

    shutil.copyfile(REPO / "LICENSE", thin_root / "third_party" / "licenses" / "tackbox.LICENSE.txt")

    for f in (thin_root / "rules").rglob("*"):
        if f.is_file():
            entries.append({
                "id": f"rules/{f.relative_to(thin_root / 'rules').as_posix()}",
                "kind": "rules",
                "version": version,
                "sha256": sha256_file(f),
                "path": f"tackbox/{f.relative_to(thin_root).as_posix()}",
                "license": "MIT",
                "license_path": "tackbox/third_party/licenses/tackbox.LICENSE.txt",
            })

    entries.extend(python_rule_entries(PY_DIR))
    engines_json = {
        "payload_sha256": compute_payload_sha(entries),
        "platform": key,
        "wheel_plat": pins["wheel_plat"],
        "tools": tools,
        "engines": entries,
    }
    (thin_root / "engines.json").write_text(json.dumps(engines_json, indent=2, sort_keys=True))
    (thin_root / "__init__.py").write_text(f'__version__ = "{version}"\n')
    return thin_root


def verify_wheel_payload(wheel: Path, pkg_root: Path, pkg_name: str) -> None:
    """Every staged file must land in the wheel - fail the build, not the
    consumer's doctor, when packaging drops something."""
    with zipfile.ZipFile(wheel) as zf:
        packed = {n for n in zf.namelist() if n.startswith(f"{pkg_name}/")}
    staged = {
        f"{pkg_name}/{f.relative_to(pkg_root).as_posix()}"
        for f in pkg_root.rglob("*")
        if f.is_file() and "__pycache__" not in f.parts
    }
    missing = sorted(staged - packed)
    if missing:
        raise SystemExit(
            f"wheel {wheel.name} is missing {len(missing)} staged files, "
            f"first: {missing[:5]}"
        )


def python_rule_entries(py_dir: Path) -> list[dict]:
    entries = [
        {
            "id": f"pyrules/{source.name}", "kind": "rules",
            "path": f"tackbox/pyrules/{source.name}", "sha256": sha256_file(source),
            "license": "MIT", "license_path": "tackbox/third_party/licenses/tackbox.LICENSE.txt",
        }
        for source in sorted((py_dir / "tackbox" / "pyrules").glob("*.py"))
    ]
    # Dependency pins change findings even when the plugin source is unchanged.
    entries.append({"id": "pyrules/dependency-pins", "kind": "dependency",
                    "sha256": sha256_file(py_dir / "setup.py")})
    return entries


def compute_payload_sha(entries: list[dict]) -> str:
    h = hashlib.sha256()
    for entry in sorted(entries, key=lambda e: (e.get("id", ""), e.get("path", ""))):
        h.update(entry.get("id", "").encode("utf-8"))
        h.update(b"\0")
        h.update(entry.get("path", "").encode("utf-8"))
        h.update(b"\0")
        h.update(entry.get("sha256", "").encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()


def build_wheel(plat_tag: str, outdir: Path, version: str) -> Path:
    outdir.mkdir(parents=True, exist_ok=True)
    print(f"build wheel in py -> {plat_tag}", file=sys.stderr)
    stage = PY_DIR / "build"
    if stage.exists():
        shutil.rmtree(stage)
    subprocess.run(
        [
            "uvx", "--with", "setuptools>=68", "--with", "wheel",
            "--from", "build",
            "python", "-m", "build",
            "--wheel",
            "--outdir", str(outdir),
            "--no-isolation",
            f"--config-setting=--build-option=--plat-name={plat_tag}",
            "--config-setting=--build-option=--python-tag=py3",
        ],
        cwd=PY_DIR, env={**os.environ, "TACKBOX_VERSION": version}, check=True, stdout=sys.stderr,
    )
    wheel = outdir / f"tackbox-{version}-py3-none-{plat_tag}.whl"
    if not wheel.is_file():
        raise SystemExit(f"expected {wheel} after the wheel build")
    return wheel


def restore_thin_tree() -> None:
    """Drop everything prepare_thin materialized into the source tree: dev
    `uv run --directory py` rebuilds the local package, and leftover binaries
    would ride into every cached build."""
    pkg = PY_DIR / "tackbox"
    for sub in ("bin", "rules", "third_party", "vendor"):
        _reset_generated_dir(pkg / sub)
    (pkg / "engines.json").unlink(missing_ok=True)


def main() -> int:
    manifest = load_manifest()
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", default=os.environ.get("TACKBOX_VERSION", "0.0.0"))
    ap.add_argument("--outdir", default=str(REPO / "dist"))
    ap.add_argument("--platform", nargs="+", choices=sorted(manifest["platforms"]),
                    help="platform keys to build (default: this host's)")
    args = ap.parse_args()

    keys = args.platform or [store.platform_key()]
    if None in keys:
        raise SystemExit("this host is not a supported platform; pass --platform")
    # `python -m build --outdir` resolves against subprocess cwd, not ours.
    outdir = Path(args.outdir).resolve()
    jar = build_javalint_jar()
    wheels = {}
    try:
        for key in keys:
            thin_root = prepare_thin(key, manifest, jar, args.version)
            wheel = build_wheel(manifest["platforms"][key]["wheel_plat"], outdir, args.version)
            verify_wheel_payload(wheel, thin_root, "tackbox")
            print(f"thin wheel: {wheel.name}", file=sys.stderr)
            wheels[key] = str(wheel)
    finally:
        restore_thin_tree()
    print(json.dumps({"version": args.version, "wheels": wheels}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
