"""Fetch pinned optimizer sources and run them in a Docker sandbox whose only channel to the host is stdin/stdout."""

import asyncio
import json
import shutil
import subprocess
import tempfile
import urllib.request
from importlib.resources import files
from pathlib import Path
from uuid import uuid4

from rsi_platform.protocols.model import InfrastructureError, canonical

_MAX_LINE = 4 * 1024 * 1024


class GuestFault(Exception):
    """The guest process broke the wire protocol or stopped. Host callback errors are never wrapped in this."""


def require_image(optimizer) -> None:
    try:
        result = subprocess.run(["docker", "image", "inspect", optimizer.image],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InfrastructureError("Docker is unavailable for the optimizer sandbox") from exc
    if result.returncode:
        raise InfrastructureError(f"Optimizer Docker image is unavailable locally: {optimizer.image}")


def fetch_source(optimizer, destination: Path) -> None:
    destination = destination.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
        download = Path(directory) / "source.tar.gz"
        with urllib.request.urlopen(optimizer.url, timeout=45) as response, download.open("wb") as stream:
            shutil.copyfileobj(response, stream)
        optimizer.verify_source(download)
        download.replace(destination)


async def run_guest(optimizer, source: Path, start: dict, handle, *, timeout: float, log: Path) -> dict:
    name = f"rsi-{uuid4().hex}"
    resources = files("rsi_platform.integrations.optimizers")
    cache = Path.home() / ".cache" / "rsi-platform" / "sandbox"
    cache.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rsi-author-source-", dir=cache) as directory:
        pinned = Path(directory) / "author.tar.gz"
        shutil.copyfile(source, pinned)
        optimizer.verify_source(pinned)
        pinned.chmod(0o444)
        adapters = Path(directory) / "adapters"
        adapters.mkdir(mode=0o755)
        entrypoint = files(optimizer.package).joinpath("guest.py")
        for filename, packaged in ((optimizer.entrypoint, entrypoint),
                                  ("guest_wire.py", resources.joinpath("guest_wire.py"))):
            filename_path = adapters / filename
            filename_path.write_bytes(packaged.read_bytes())
            filename_path.chmod(0o444)
        with log.open("wb") as stderr:
            process = await asyncio.create_subprocess_exec(
                "docker", "run", "--rm", "-i", "--pull=never", "--name", name,
                "--network=none", "--read-only", "--user", "65534:65534", "--cap-drop=ALL",
                "--security-opt", "no-new-privileges", "--memory=512m", "--cpus=2", "--pids-limit=64",
                "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=128m,mode=1777",
                "--mount", f"type=bind,src={pinned},dst=/author.tar.gz,readonly",
                "--mount", f"type=bind,src={adapters},dst=/adapters,readonly",
                optimizer.image, "python", "-I", "-B", f"/adapters/{optimizer.entrypoint}",
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=stderr, limit=_MAX_LINE,
            )

            async def send(message):
                data = canonical(message)
                if len(data) >= _MAX_LINE:
                    raise InfrastructureError("Optimizer sandbox message exceeds the broker limit")
                process.stdin.write(data + b"\n")
                await process.stdin.drain()

            try:
                loop = asyncio.get_running_loop()
                async with asyncio.timeout(timeout) as clock:
                    await send(start)
                    while line := await process.stdout.readline():
                        try:
                            message = json.loads(line)
                        except ValueError as exc:
                            raise GuestFault(f"Optimizer sandbox wrote a line that is not JSON: {exc}") from exc
                        if not isinstance(message, dict):
                            raise GuestFault("Optimizer sandbox request must be a JSON object")
                        if message.get("operation") == "selected":
                            if "candidate" not in message:
                                raise GuestFault("Optimizer sandbox selected no candidate")
                            if await process.stdout.read(1) or await process.wait():
                                raise GuestFault("Optimizer sandbox failed after returning its selection")
                            return message["candidate"]
                        # HTTP, Git and the model gateway have their own timeouts.
                        remaining = clock.when() - loop.time()
                        clock.reschedule(None)
                        # A failure here belongs to the host callback (a trial, a grader, a rejected
                        # request) and keeps its own type and message instead of being blamed on the guest.
                        reply = await handle(message)
                        clock.reschedule(loop.time() + remaining)
                        await send({"value": reply})
                raise GuestFault("Optimizer sandbox stopped without selecting a candidate")
            except (GuestFault, TimeoutError, BrokenPipeError, ConnectionResetError) as exc:
                reason = "timed out" if isinstance(exc, TimeoutError) else str(exc) or type(exc).__name__
                raise InfrastructureError(f"Optimizer sandbox failed: {reason}. See {log}") from exc
            finally:
                if process.returncode is None:
                    try:
                        await asyncio.to_thread(subprocess.run, ["docker", "rm", "-f", name],
                                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
                    except (subprocess.TimeoutExpired, OSError):
                        pass
                    if process.returncode is None:
                        try:
                            process.kill()
                        except ProcessLookupError:
                            pass
                    await process.wait()
