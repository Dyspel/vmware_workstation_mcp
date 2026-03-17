#!/usr/bin/env python3
"""MCP Server for controlling VMware Workstation on Linux via vmrun."""

from __future__ import annotations

import asyncio
import datetime
import logging
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from mcp.server.fastmcp import FastMCP

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

VMRUN = shutil.which("vmrun") or "/usr/bin/vmrun"
HOST_TYPE = os.environ.get("VMWARE_HOST_TYPE", "ws")

logger = logging.getLogger("vmware-mcp")

mcp = FastMCP(
    "vmware-workstation",
    instructions="Control VMware Workstation VMs via vmrun",
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _run(
    *args: str, timeout: float = 60, check: bool = True
) -> tuple[int, str, str]:
    """Run vmrun with the given arguments.  Returns (returncode, stdout, stderr)."""
    cmd = [VMRUN, "-T", HOST_TYPE, *args]
    logger.debug("exec: %s", " ".join(cmd))
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(
            proc.communicate(), timeout=timeout
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        raise RuntimeError(f"vmrun timed out after {timeout}s: {' '.join(args)}")

    stdout = stdout_b.decode(errors="replace").strip()
    stderr = stderr_b.decode(errors="replace").strip()

    # Strip the harmless libxml warning that vmrun emits
    stderr = re.sub(
        r"Warning: program compiled against libxml \d+ using older \d+\s*", "", stderr
    ).strip()
    stdout = re.sub(
        r"Warning: program compiled against libxml \d+ using older \d+\s*", "", stdout
    ).strip()

    if check and proc.returncode not in (0,):
        detail = stderr or stdout
        raise RuntimeError(f"vmrun {args[0]} failed (rc={proc.returncode}): {detail}")

    return proc.returncode, stdout, stderr


def _resolve_vmx(vmx: str) -> str:
    """Resolve a VMX path — expand ~ and verify the file exists."""
    p = Path(vmx).expanduser().resolve()
    if not p.exists():
        raise FileNotFoundError(f"VMX file not found: {p}")
    return str(p)


def _parse_vmx_config(vmx_path: str) -> dict[str, str]:
    """Parse a .vmx file into a dict of key=value pairs."""
    config: dict[str, str] = {}
    p = Path(vmx_path)
    if not p.exists():
        return config
    for line in p.read_text(errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("!"):
            continue
        if "=" in line:
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip().strip('"')
            config[key] = val
    return config


# ---------------------------------------------------------------------------
# VM Discovery
# ---------------------------------------------------------------------------


async def _find_all_vmx() -> list[str]:
    """Find all .vmx files in common locations."""
    home = Path.home()
    search_dirs = [
        home / "vmware",
        home / "Virtual Machines",
        home / "Desktop",
        home / "Documents",
        Path("/var/lib/vmware"),
    ]
    vmx_files: set[str] = set()
    for d in search_dirs:
        if d.is_dir():
            for vmx in d.rglob("*.vmx"):
                if vmx.is_file():
                    vmx_files.add(str(vmx.resolve()))
    return sorted(vmx_files)


# ---------------------------------------------------------------------------
# Tools — VM Inventory
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_running_vms() -> str:
    """List all currently running VMs.

    Returns the VMX path of each running VM, one per line.
    """
    _, stdout, _ = await _run("list")
    lines = stdout.splitlines()
    # First line is "Total running VMs: N"
    vms = [l.strip() for l in lines[1:] if l.strip()]
    if not vms:
        return "No running VMs."
    result = f"Running VMs ({len(vms)}):\n"
    for vmx in vms:
        cfg = _parse_vmx_config(vmx)
        name = cfg.get("displayName", Path(vmx).stem)
        result += f"  - {name}: {vmx}\n"
    return result


@mcp.tool()
async def list_all_vms() -> str:
    """Discover all VMs on the system by scanning common directories.

    Returns each VM's display name, VMX path, guest OS, and memory.
    """
    vmx_files = await _find_all_vmx()
    if not vmx_files:
        return "No VMs found in common directories."

    # Also get running list for status
    rc, stdout, _ = await _run("list", check=False)
    running = set()
    if rc == 0:
        for line in stdout.splitlines()[1:]:
            line = line.strip()
            if line:
                running.add(line)

    result = f"Found {len(vmx_files)} VM(s):\n"
    for vmx in vmx_files:
        cfg = _parse_vmx_config(vmx)
        name = cfg.get("displayName", Path(vmx).stem)
        guest = cfg.get("guestOS", "unknown")
        mem = cfg.get("memsize", "?")
        status = "RUNNING" if vmx in running else "stopped"
        result += f"  - [{status}] {name} ({guest}, {mem}MB): {vmx}\n"
    return result


@mcp.tool()
async def get_vm_info(vmx: str) -> str:
    """Get detailed information about a VM from its VMX configuration file.

    Args:
        vmx: Path to the .vmx file
    """
    vmx = _resolve_vmx(vmx)
    cfg = _parse_vmx_config(vmx)

    name = cfg.get("displayName", Path(vmx).stem)
    guest_os = cfg.get("guestOS", "unknown")
    mem = cfg.get("memsize", "?")
    cpus = cfg.get("numvcpus", "1")
    cores_per_socket = cfg.get("cpuid.coresPerSocket", "1")
    hw_version = cfg.get("virtualHW.version", "?")

    # Check running state
    rc, stdout, _ = await _run("list", check=False)
    running = vmx in (stdout or "")

    # Check tools state
    tools_state = "unknown"
    rc2, tools_out, tools_err = await _run("checkToolsState", vmx, check=False)
    if rc2 == 0:
        tools_state = tools_out or "unknown"
    else:
        tools_state = tools_out or tools_err or "unknown"

    # Collect disk info
    disks = []
    for key, val in sorted(cfg.items()):
        if key.endswith(".fileName") and val.endswith(".vmdk"):
            controller = key.rsplit(".", 1)[0]
            present = cfg.get(f"{controller}.present", "TRUE")
            if present.upper() == "TRUE":
                disks.append(f"{controller} -> {val}")

    # Collect network adapters
    nics = []
    for key, val in sorted(cfg.items()):
        if re.match(r"ethernet\d+\.connectionType", key):
            idx = key.split(".")[0]
            addr_type = cfg.get(f"{idx}.addressType", "")
            mac = cfg.get(f"{idx}.address", cfg.get(f"{idx}.generatedAddress", ""))
            nics.append(f"{idx}: {val} (mac={mac})")

    info = f"""VM: {name}
Path: {vmx}
Status: {"RUNNING" if running else "stopped"}
Guest OS: {guest_os}
Memory: {mem} MB
vCPUs: {cpus} (cores/socket: {cores_per_socket})
HW Version: {hw_version}
VMware Tools: {tools_state}
Disks: {', '.join(disks) if disks else 'none'}
NICs: {', '.join(nics) if nics else 'none'}"""
    return info


# ---------------------------------------------------------------------------
# Tools — Power Management
# ---------------------------------------------------------------------------


@mcp.tool()
async def start_vm(vmx: str, gui: bool = True) -> str:
    """Power on a VM.

    Args:
        vmx: Path to the .vmx file
        gui: If True, show the VM GUI window; if False, start headless (nogui)
    """
    vmx = _resolve_vmx(vmx)
    mode = "gui" if gui else "nogui"
    await _run("start", vmx, mode, timeout=120)
    return f"VM started: {vmx} (mode={mode})"


@mcp.tool()
async def stop_vm(vmx: str, hard: bool = False) -> str:
    """Power off a VM.

    Args:
        vmx: Path to the .vmx file
        hard: If True, force power off; if False, graceful shutdown (requires VMware Tools)
    """
    vmx = _resolve_vmx(vmx)
    mode = "hard" if hard else "soft"
    await _run("stop", vmx, mode, timeout=120)
    return f"VM stopped: {vmx} (mode={mode})"


@mcp.tool()
async def suspend_vm(vmx: str) -> str:
    """Suspend a VM (save state to disk).

    Args:
        vmx: Path to the .vmx file
    """
    vmx = _resolve_vmx(vmx)
    await _run("suspend", vmx, "soft", timeout=120)
    return f"VM suspended: {vmx}"


@mcp.tool()
async def reset_vm(vmx: str, hard: bool = False) -> str:
    """Reset (reboot) a VM.

    Args:
        vmx: Path to the .vmx file
        hard: If True, force reset; if False, graceful restart
    """
    vmx = _resolve_vmx(vmx)
    mode = "hard" if hard else "soft"
    await _run("reset", vmx, mode, timeout=120)
    return f"VM reset: {vmx} (mode={mode})"


@mcp.tool()
async def pause_vm(vmx: str) -> str:
    """Pause a running VM.

    Args:
        vmx: Path to the .vmx file
    """
    vmx = _resolve_vmx(vmx)
    await _run("pause", vmx)
    return f"VM paused: {vmx}"


@mcp.tool()
async def unpause_vm(vmx: str) -> str:
    """Unpause a paused VM.

    Args:
        vmx: Path to the .vmx file
    """
    vmx = _resolve_vmx(vmx)
    await _run("unpause", vmx)
    return f"VM unpaused: {vmx}"


# ---------------------------------------------------------------------------
# Tools — Snapshots
# ---------------------------------------------------------------------------


@mcp.tool()
async def list_snapshots(vmx: str) -> str:
    """List all snapshots of a VM.

    Args:
        vmx: Path to the .vmx file
    """
    vmx = _resolve_vmx(vmx)
    _, stdout, _ = await _run("listSnapshots", vmx, "showTree")
    return stdout or "No snapshots."


@mcp.tool()
async def create_snapshot(vmx: str, name: str) -> str:
    """Create a snapshot of a VM.

    Args:
        vmx: Path to the .vmx file
        name: Name for the new snapshot
    """
    vmx = _resolve_vmx(vmx)
    await _run("snapshot", vmx, name, timeout=300)
    return f"Snapshot '{name}' created for: {vmx}"


@mcp.tool()
async def revert_to_snapshot(vmx: str, name: str) -> str:
    """Revert a VM to a named snapshot.

    Args:
        vmx: Path to the .vmx file
        name: Name of the snapshot to revert to
    """
    vmx = _resolve_vmx(vmx)
    await _run("revertToSnapshot", vmx, name, timeout=300)
    return f"Reverted to snapshot '{name}': {vmx}"


@mcp.tool()
async def delete_snapshot(vmx: str, name: str) -> str:
    """Delete a snapshot from a VM.

    Args:
        vmx: Path to the .vmx file
        name: Name of the snapshot to delete
    """
    vmx = _resolve_vmx(vmx)
    await _run("deleteSnapshot", vmx, name, timeout=300)
    return f"Snapshot '{name}' deleted from: {vmx}"


# ---------------------------------------------------------------------------
# Tools — Guest Operations (require VMware Tools running in guest)
# ---------------------------------------------------------------------------


@mcp.tool()
async def get_guest_ip(vmx: str) -> str:
    """Get the IP address of a running VM (requires VMware Tools).

    Args:
        vmx: Path to the .vmx file
    """
    vmx = _resolve_vmx(vmx)
    _, stdout, _ = await _run("getGuestIPAddress", vmx, "-wait", timeout=60)
    return f"Guest IP: {stdout}"


@mcp.tool()
async def run_program_in_guest(
    vmx: str,
    guest_user: str,
    guest_password: str,
    program: str,
    args: str = "",
    wait: bool = True,
) -> str:
    """Run a program inside the guest OS (requires VMware Tools).

    Args:
        vmx: Path to the .vmx file
        guest_user: Username in the guest OS
        guest_password: Password in the guest OS
        program: Full path to the program inside the guest
        args: Command-line arguments for the program
        wait: If True, wait for the program to finish; if False, return immediately
    """
    vmx = _resolve_vmx(vmx)
    cmd_args = ["-gu", guest_user, "-gp", guest_password, "runProgramInGuest", vmx]
    if not wait:
        cmd_args.append("-noWait")
    cmd_args.append(program)
    if args:
        cmd_args.append(args)
    _, stdout, stderr = await _run(*cmd_args, timeout=300)
    return stdout or stderr or "Program executed."


@mcp.tool()
async def run_script_in_guest(
    vmx: str,
    guest_user: str,
    guest_password: str,
    interpreter: str,
    script: str,
) -> str:
    """Run a script inside the guest OS (requires VMware Tools).

    Args:
        vmx: Path to the .vmx file
        guest_user: Username in the guest OS
        guest_password: Password in the guest OS
        interpreter: Script interpreter path in the guest (e.g. /bin/bash, cmd.exe)
        script: The script text to execute
    """
    vmx = _resolve_vmx(vmx)
    _, stdout, stderr = await _run(
        "-gu", guest_user, "-gp", guest_password,
        "runScriptInGuest", vmx, interpreter, script,
        timeout=300,
    )
    return stdout or stderr or "Script executed."


@mcp.tool()
async def list_processes_in_guest(
    vmx: str, guest_user: str, guest_password: str
) -> str:
    """List running processes inside the guest OS (requires VMware Tools).

    Args:
        vmx: Path to the .vmx file
        guest_user: Username in the guest OS
        guest_password: Password in the guest OS
    """
    vmx = _resolve_vmx(vmx)
    _, stdout, _ = await _run(
        "-gu", guest_user, "-gp", guest_password,
        "listProcessesInGuest", vmx,
        timeout=60,
    )
    return stdout or "No processes found."


@mcp.tool()
async def kill_process_in_guest(
    vmx: str, guest_user: str, guest_password: str, pid: int
) -> str:
    """Kill a process inside the guest OS by PID (requires VMware Tools).

    Args:
        vmx: Path to the .vmx file
        guest_user: Username in the guest OS
        guest_password: Password in the guest OS
        pid: Process ID to kill
    """
    vmx = _resolve_vmx(vmx)
    await _run(
        "-gu", guest_user, "-gp", guest_password,
        "killProcessInGuest", vmx, str(pid),
    )
    return f"Process {pid} killed."


# ---------------------------------------------------------------------------
# Tools — Guest File Operations
# ---------------------------------------------------------------------------


@mcp.tool()
async def copy_file_to_guest(
    vmx: str,
    guest_user: str,
    guest_password: str,
    host_path: str,
    guest_path: str,
) -> str:
    """Copy a file from the host into the guest OS (requires VMware Tools).

    Args:
        vmx: Path to the .vmx file
        guest_user: Username in the guest OS
        guest_password: Password in the guest OS
        host_path: Source file path on the host
        guest_path: Destination file path inside the guest
    """
    vmx = _resolve_vmx(vmx)
    await _run(
        "-gu", guest_user, "-gp", guest_password,
        "CopyFileFromHostToGuest", vmx, host_path, guest_path,
        timeout=300,
    )
    return f"Copied {host_path} -> guest:{guest_path}"


@mcp.tool()
async def copy_file_from_guest(
    vmx: str,
    guest_user: str,
    guest_password: str,
    guest_path: str,
    host_path: str,
) -> str:
    """Copy a file from the guest OS to the host (requires VMware Tools).

    Args:
        vmx: Path to the .vmx file
        guest_user: Username in the guest OS
        guest_password: Password in the guest OS
        guest_path: Source file path inside the guest
        host_path: Destination file path on the host
    """
    vmx = _resolve_vmx(vmx)
    await _run(
        "-gu", guest_user, "-gp", guest_password,
        "CopyFileFromGuestToHost", vmx, guest_path, host_path,
        timeout=300,
    )
    return f"Copied guest:{guest_path} -> {host_path}"


@mcp.tool()
async def list_directory_in_guest(
    vmx: str, guest_user: str, guest_password: str, guest_path: str
) -> str:
    """List contents of a directory inside the guest OS (requires VMware Tools).

    Args:
        vmx: Path to the .vmx file
        guest_user: Username in the guest OS
        guest_password: Password in the guest OS
        guest_path: Directory path inside the guest
    """
    vmx = _resolve_vmx(vmx)
    _, stdout, _ = await _run(
        "-gu", guest_user, "-gp", guest_password,
        "listDirectoryInGuest", vmx, guest_path,
        timeout=60,
    )
    return stdout or "Empty directory."


@mcp.tool()
async def file_exists_in_guest(
    vmx: str, guest_user: str, guest_password: str, guest_path: str
) -> str:
    """Check if a file or directory exists inside the guest OS (requires VMware Tools).

    Args:
        vmx: Path to the .vmx file
        guest_user: Username in the guest OS
        guest_password: Password in the guest OS
        guest_path: Path to check inside the guest
    """
    vmx = _resolve_vmx(vmx)
    rc, stdout, stderr = await _run(
        "-gu", guest_user, "-gp", guest_password,
        "fileExistsInGuest", vmx, guest_path,
        check=False,
    )
    if rc == 0:
        return f"Exists: {guest_path}"
    return f"Does not exist: {guest_path}"


# ---------------------------------------------------------------------------
# Tools — Shared Folders
# ---------------------------------------------------------------------------


@mcp.tool()
async def add_shared_folder(
    vmx: str, share_name: str, host_path: str, writable: bool = True
) -> str:
    """Add a shared folder between host and guest.

    Args:
        vmx: Path to the .vmx file
        share_name: Name for the shared folder
        host_path: Path on the host to share
        writable: Whether the guest can write to the share
    """
    vmx = _resolve_vmx(vmx)
    await _run("enableSharedFolders", vmx, check=False)
    await _run("addSharedFolder", vmx, share_name, host_path)
    mode = "writable" if writable else "readonly"
    await _run("setSharedFolderState", vmx, share_name, host_path, mode)
    return f"Shared folder '{share_name}' added: {host_path} ({mode})"


@mcp.tool()
async def remove_shared_folder(vmx: str, share_name: str) -> str:
    """Remove a shared folder from a VM.

    Args:
        vmx: Path to the .vmx file
        share_name: Name of the shared folder to remove
    """
    vmx = _resolve_vmx(vmx)
    await _run("removeSharedFolder", vmx, share_name)
    return f"Shared folder '{share_name}' removed."


# ---------------------------------------------------------------------------
# Tools — Cloning
# ---------------------------------------------------------------------------


@mcp.tool()
async def clone_vm(
    vmx: str,
    dest_vmx: str,
    linked: bool = False,
    snapshot: Optional[str] = None,
    clone_name: Optional[str] = None,
) -> str:
    """Clone an existing VM.

    Args:
        vmx: Path to the source .vmx file
        dest_vmx: Path for the new cloned .vmx file
        linked: If True, create a linked clone; if False, create a full clone
        snapshot: Name of the snapshot to clone from (optional)
        clone_name: Display name for the clone (optional)
    """
    vmx = _resolve_vmx(vmx)
    clone_type = "linked" if linked else "full"
    args = ["clone", vmx, dest_vmx, clone_type]
    if snapshot:
        args.append(f"-snapshot={snapshot}")
    if clone_name:
        args.append(f"-cloneName={clone_name}")
    await _run(*args, timeout=600)
    return f"VM cloned: {vmx} -> {dest_vmx} ({clone_type})"


# ---------------------------------------------------------------------------
# Tools — VM Screen Capture
# ---------------------------------------------------------------------------


@mcp.tool()
async def capture_screen(vmx: str) -> str:
    """Capture a screenshot of a running VM's display.

    Saves a PNG screenshot to ~/Desktop/ with a timestamped filename.
    Does NOT require VMware Tools — captures the VMware Workstation window
    directly via X11.

    Args:
        vmx: Path to the .vmx file
    """
    vmx = _resolve_vmx(vmx)
    cfg = _parse_vmx_config(vmx)
    vm_name = cfg.get("displayName", Path(vmx).stem)

    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_name = re.sub(r"[^a-zA-Z0-9_-]", "_", vm_name)
    output_path = str(Path.home() / "Desktop" / f"{safe_name}_{ts}.png")

    # Find the VMware Workstation window by VM display name
    search_title = f"{vm_name} - VMware Workstation"
    proc = await asyncio.create_subprocess_exec(
        "xdotool", "search", "--name", search_title,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_b, _ = await proc.communicate()
    wids = stdout_b.decode().strip().splitlines()
    if not wids:
        raise RuntimeError(
            f"No VMware window found for '{search_title}'. "
            "Is the VM running in GUI mode?"
        )

    wid = wids[0]

    # Capture the window using ImageMagick import
    proc2 = await asyncio.create_subprocess_exec(
        "import", "-window", wid, output_path,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr_b = await proc2.communicate()
    if proc2.returncode != 0:
        raise RuntimeError(
            f"Screenshot failed: {stderr_b.decode().strip()}"
        )

    return output_path


# ---------------------------------------------------------------------------
# Tools — Serial Console (persistent connection with output capture)
# ---------------------------------------------------------------------------

SERIAL_HOST = "127.0.0.1"
SERIAL_PORT = 4321
SERIAL_BUF_MAX = 64 * 1024  # 64 KB ring buffer


class SerialConsole:
    """Persistent serial connection that captures all VM output."""

    def __init__(self) -> None:
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._buf: list[str] = []
        self._buf_len = 0
        self._read_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()
        self._cursor = 0  # tracks read position for read_serial

    @property
    def connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing()

    async def connect(self) -> None:
        if self.connected:
            return
        async with self._lock:
            if self.connected:
                return
            try:
                self._reader, self._writer = await asyncio.wait_for(
                    asyncio.open_connection(SERIAL_HOST, SERIAL_PORT),
                    timeout=5,
                )
            except (ConnectionRefusedError, asyncio.TimeoutError, OSError) as e:
                raise RuntimeError(
                    f"Cannot connect to serial at {SERIAL_HOST}:{SERIAL_PORT}: {e}"
                )
            self._read_task = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        """Background task: continuously read serial output into buffer."""
        try:
            while self._reader and not self._reader.at_eof():
                data = await self._reader.read(4096)
                if not data:
                    break
                text = data.decode("ascii", errors="replace")
                self._buf.append(text)
                self._buf_len += len(text)
                # Trim buffer if it exceeds max
                while self._buf_len > SERIAL_BUF_MAX and self._buf:
                    removed = self._buf.pop(0)
                    self._buf_len -= len(removed)
                    self._cursor = max(0, self._cursor - len(removed))
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            pass
        finally:
            self._writer = None
            self._reader = None

    async def send(self, text: str, press_enter: bool = True) -> None:
        await self.connect()
        assert self._writer is not None
        for ch in text:
            self._writer.write(ch.encode("ascii", errors="replace"))
            await self._writer.drain()
            await asyncio.sleep(0.02)
        if press_enter:
            self._writer.write(b"\r")
            await self._writer.drain()

    def get_output(self, last_n: Optional[int] = None) -> str:
        """Return captured output. If last_n given, return last N chars."""
        full = "".join(self._buf)
        if last_n is not None:
            return full[-last_n:]
        return full

    def get_new_output(self) -> str:
        """Return output captured since the last call to get_new_output."""
        full = "".join(self._buf)
        new = full[self._cursor:]
        self._cursor = len(full)
        return new

    async def disconnect(self) -> None:
        if self._read_task:
            self._read_task.cancel()
            try:
                await self._read_task
            except asyncio.CancelledError:
                pass
        if self._writer and not self._writer.is_closing():
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except Exception:
                pass
        self._writer = None
        self._reader = None


_serial = SerialConsole()


@mcp.tool()
async def send_text(vmx: str, text: str, press_enter: bool = True) -> str:
    """Send text to a running VM's console via serial port.

    The VM must have serial0 configured as a network telnet server
    and the guest OS must poll COM1 for input. After sending, waits
    briefly and returns any new serial output.

    Args:
        vmx: Path to the .vmx file
        text: Text to send to the VM console
        press_enter: If True, send Enter (CR) after the text
    """
    _resolve_vmx(vmx)
    # Mark current position before sending
    _serial.get_new_output()
    await _serial.send(text, press_enter)
    # Wait for response
    await asyncio.sleep(1.0)
    new = _serial.get_new_output()
    return new.strip() if new.strip() else f"Sent: {text}"


@mcp.tool()
async def read_serial(vmx: str, last_n: int = 4096) -> str:
    """Read captured output from the VM's serial console.

    The MCP server maintains a persistent serial connection and
    continuously captures all output. This tool returns from that buffer.

    Args:
        vmx: Path to the .vmx file
        last_n: Return the last N characters of output (default 4096)
    """
    _resolve_vmx(vmx)
    await _serial.connect()
    output = _serial.get_output(last_n=last_n)
    return output.strip() if output.strip() else "(no output yet — waiting for data)"


@mcp.tool()
async def read_new_serial(vmx: str) -> str:
    """Read only NEW output from the VM's serial console since the last read.

    Each call returns output captured since the previous call to this tool.
    Useful for monitoring ongoing VM activity without seeing repeated output.

    Args:
        vmx: Path to the .vmx file
    """
    _resolve_vmx(vmx)
    await _serial.connect()
    new = _serial.get_new_output()
    return new.strip() if new.strip() else "(no new output)"


# ---------------------------------------------------------------------------
# Tools — VMware Tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def install_tools(vmx: str) -> str:
    """Mount the VMware Tools installer in a running VM.

    Args:
        vmx: Path to the .vmx file
    """
    vmx = _resolve_vmx(vmx)
    await _run("installTools", vmx)
    return f"VMware Tools installer mounted in: {vmx}"


@mcp.tool()
async def check_tools_state(vmx: str) -> str:
    """Check the state of VMware Tools in a VM.

    Args:
        vmx: Path to the .vmx file
    """
    vmx = _resolve_vmx(vmx)
    rc, stdout, stderr = await _run("checkToolsState", vmx, check=False)
    state = stdout or stderr or "unknown"
    return f"VMware Tools state: {state}"


# ---------------------------------------------------------------------------
# Tools — Variables
# ---------------------------------------------------------------------------


@mcp.tool()
async def read_variable(
    vmx: str, var_type: str, name: str
) -> str:
    """Read a variable from a VM.

    Args:
        vmx: Path to the .vmx file
        var_type: Variable type — one of: runtimeConfig, guestEnv, guestVar
        name: Variable name to read
    """
    vmx = _resolve_vmx(vmx)
    _, stdout, _ = await _run("readVariable", vmx, var_type, name)
    return f"{var_type}/{name} = {stdout}"


@mcp.tool()
async def write_variable(
    vmx: str, var_type: str, name: str, value: str
) -> str:
    """Write a variable to a VM.

    Args:
        vmx: Path to the .vmx file
        var_type: Variable type — one of: runtimeConfig, guestEnv, guestVar
        name: Variable name to write
        value: Value to set
    """
    vmx = _resolve_vmx(vmx)
    await _run("writeVariable", vmx, var_type, name, value)
    return f"Set {var_type}/{name} = {value}"


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    mcp.run(transport="stdio")
