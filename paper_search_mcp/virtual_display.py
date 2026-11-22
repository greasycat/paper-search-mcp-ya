"""Virtual X display (Xvfb) with optional VNC / noVNC access.

Used by :mod:`paper_search_mcp.institutional` to run a *headed* browser on a
machine without a desktop session:

- For downloads, a headed browser in Xvfb looks like a normal desktop browser
  to publisher bot checks, which flag headless Chromium much more often.
- For a manual login (or for solving a CAPTCHA by hand), x11vnc exposes the
  virtual screen, and noVNC (websockify) makes it available in a web browser.

External programs: ``Xvfb`` (required), ``x11vnc`` (for VNC), ``websockify``
plus the noVNC web files (for browser access). On Debian/Ubuntu:
``apt install xvfb x11vnc novnc``; on Arch: ``pacman -S xorg-server-xvfb x11vnc novnc``.

Configuration (environment or .env, ``PAPER_SEARCH_MCP_`` prefix optional):

- ``INSTITUTIONAL_XVFB_SIZE``: screen size, default ``1366x900``.
- ``INSTITUTIONAL_XVFB_DISPLAY``: first display number to try, default ``90``.
- ``INSTITUTIONAL_VNC_HOST``: address VNC/noVNC listen on, default ``127.0.0.1``.
  Only change this behind a firewall or with a password: anyone who can connect
  can control the logged-in browser.
- ``INSTITUTIONAL_VNC_PORT``: first VNC port to try, default ``5900``.
- ``INSTITUTIONAL_NOVNC_PORT``: first noVNC port to try, default ``6080``.
- ``INSTITUTIONAL_VNC_PASSWORD``: optional VNC password.
- ``INSTITUTIONAL_NOVNC_WEB``: path to the noVNC web files (``vnc.html``);
  common install locations are found automatically.
"""

from __future__ import annotations

import asyncio
import logging
import os
import select
import shutil
import socket
import subprocess
import tempfile
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import AsyncIterator, Dict, List, Optional, Tuple

from .config import get_env

logger = logging.getLogger(__name__)

NOVNC_WEB_CANDIDATES = (
    "/usr/share/webapps/novnc",  # Arch
    "/usr/share/novnc",  # Debian / Ubuntu
    "/usr/local/share/novnc",
    "/opt/novnc",
    "/snap/novnc/current/usr/share/novnc",
)

INSTALL_HINT = (
    "Xvfb is not installed. Install it (Debian/Ubuntu: apt install xvfb x11vnc novnc; "
    "Arch: pacman -S xorg-server-xvfb x11vnc novnc)."
)


class VirtualDisplayError(RuntimeError):
    """Raised when the virtual display or VNC server cannot be started."""


@dataclass
class DisplayInfo:
    """Where the browser is shown and how a person can reach it."""

    mode: str  # "headless", "native" or "xvfb"
    display: Optional[str] = None
    width: int = 1366
    height: int = 900
    vnc: Optional[str] = None  # host:port for a VNC viewer
    novnc_url: Optional[str] = None  # URL to open in a web browser
    notes: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)

    def describe(self) -> str:
        if self.mode == "native":
            return "A browser window opened on your desktop."
        if self.mode == "headless":
            return "The browser runs headless (nothing to see)."
        parts = [f"The browser runs in a virtual display {self.display}."]
        if self.novnc_url:
            parts.append(f"Open {self.novnc_url} in a web browser to use it.")
        if self.vnc:
            parts.append(f"Or connect a VNC viewer to {self.vnc}.")
        if not self.vnc and not self.novnc_url:
            parts.append("No VNC server is running, so it cannot be viewed.")
        parts.extend(self.notes)
        return " ".join(parts)


def xvfb_available() -> bool:
    return shutil.which("Xvfb") is not None


def has_native_display() -> bool:
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _screen_size() -> Tuple[int, int]:
    raw = get_env("INSTITUTIONAL_XVFB_SIZE", "1366x900").lower().strip()
    try:
        width, height = (int(part) for part in raw.split("x", 1))
        if width >= 640 and height >= 480:
            return width, height
    except ValueError:
        pass
    logger.warning("Ignoring invalid INSTITUTIONAL_XVFB_SIZE=%r", raw)
    return 1366, 900


def _int_env(name: str, default: int) -> int:
    try:
        return int(get_env(name, str(default)) or default)
    except ValueError:
        return default


def _free_port(host: str, start: int, attempts: int = 50) -> int:
    for port in range(start, start + attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((host, port))
            except OSError:
                continue
            return port
    raise VirtualDisplayError(f"No free port in {start}-{start + attempts - 1} on {host}.")


def _novnc_web_dir() -> Optional[str]:
    configured = get_env("INSTITUTIONAL_NOVNC_WEB", "").strip()
    candidates = [configured] if configured else list(NOVNC_WEB_CANDIDATES)
    for candidate in candidates:
        if candidate and (Path(candidate) / "vnc.html").is_file():
            return candidate
    return None


async def _wait_for_port(host: str, port: int, proc: subprocess.Popen, timeout: float = 10.0) -> bool:
    connect_host = "127.0.0.1" if host in ("0.0.0.0", "") else host
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(connect_host, port), timeout=1)
            writer.close()
            return True
        except (OSError, asyncio.TimeoutError):
            await asyncio.sleep(0.2)
    return False


def _read_display_number(read_fd: int, proc: subprocess.Popen, timeout: float) -> str:
    """Read the display number Xvfb writes to ``-displayfd``."""
    buffer = b""
    remaining = timeout
    while remaining > 0:
        ready, _, _ = select.select([read_fd], [], [], min(0.5, remaining))
        remaining -= 0.5
        if ready:
            chunk = os.read(read_fd, 64)
            if not chunk:
                break
            buffer += chunk
            if b"\n" in buffer:
                return buffer.split(b"\n", 1)[0].decode().strip()
        elif proc.poll() is not None:
            break
    raise VirtualDisplayError("Xvfb did not start (no display number reported).")


def _die_with_parent() -> None:
    """``preexec_fn``: have the kernel SIGTERM this child when its parent dies.

    Xvfb, x11vnc and websockify run in their own sessions, so they would
    otherwise outlive a killed paper-search process (e.g. an agent's command
    that hit a timeout). Linux only; a no-op elsewhere.
    """
    try:
        import ctypes
        import signal

        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        libc.prctl(1, int(signal.SIGTERM), 0, 0, 0)  # PR_SET_PDEATHSIG = 1
    except Exception:
        pass


def _spawn(command: List[str], **kwargs: object) -> subprocess.Popen:
    """Start a helper process tied to our lifetime, with a clean X11 environment."""
    kwargs.setdefault("stdout", subprocess.DEVNULL)
    kwargs.setdefault("stderr", subprocess.DEVNULL)
    kwargs.setdefault("env", _x11_env())
    return subprocess.Popen(  # type: ignore[call-overload]
        command, start_new_session=True, preexec_fn=_die_with_parent, **kwargs
    )


def _display_in_use(number: int) -> bool:
    return Path(f"/tmp/.X{number}-lock").exists() or Path(f"/tmp/.X11-unix/X{number}").exists()


def _x11_env() -> Dict[str, str]:
    """Environment for X11 clients of the virtual display (no Wayland hints)."""
    env = {k: v for k, v in os.environ.items() if k not in ("WAYLAND_DISPLAY", "DISPLAY", "XAUTHORITY")}
    env["XDG_SESSION_TYPE"] = "x11"
    return env


async def _start_xvfb(width: int, height: int, processes: List[Tuple[str, subprocess.Popen]]) -> str:
    """Start Xvfb on a free display number, starting at INSTITUTIONAL_XVFB_DISPLAY (default 90).

    The number is chosen explicitly, never by Xvfb, so a desktop's own X server
    (usually :0 or :1) is never touched.
    """
    first = _int_env("INSTITUTIONAL_XVFB_DISPLAY", 90)
    for number in range(first, first + 50):
        if _display_in_use(number):
            continue
        read_fd, write_fd = os.pipe()
        try:
            proc = _spawn(
                [
                    "Xvfb", f":{number}", "-displayfd", str(write_fd),
                    "-screen", "0", f"{width}x{height}x24",
                    "-nolisten", "tcp", "-dpi", "96",
                ],
                pass_fds=(write_fd,),
            )
            os.close(write_fd)
            write_fd = -1
            try:
                reported = await asyncio.to_thread(_read_display_number, read_fd, proc, 15.0)
            except VirtualDisplayError:
                _stop(proc, "Xvfb")
                continue  # lost a race for this number; try the next one
        finally:
            if write_fd >= 0:
                os.close(write_fd)
            os.close(read_fd)
        processes.append(("Xvfb", proc))
        return reported
    raise VirtualDisplayError(f"No free X display number in :{first}-:{first + 49}.")


def _stop(proc: Optional[subprocess.Popen], name: str) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        logger.warning("%s did not exit; killing it", name)
        proc.kill()
        proc.wait(timeout=5)


@asynccontextmanager
async def xvfb(with_vnc: bool = False) -> AsyncIterator[DisplayInfo]:
    """Start Xvfb (and optionally x11vnc + noVNC); stop them all on exit."""
    if not xvfb_available():
        raise VirtualDisplayError(INSTALL_HINT)

    width, height = _screen_size()
    processes: List[Tuple[str, subprocess.Popen]] = []
    temp_dir = tempfile.mkdtemp(prefix="paper-search-vnc-")

    try:
        number = await _start_xvfb(width, height, processes)
        info = DisplayInfo(mode="xvfb", display=f":{number}", width=width, height=height)
        logger.info("Started Xvfb on %s (%dx%d)", info.display, width, height)

        if with_vnc:
            await _start_vnc(info, processes, temp_dir)

        yield info
    finally:
        for name, proc in reversed(processes):
            _stop(proc, name)
        shutil.rmtree(temp_dir, ignore_errors=True)


async def _start_vnc(info: DisplayInfo, processes: List[Tuple[str, subprocess.Popen]], temp_dir: str) -> None:
    if shutil.which("x11vnc") is None:
        info.notes.append("Install x11vnc to view the virtual display.")
        return

    host = get_env("INSTITUTIONAL_VNC_HOST", "127.0.0.1").strip() or "127.0.0.1"
    vnc_port = _free_port(host, _int_env("INSTITUTIONAL_VNC_PORT", 5900))

    command = [
        "x11vnc", "-display", info.display or "", "-rfbport", str(vnc_port),
        "-listen", host, "-forever", "-shared", "-quiet", "-noxdamage", "-nobell",
    ]
    password = get_env("INSTITUTIONAL_VNC_PASSWORD", "").strip()
    if password:
        # Store the password in a private file so it does not show in `ps`.
        password_file = os.path.join(temp_dir, "passwd")
        subprocess.run(
            ["x11vnc", "-storepasswd", password, password_file],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=_x11_env(),
        )
        os.chmod(password_file, 0o600)
        command += ["-rfbauth", password_file]
    else:
        command.append("-nopw")
        if host not in ("127.0.0.1", "localhost", "::1"):
            info.notes.append(
                "WARNING: VNC listens on a non-local address without a password; "
                "set PAPER_SEARCH_MCP_INSTITUTIONAL_VNC_PASSWORD."
            )

    vnc_proc = _spawn(command)
    processes.append(("x11vnc", vnc_proc))
    if not await _wait_for_port(host, vnc_port, vnc_proc):
        info.notes.append("x11vnc failed to start.")
        return
    info.vnc = f"{host}:{vnc_port}"

    web_dir = _novnc_web_dir()
    if shutil.which("websockify") is None or web_dir is None:
        info.notes.append("Install novnc + websockify to view it in a web browser.")
        return

    novnc_port = _free_port(host, _int_env("INSTITUTIONAL_NOVNC_PORT", 6080))
    novnc_proc = _spawn(["websockify", "--web", web_dir, f"{host}:{novnc_port}", f"{host}:{vnc_port}"])
    processes.append(("websockify", novnc_proc))
    if not await _wait_for_port(host, novnc_port, novnc_proc):
        info.notes.append("noVNC (websockify) failed to start.")
        return
    url_host = "localhost" if host in ("127.0.0.1", "0.0.0.0", "::1") else host
    info.novnc_url = f"http://{url_host}:{novnc_port}/vnc.html?autoconnect=1&resize=scale"
