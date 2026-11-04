#!/usr/bin/env python3
"""Stage only validated firmware and its provenance, with complete checksums."""
import argparse
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tarfile

from project import DEFAULT_RELEASE, load_release

spec = importlib.util.spec_from_file_location(
    "check_firmware", Path(__file__).with_name("check-firmware.py"))
firmware = importlib.util.module_from_spec(spec)
spec.loader.exec_module(firmware)


def collect(directory, output, build_info, series=DEFAULT_RELEASE, kernel_packages=None):
    directory, output, build_info = map(Path, (directory, output, build_info))
    release = load_release(series)
    verified = firmware.verify(directory, series)
    if build_info.is_symlink() or not build_info.is_file():
        raise ValueError("Missing or non-local build-info.json")
    info_bytes = build_info.read_bytes()
    info = json.loads(info_bytes)
    if not isinstance(info, dict):
        raise ValueError("Invalid build-info.json schema")
    expected = {"series": series, "version": release["version"],
                "openwrt_commit": release["commit"],
                "argon_commit": release["argon"]["commit"],
                "package_manager": release["package_manager"]}
    for key, value in expected.items():
        if info.get(key) != value:
            raise ValueError(f"Build provenance mismatch: {key}")
    if output.exists():
        raise ValueError(f"Release output already exists; use a new directory: {output}")
    names = verified["images"] + [verified["manifest"], verified["profiles"]]
    output.parent.mkdir(parents=True, exist_ok=True)
    # Build in an isolated sibling and publish the complete directory at once.
    with tempfile.TemporaryDirectory(prefix=".release-", dir=output.parent) as temporary:
        staging = Path(temporary) / "files"
        staging.mkdir()
        for name in names:
            shutil.copyfile(directory / name, staging / name)
        (staging / "build-info.json").write_bytes(info_bytes)
        # Verify copied images too, so staging cannot hide source changes.
        firmware.verify(staging, series)
        if kernel_packages:
            if Path(kernel_packages).name != kernel_packages or not kernel_packages.endswith(".tar.zst"):
                raise ValueError("Expected a local .tar.zst kernel package archive name")
            collect_kernel_packages(directory, staging / kernel_packages, series)
            names.append(kernel_packages)
        sums = "".join(f"{firmware.sha256(staging / name)}  {name}\n"
                       for name in sorted(names + ["build-info.json"]))
        (staging / "SHA256SUMS").write_text(sums, encoding="utf-8", newline="\n")
        staging.rename(output)
    return sorted(names + ["build-info.json", "SHA256SUMS"])


def collect_kernel_packages(target, output, series=DEFAULT_RELEASE):
    """Archive every built kmod and the indexes needed to install it."""
    target, output = Path(target), Path(output)
    package_root = target / "packages"
    if not package_root.is_dir():
        raise ValueError(f"Missing target package repository: {package_root}")
    files = sorted(path for path in package_root.iterdir() if path.is_file())
    modules = [path for path in files if path.suffix in (".ipk", ".apk") and
               (path.name.startswith("kmod-") or "-kmod-" in path.name)]
    if not modules:
        raise ValueError("No kernel module packages found")
    native = "packages.adb" if load_release(series)["package_manager"] == "apk" else "Packages.gz"
    indexes = [path for path in files if path.name.startswith("Packages") or
               path.name in ("index.json", "manifest", "packages.adb")]
    if not any(path.name == native for path in indexes):
        raise ValueError(f"Missing installable repository index: {package_root / native}")
    selected = sorted(set(modules + indexes))
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise ValueError(f"Package archive already exists: {output}")
    with tempfile.TemporaryDirectory(prefix=".kernel-feed-", dir=output.parent) as temporary:
        tar_path = Path(temporary) / "kernel-modules.tar"
        with tarfile.open(tar_path, "w") as archive:
            archive.dereference = True
            for path in selected:
                archive.add(path, path.name, recursive=False)
        try:
            subprocess.run(["zstd", "-q", "-f", "-19", str(tar_path), "-o", str(output)],
                           check=True)
        except (OSError, subprocess.CalledProcessError) as error:
            raise ValueError("zstd is required to create kernel package archive") from error
    return [path.name for path in selected]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--build-info", type=Path, required=True)
    parser.add_argument("--kernel-packages")
    parser.add_argument("--release", default=DEFAULT_RELEASE)
    args = parser.parse_args()
    for name in collect(args.directory, args.output, args.build_info, args.release,
                        args.kernel_packages):
        print(f"Staged release attachment: {name}")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError) as error:
        sys.exit(f"Release collection failed: {error}")
