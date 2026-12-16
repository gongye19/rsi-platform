"""Run Pyright against the same pinned Python sources imported in the guest containers."""
import argparse
import json
import subprocess
import sys
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory

from rsi_platform.integrations.optimizers.manifests import OPTIMIZERS

ROOT = Path(__file__).resolve().parents[2]


def sdk_path(name: str, archive: Path, destination: Path) -> Path:
    OPTIMIZERS[name].verify_source(archive)
    # Copy only Python source files. Do not install or execute the guest dependencies on the host.
    with tarfile.open(archive) as source:
        for member in source:
            path = Path(member.name)
            if not member.isfile() or path.suffix != ".py" or name not in path.parts[:-1]:
                continue
            relative = Path(*path.parts[path.parts.index(name):])
            if ".." in relative.parts:
                raise ValueError("Unexpected SDK source path")
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            stream = source.extractfile(member)
            if stream is None:
                raise ValueError(f"Missing source for {member.name}")
            with stream:
                target.write_bytes(stream.read())
    if not (destination / name / "__init__.py").is_file():
        raise ValueError(f"Missing {name} package in the pinned archive")
    return destination


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gepa", required=True, type=Path)
    parser.add_argument("--rrsi", required=True, type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="rsi-pyright-") as directory:
        root = Path(directory)
        paths = [ROOT / "backend/rsi_platform/integrations/optimizers",
                 sdk_path("gepa", args.gepa, root / "gepa"),
                 sdk_path("rrsi", args.rrsi, root / "rrsi")]
        config = root / "pyrightconfig.json"
        config.write_text(json.dumps({"extraPaths": [str(path) for path in paths]}), encoding="utf-8")
        return subprocess.run(["pyright", "--project", str(config), "--pythonpath", sys.executable, "backend"],
                              cwd=ROOT, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
