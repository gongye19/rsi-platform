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


def _checked(data: bytes, *, startup: bool = False) -> bytes:
    if len(data) >= _MAX_LINE:
        label = "startup" if startup else "reply"
        hint = "reduce targets or Benchmark inputs" if startup else "reduce batch size or trace volume"
        raise InfrastructureError(f"Optimizer {label} message is {len(data)} bytes, limit {_MAX_LINE - 1}. {hint}")
    return data


def check_startup(start: dict) -> bytes:
    return _checked(canonical(start), startup=True)


def reply_lines(operation: str, reply):
    """Keep every evaluation row, even if the combined feedback exceeds one line."""
    data = canonical({"value": reply})
    if len(data) >= _MAX_LINE and operation == "evaluate" and isinstance(reply, list) and len(reply) > 1:
        for index, row in enumerate(reply):
            yield _checked(canonical({"value": [row], "more": index + 1 < len(reply)}))
    else:
        yield _checked(data)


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
    startup = check_startup(start)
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

            stdin, stdout = process.stdin, process.stdout
            assert stdin is not None and stdout is not None

            async def send(data: bytes) -> None:
                stdin.write(data + b"\n")
                await stdin.drain()

            try:
                loop = asyncio.get_running_loop()
                async with asyncio.timeout(timeout) as clock:
                    await send(startup)
                    while line := await stdout.readline():
                        try:
                            message = json.loads(line)
                        except ValueError as exc:
                            raise GuestFault(f"Optimizer sandbox wrote a line that is not JSON: {exc}") from exc
                        if not isinstance(message, dict):
                            raise GuestFault("Optimizer sandbox request must be a JSON object")
                        if message.get("operation") == "selected":
                            if "candidate" not in message:
                                raise GuestFault("Optimizer sandbox selected no candidate")
                            if await stdout.read(1) or await process.wait():
                                raise GuestFault("Optimizer sandbox failed after returning its selection")
                            return message["candidate"]
                        # HTTP, Git and the model gateway have their own timeouts.
                        expires = clock.when()
                        assert expires is not None
                        remaining = expires - loop.time()
                        clock.reschedule(None)
                        # A failure here belongs to the host callback (a trial, a grader, a rejected
                        # request) and keeps its own type and message instead of being blamed on the guest.
                        reply = await handle(message)
                        clock.reschedule(loop.time() + remaining)
                        for data in reply_lines(message["operation"], reply):
                            await send(data)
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
