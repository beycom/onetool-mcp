"""Local versioning and release inventory. Does not tag, commit, push or publish."""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import re
import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from importlib.metadata import distributions, metadata, version
from pathlib import Path


def git(root: Path, *arguments: str) -> str | None:
    result = subprocess.run(["git", "-C", str(root), *arguments], capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else None


def set_version(root: Path, value: str) -> None:
    if not re.fullmatch(r"4\.\d+\.\d+(?:(?:a|b|rc)\d+)?", value):
        raise SystemExit("Expected a V4 version, for example 4.0.0rc1")
    path = root / "pyproject.toml"
    text = path.read_text()
    old = tomllib.loads(text)["project"]["version"]
    updated = text.replace(f'version = "{old}"', f'version = "{value}"', 1)
    if tomllib.loads(updated)["project"]["version"] != value:
        raise SystemExit("Could not set project version")
    if updated != text:
        path.write_text(updated)
    print(value)


def line_counts(root: Path) -> dict[str, int]:
    groups = {
        "runtime_python": list((root / "src/onetool").glob("*.py")),
        "shipped_helpers": list((root / "scripts").glob("*.py"))
        + list((root / "scripts").glob("*.sh"))
        + [
            root / "justfile",
            root / "pyproject.toml",
            root / ".wtp.yml",
            root / ".github/workflows/check.yml",
            root / ".github/workflows/release.yml",
            *list((root / "packaging").glob("*")),
        ],
        "tests": list((root / "tests").rglob("*.py")),
        "user_docs": [
            root / "README.md",
            root / "CHANGELOG.md",
            *list((root / "docs").glob("*.md")),
        ],
        "developer_docs": [root / "AGENTS.md", *list((root / "dev-guides").rglob("*.md"))],
    }
    return {
        name: sum(len(path.read_text().splitlines()) for path in paths if path.is_file())
        for name, paths in groups.items()
    }


def inventory(root: Path, directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    packages = []
    for distribution in distributions():
        info = distribution.metadata
        classifiers = info.get_all("Classifier", [])
        license_text = info.get("License-Expression") or info.get("License")
        if not license_text:
            license_text = (
                "; ".join(item for item in classifiers if item.startswith("License ::"))
                or "not declared"
            )
        packages.append(
            {"name": info["Name"], "version": distribution.version, "license": license_text}
        )
    artifacts = {
        path.name: {
            "bytes": path.stat().st_size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }
        for path in directory.iterdir()
        if path.name.endswith((".whl", ".tar.gz", ".zip", ".sh", ".deb", ".rpm"))
    }
    payload = {
        "created": datetime.now(UTC).isoformat(),
        "version": version("onetool-mcp"),
        "source_sha": git(root, "rev-parse", "HEAD"),
        "source_tag": git(root, "describe", "--exact-match", "--tags", "HEAD"),
        "source_status": git(root, "status", "--porcelain"),
        "published": False,
        "python": sys.version,
        "platform": platform.platform(),
        "architecture": platform.machine(),
        "direct_requirements": metadata("onetool-mcp").get_all("Requires-Dist", []),
        "dependencies": sorted(packages, key=lambda item: item["name"].lower()),
        "line_counts": line_counts(root),
        "artifacts": artifacts,
    }
    (directory / "inventory.json").write_text(json.dumps(payload, indent=2) + "\n")
    entries = [
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}"
        for path in sorted(directory.iterdir())
        if path.name in {*artifacts, "inventory.json"}
    ]
    (directory / "SHA256SUMS").write_text("\n".join(entries) + "\n")
    print(
        json.dumps(
            {
                "packages": len(packages),
                "line_counts": payload["line_counts"],
                "artifacts": artifacts,
            }
        )
    )


PLATFORMS = {
    "macos-arm64": ("on_macos", "on_arm"),
    "linux-x86_64": ("on_linux", "on_intel"),
    "linux-aarch64": ("on_linux", "on_arm"),
}


def manifests(directory: Path, base_url: str) -> None:
    """Homebrew formula and Scoop manifest for the tested archives, pinned by SHA-256."""
    current = version("onetool-mcp")
    digests = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in directory.glob(f"onetool-{current}-*")
    }
    if not digests:
        raise SystemExit(f"No onetool-{current}-* archives in {directory}")
    blocks: dict[str, list[str]] = {}
    for target, (system, cpu) in PLATFORMS.items():
        name = f"onetool-{current}-{target}.tar.gz"
        if name in digests:
            blocks.setdefault(system, []).append(
                f'    {cpu} do\n      url "{base_url}/{name}"\n'
                f'      sha256 "{digests[name]}"\n    end'
            )
    stanzas = "\n".join(
        f"  {system} do\n" + "\n".join(cpus) + "\n  end" for system, cpus in blocks.items()
    )
    formula = f"""class Onetool < Formula
  desc "MCP gateway with Python orchestration"
  homepage "https://github.com/beycom/onetool-mcp"
  version "{current}"
  license "GPL-3.0-only"
{stanzas}

  def install
    libexec.install Dir["*"]
    bin.install_symlink libexec/"onetool"
  end

  test do
    assert_equal version.to_s, shell_output("#{{bin}}/onetool --version").strip
  end
end
"""
    (directory / "onetool.rb").write_text(formula)
    windows = f"onetool-{current}-windows-x86_64.zip"
    if windows in digests:
        scoop = {
            "version": current,
            "description": "MCP gateway with Python orchestration",
            "homepage": "https://github.com/beycom/onetool-mcp",
            "license": "GPL-3.0-only",
            "architecture": {"64bit": {"url": f"{base_url}/{windows}", "hash": digests[windows]}},
            "extract_dir": "onetool",
            "bin": "onetool.exe",
        }
        (directory / "onetool.json").write_text(json.dumps(scoop, indent=2) + "\n")
    print(json.dumps({"formula": "onetool.rb", "scoop": windows in digests, "archives": digests}))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version").add_argument("value")
    commands.add_parser("inventory").add_argument("directory", type=Path)
    manifest = commands.add_parser("manifests")
    manifest.add_argument("directory", type=Path)
    manifest.add_argument("--base-url", required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parent.parent
    if args.command == "version":
        set_version(root, args.value)
    elif args.command == "manifests":
        manifests(args.directory, args.base_url.rstrip("/"))
    else:
        inventory(root, args.directory)


if __name__ == "__main__":
    main()
