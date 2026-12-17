"""Fetch pinned optimizer sources and run them in a Docker sandbox whose only channel to the host is stdin/stdout."""

import asyncio
import json
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path
from uuid import uuid4

from rsi_platform.infrastructure.progress import progress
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


def _docker(*args: str, timeout: int = 15, payload: bytes | None = None) -> str:
    try:
        result = subprocess.run(["docker", *args], input=payload, capture_output=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise InfrastructureError("未找到 docker 命令，请安装 Docker 并检查 PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise InfrastructureError(f"docker {args[0]} 超过 {timeout} 秒，请检查 Docker 服务和镜像源") from exc
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip().splitlines()
        reason = detail[-1][:300] if detail else f"exit {result.returncode}"
        raise InfrastructureError(f"docker {args[0]} failed: {reason}")
    return result.stdout.decode().strip()


def build_image(dockerfile: bytes) -> str:
    # No checkout or local credentials are sent as the Docker build context.
    progress("准备算法镜像，复用 Docker 构建缓存")
    image = _docker("build", "--quiet", "-", payload=dockerfile, timeout=600)
    if not image.startswith("sha256:"):
        raise InfrastructureError("Docker 构建未返回本地镜像 ID，请检查构建器是否将镜像加载到本机")
    return image


def require_image(optimizer) -> None:
    image = optimizer.image
    try:
        _docker("image", "inspect", "--format", "{{.Id}}", image)
    except InfrastructureError as exc:
        if not any(reason in str(exc).lower() for reason in ("no such image", "no such object")):
            raise
        if "@sha256:" not in image:
            raise InfrastructureError(f"本地缺少镜像 {image}，请用 docker load 导入或核对 sandbox_image") from exc
        progress("拉取固定版本镜像 %s", image)
        _docker("pull", "--quiet", image, timeout=600)
        _docker("image", "inspect", "--format", "{{.Id}}", image)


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
    cache = Path.home() / ".cache" / "rsi-platform" / "sandbox"
    cache.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rsi-author-source-", dir=cache) as directory:
        pinned = Path(directory) / "author.tar.gz"
        shutil.copyfile(source, pinned)
        optimizer.verify_source(pinned)
        pinned.chmod(0o444)
        adapters = Path(directory) / "adapters"
        adapters.mkdir(mode=0o755)
        for filename, packaged in optimizer.guest_files().items():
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
