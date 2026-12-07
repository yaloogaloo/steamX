"""Collect installed OAuth and HTTP dependency license texts for redistribution."""

from importlib.metadata import distribution
from pathlib import Path
from shutil import copyfile
import sys

from packaging.requirements import Requirement


def collect(destination):
    destination.mkdir(parents=True, exist_ok=True)
    pending = ["google-auth", "google-auth-oauthlib", "requests"]
    packages = {}
    while pending:
        spec = Requirement(pending.pop())
        name = spec.name.lower()
        if name in packages:
            continue
        item = distribution(name)
        packages[name] = item.version
        for dependency in item.requires or ():
            child = Requirement(dependency)
            if child.marker is None or child.marker.evaluate({"extra": ""}):
                pending.append(str(child))
        paths = [entry for entry in item.files or () if any(
            part.upper().startswith(("LICENSE", "COPYING", "NOTICE")) for part in entry.parts[1:]
        ) and any(".dist-info" in part for part in entry.parts)]
        if not paths:
            raise RuntimeError(f"No distribution license files found for {name}")
        for entry in paths:
            folder = destination / name
            folder.mkdir(exist_ok=True)
            copyfile(item.locate_file(entry), folder / entry.name)
    (destination / "versions.txt").write_text(
        "".join(f"{name}=={packages[name]}\n" for name in sorted(packages)), encoding="utf-8"
    )


if __name__ == "__main__":
    collect(Path(sys.argv[1]))
