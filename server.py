#!/usr/bin/env python3
"""
Proxmox VE MCP Server – raw mcp.server / STDIO

Required env vars
-----------------
HOST       Proxmox hostname or IP  e.g. pve.example.com
PORT       API port                e.g. 8006
API_TOKEN  PVE API token           e.g. user@realm!tokenid=xxxxxxxx-…

Optional env vars
-----------------
VERIFY_SSL  1 = verify TLS certificate (default: 0)
TIMEOUT_S   HTTP request timeout in seconds (default: 30)
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
from typing import Any

import httpx
import mcp.server.stdio
import mcp.types as types
from mcp.server import Server

# ── Logging ───────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("proxmox-mcp")


# ── Config ────────────────────────────────────────────────────────────────────

class _Config:
    """Validated configuration loaded once at startup."""

    __slots__ = ("base_url", "auth_header", "verify_ssl", "timeout_s")

    def __init__(self) -> None:
        host = os.environ.get("HOST", "").strip()
        port_s = os.environ.get("PORT", "").strip()
        token = os.environ.get("API_TOKEN", "").strip()

        if not host:
            raise RuntimeError("HOST env var is required")
        if not port_s.isdigit() or not (1 <= int(port_s) <= 65535):
            raise RuntimeError("PORT must be a valid integer 1–65535")
        if not token:
            raise RuntimeError("API_TOKEN env var is required")
        if not re.match(r"^[A-Za-z0-9@._!:=\-]{10,256}$", token):
            raise RuntimeError("API_TOKEN contains unexpected characters")

        self.base_url: str = f"https://{host}:{int(port_s)}/api2/json"
        self.auth_header: dict[str, str] = {
            "Authorization": f"PVEAPIToken={token}"
        }
        self.verify_ssl: bool = os.getenv("VERIFY_SSL", "0") == "1"
        self.timeout_s: float = float(os.getenv("TIMEOUT_S", "30"))


_cfg: _Config | None = None


def _get_cfg() -> _Config:
    global _cfg
    if _cfg is None:
        _cfg = _Config()
    return _cfg


# ── Input validators ──────────────────────────────────────────────────────────

_RE_NODE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
_RE_VMID = re.compile(r"^\d{1,9}$")
_RE_NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,63}$")
_RE_SNAP = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,39}$")
_RE_UPID = re.compile(
    r"^UPID:"
    r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}:"
    r"[0-9A-Fa-f]{8}:"
    r"[0-9A-Fa-f]{8}:"
    r"[0-9A-Fa-f]{8}:"
    r"[a-zA-Z][a-zA-Z0-9]{1,31}:"
    r"[0-9a-zA-Z._-]{0,64}:"
    r"[a-zA-Z0-9@._-]{1,80}:$"
)

_MAX_FILE_BYTES = 1 * 1024 * 1024
_MAX_CMD_ARGS = 64
_MAX_ARG_LEN = 4096


def _vnode(v: Any) -> str:
    s = str(v).strip()
    if not _RE_NODE.match(s):
        raise ValueError(f"Invalid node name: {s!r}")
    return s


def _vvmid(v: Any) -> int:
    s = str(v).strip()
    if not _RE_VMID.match(s):
        raise ValueError(f"VMID must be a numeric string, got: {s!r}")
    val = int(s)
    if not (100 <= val <= 999_999_999):
        raise ValueError(f"VMID {val} is out of valid range 100–999999999")
    return val


def _vname(v: Any, label: str = "name") -> str:
    s = str(v).strip()
    if not _RE_NAME.match(s):
        raise ValueError(f"Invalid {label}: {s!r}")
    return s


def _vsnap(v: Any) -> str:
    s = str(v).strip()
    if not _RE_SNAP.match(s):
        raise ValueError(f"Invalid snapshot name: {s!r}")
    return s


def _vupid(v: Any) -> str:
    s = str(v).strip()
    if not _RE_UPID.match(s):
        raise ValueError(f"Invalid UPID format: {s!r}")
    return s


def _vpath(v: Any) -> str:
    s = str(v)
    if not s.startswith("/"):
        raise ValueError("File path must be absolute (start with /)")
    if "\x00" in s:
        raise ValueError("File path must not contain null bytes")
    if len(s) > 4096:
        raise ValueError("File path is too long (max 4096 chars)")
    for part in re.sub(r"/+", "/", s).split("/"):
        if part == "..":
            raise ValueError("File path must not contain '..' traversal components")
    return s


def _vcmd(v: Any) -> list[str]:
    if not isinstance(v, list):
        raise TypeError("'command' must be a JSON array of strings, not a shell string")
    if not v:
        raise ValueError("'command' must not be empty")
    if len(v) > _MAX_CMD_ARGS:
        raise ValueError(f"'command' has too many arguments (max {_MAX_CMD_ARGS})")
    result: list[str] = []
    for i, arg in enumerate(v):
        if not isinstance(arg, str):
            raise TypeError(f"command[{i}] must be a string, got {type(arg).__name__}")
        if "\x00" in arg:
            raise ValueError(f"command[{i}] must not contain null bytes")
        if len(arg) > _MAX_ARG_LEN:
            raise ValueError(
                f"command[{i}] is too long ({len(arg)} chars, max {_MAX_ARG_LEN})"
            )
        result.append(arg)
    return result


# ── HTTP layer ────────────────────────────────────────────────────────────────

_http: httpx.AsyncClient | None = None


def _client() -> httpx.AsyncClient:
    global _http
    if _http is None:
        cfg = _get_cfg()
        _http = httpx.AsyncClient(
            headers=cfg.auth_header,
            verify=cfg.verify_ssl,
            timeout=cfg.timeout_s,
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
        )
    return _http


def _unwrap(body: Any) -> Any:
    if isinstance(body, dict) and "data" in body:
        return body["data"]
    return body


def _http_error(exc: httpx.HTTPStatusError) -> dict[str, Any]:
    try:
        detail: Any = exc.response.json()
    except Exception:
        detail = exc.response.text
    return {"error": f"HTTP {exc.response.status_code}", "detail": detail}


async def _get(path: str, params: dict[str, Any] | None = None) -> Any:
    try:
        r = await _client().get(f"{_get_cfg().base_url}{path}", params=params or {})
        r.raise_for_status()
        return _unwrap(r.json())
    except httpx.HTTPStatusError as exc:
        return _http_error(exc)
    except Exception as exc:
        logger.warning("GET %s failed: %s", path, exc)
        return {"error": str(exc)}


async def _post(path: str, data: dict[str, Any] | None = None) -> Any:
    try:
        r = await _client().post(f"{_get_cfg().base_url}{path}", data=data)
        r.raise_for_status()
        return _unwrap(r.json())
    except httpx.HTTPStatusError as exc:
        return _http_error(exc)
    except Exception as exc:
        logger.warning("POST %s failed: %s", path, exc)
        return {"error": str(exc)}


async def _post_json(path: str, data: dict[str, Any] | None = None) -> Any:
    try:
        r = await _client().post(f"{_get_cfg().base_url}{path}", json=data or {})
        r.raise_for_status()
        return _unwrap(r.json())
    except httpx.HTTPStatusError as exc:
        return _http_error(exc)
    except Exception as exc:
        logger.warning("POST(json) %s failed: %s", path, exc)
        return {"error": str(exc)}


async def _delete(path: str) -> Any:
    try:
        r = await _client().delete(f"{_get_cfg().base_url}{path}")
        r.raise_for_status()
        return _unwrap(r.json())
    except httpx.HTTPStatusError as exc:
        return _http_error(exc)
    except Exception as exc:
        logger.warning("DELETE %s failed: %s", path, exc)
        return {"error": str(exc)}


def _out(data: Any) -> str:
    return json.dumps(data, indent=2, default=str)


# ── QEMU guest agent helpers ─────────────────────────────────────────────────

def _try_b64_decode(value: str) -> str:
    """Decode base64 if the value is actually base64-encoded, otherwise return as-is.

    The Proxmox REST API sometimes returns out-data/err-data as already-decoded
    plain text (having stripped the base64 from the QEMU GA wire protocol), and
    sometimes returns it still base64-encoded.  We try base64 first; if the
    decoded bytes are valid printable UTF-8 we use them, otherwise we assume the
    value was already plain text.
    """
    try:
        decoded = base64.b64decode(value, validate=True).decode("utf-8")
        # Heuristic: if the decoded result contains mostly printable chars
        # (or common whitespace), it was genuinely base64.  If decoding
        # "root\n" as base64 produces binary garbage, the check catches it.
        if all(c.isprintable() or c in "\n\r\t" for c in decoded):
            return decoded
    except Exception:
        pass
    # Not valid base64 or decoded to garbage — treat as plain text.
    return value


def _decode_exec_result(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {"raw": raw}
    out: dict[str, Any] = {}
    for api_key, out_key in (("out-data", "stdout"), ("err-data", "stderr")):
        raw_val = raw.get(api_key)
        if raw_val:
            out[out_key] = _try_b64_decode(raw_val)
            trunc_key = "out-truncated" if api_key == "out-data" else "err-truncated"
            if raw.get(trunc_key):
                out[f"{out_key}_truncated"] = True
    if "exitcode" in raw:
        out["exitcode"] = raw["exitcode"]
    if "exited" in raw:
        out["exited"] = bool(raw["exited"])
    if "pid" in raw:
        out["pid"] = raw["pid"]
    return out


async def _poll_exec(
    node: str, vmid: int, pid: int, timeout_s: float
) -> dict[str, Any]:
    timeout_s = max(1.0, min(float(timeout_s), 300.0))
    deadline = time.monotonic() + timeout_s
    interval = 0.5
    while time.monotonic() < deadline:
        result = await _get(
            f"/nodes/{node}/qemu/{vmid}/agent/exec-status",
            {"pid": pid},
        )
        if isinstance(result, dict) and "error" in result:
            return result
        if isinstance(result, dict) and result.get("exited"):
            return _decode_exec_result(result)
        await asyncio.sleep(interval)
        interval = min(interval * 1.5, 2.0)
    return {
        "error": "timeout",
        "pid": pid,
        "detail": f"Process did not exit within {timeout_s}s",
    }


# ── Helper: extract argument from call params ────────────────────────────────

def _arg(arguments: dict[str, Any], key: str, default: Any = None, required: bool = False) -> Any:
    val = arguments.get(key, default)
    if required and val is None:
        raise ValueError(f"Missing required argument: {key}")
    return val


# ── Tool definitions ─────────────────────────────────────────────────────────

TOOLS: list[types.Tool] = [
    # Misc
    types.Tool(
        name="proxmox_version",
        description="Get Proxmox VE API version and server build information.",
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    # Cluster
    types.Tool(
        name="proxmox_cluster_status",
        description="Get overall Proxmox cluster status — nodes, quorum, and health.",
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    types.Tool(
        name="proxmox_cluster_resources",
        description="List all resources across the cluster. Optional filter: vm | lxc | node | storage | pool.",
        inputSchema={
            "type": "object",
            "properties": {
                "resource_type": {
                    "type": "string",
                    "description": "Optional filter: vm | lxc | node | storage | pool. Leave empty for all.",
                    "default": "",
                },
            },
            "required": [],
        },
    ),
    types.Tool(
        name="proxmox_cluster_tasks",
        description="List recent cluster-wide tasks from all nodes.",
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    # Nodes
    types.Tool(
        name="proxmox_list_nodes",
        description="List all nodes in the cluster with their status and resource summary.",
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    types.Tool(
        name="proxmox_node_status",
        description="Get detailed status for a node: CPU, memory, swap, uptime, kernel version.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name (e.g. pve)."},
            },
            "required": ["node"],
        },
    ),
    types.Tool(
        name="proxmox_node_services",
        description="List system services on a node (pveproxy, pvedaemon, ceph, etc.).",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
            },
            "required": ["node"],
        },
    ),
    types.Tool(
        name="proxmox_node_rrd",
        description="Get RRD performance data for a node.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "timeframe": {
                    "type": "string",
                    "description": "One of: hour | day | week | month | year.",
                    "default": "hour",
                },
            },
            "required": ["node"],
        },
    ),
    types.Tool(
        name="proxmox_node_tasks",
        description="List recent tasks on a node.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "limit": {
                    "type": "integer",
                    "description": "Max results 1–500 (default 50).",
                    "default": 50,
                },
            },
            "required": ["node"],
        },
    ),
    # Tasks
    types.Tool(
        name="proxmox_task_status",
        description="Get the current status of a task by its UPID.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "upid": {"type": "string", "description": "Proxmox UPID string."},
            },
            "required": ["node", "upid"],
        },
    ),
    types.Tool(
        name="proxmox_task_log",
        description="Get log output for a task.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "upid": {"type": "string", "description": "Task UPID string."},
                "limit": {
                    "type": "integer",
                    "description": "Max log lines 1–10000 (default 100).",
                    "default": 100,
                },
            },
            "required": ["node", "upid"],
        },
    ),
    types.Tool(
        name="proxmox_task_stop",
        description="Stop / cancel a running task.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "upid": {"type": "string", "description": "Task UPID string."},
            },
            "required": ["node", "upid"],
        },
    ),
    # VMs (QEMU/KVM)
    types.Tool(
        name="proxmox_list_vms",
        description="List all QEMU/KVM VMs on a node with status and resource usage.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
            },
            "required": ["node"],
        },
    ),
    types.Tool(
        name="proxmox_vm_status",
        description="Get current runtime status of a VM (running/stopped, CPU%, memory, disk I/O).",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID (integer >= 100)."},
            },
            "required": ["node", "vmid"],
        },
    ),
    types.Tool(
        name="proxmox_vm_config",
        description="Get the hardware configuration of a VM (CPU, memory, disks, NICs, boot order).",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
            },
            "required": ["node", "vmid"],
        },
    ),
    types.Tool(
        name="proxmox_vm_start",
        description="Start a stopped VM. Returns a task UPID to track progress.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
            },
            "required": ["node", "vmid"],
        },
    ),
    types.Tool(
        name="proxmox_vm_stop",
        description="Immediately power-off a VM (equivalent to pulling the power cord). Use proxmox_vm_shutdown for a graceful shutdown.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
            },
            "required": ["node", "vmid"],
        },
    ),
    types.Tool(
        name="proxmox_vm_shutdown",
        description="Gracefully shut down a VM via an ACPI power button event.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
            },
            "required": ["node", "vmid"],
        },
    ),
    types.Tool(
        name="proxmox_vm_reboot",
        description="Gracefully reboot a VM via ACPI.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
            },
            "required": ["node", "vmid"],
        },
    ),
    types.Tool(
        name="proxmox_vm_reset",
        description="Hard-reset a VM (like pressing the physical reset button — no graceful shutdown).",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
            },
            "required": ["node", "vmid"],
        },
    ),
    types.Tool(
        name="proxmox_vm_suspend",
        description="Suspend (pause) a running VM.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
            },
            "required": ["node", "vmid"],
        },
    ),
    types.Tool(
        name="proxmox_vm_resume",
        description="Resume a suspended VM.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
            },
            "required": ["node", "vmid"],
        },
    ),
    types.Tool(
        name="proxmox_vm_snapshot_list",
        description="List all snapshots for a VM.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
            },
            "required": ["node", "vmid"],
        },
    ),
    types.Tool(
        name="proxmox_vm_snapshot_create",
        description="Create a snapshot of a VM. Returns a task UPID.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
                "snapname": {"type": "string", "description": "Snapshot name (alphanumeric, dash, underscore, max 40 chars)."},
                "description": {"type": "string", "description": "Optional human-readable description.", "default": ""},
                "vmstate": {"type": "boolean", "description": "Include RAM state in snapshot.", "default": False},
            },
            "required": ["node", "vmid", "snapname"],
        },
    ),
    types.Tool(
        name="proxmox_vm_snapshot_rollback",
        description="Rollback a VM to a previous snapshot. Returns a task UPID.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
                "snapname": {"type": "string", "description": "Snapshot name to restore."},
            },
            "required": ["node", "vmid", "snapname"],
        },
    ),
    types.Tool(
        name="proxmox_vm_snapshot_delete",
        description="Delete a VM snapshot. Returns a task UPID.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
                "snapname": {"type": "string", "description": "Snapshot name to delete."},
            },
            "required": ["node", "vmid", "snapname"],
        },
    ),
    types.Tool(
        name="proxmox_vm_rrd",
        description="Get RRD performance time-series data for a VM.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
                "timeframe": {
                    "type": "string",
                    "description": "One of: hour | day | week | month | year.",
                    "default": "hour",
                },
            },
            "required": ["node", "vmid"],
        },
    ),
    # QEMU Guest Agent
    types.Tool(
        name="proxmox_vm_agent_ping",
        description="Ping the QEMU guest agent to verify it is running and responsive.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
            },
            "required": ["node", "vmid"],
        },
    ),
    types.Tool(
        name="proxmox_vm_agent_info",
        description="Get QEMU guest agent version and the list of supported commands.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
            },
            "required": ["node", "vmid"],
        },
    ),
    types.Tool(
        name="proxmox_vm_agent_osinfo",
        description="Get OS information from inside the VM via the guest agent (distribution, version, kernel, machine type).",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
            },
            "required": ["node", "vmid"],
        },
    ),
    types.Tool(
        name="proxmox_vm_agent_network",
        description="Get network interfaces and their IP addresses from inside the VM via the guest agent.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
            },
            "required": ["node", "vmid"],
        },
    ),
    types.Tool(
        name="proxmox_vm_agent_fsinfo",
        description="Get filesystem information (mount points, type, usage) from inside the VM.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
            },
            "required": ["node", "vmid"],
        },
    ),
    types.Tool(
        name="proxmox_vm_exec",
        description=(
            "Execute a command inside a VM via the QEMU guest agent (non-blocking). "
            "Returns a PID. Use proxmox_vm_exec_status to poll for the result, "
            "or use proxmox_vm_exec_sync to block until the command finishes. "
            "The command MUST be a JSON array — e.g. [\"ls\", \"-la\", \"/var/log\"]. "
            "No shell is invoked; each element is a distinct argument."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
                "command": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Command and arguments as a JSON array of strings.",
                },
                "stdin": {"type": "string", "description": "Optional string to send as stdin (max 1 MiB).", "default": ""},
            },
            "required": ["node", "vmid", "command"],
        },
    ),
    types.Tool(
        name="proxmox_vm_exec_status",
        description=(
            "Poll the status of a guest exec process started with proxmox_vm_exec. "
            "stdout and stderr are automatically base64-decoded. "
            "Check the 'exited' field; if false the process is still running."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
                "pid": {"type": "integer", "description": "PID returned by proxmox_vm_exec."},
            },
            "required": ["node", "vmid", "pid"],
        },
    ),
    types.Tool(
        name="proxmox_vm_exec_sync",
        description=(
            "Execute a command inside a VM via the QEMU guest agent and wait for it to finish. "
            "Returns decoded stdout, stderr, and exit code in one response. "
            "The command MUST be a JSON array — e.g. [\"systemctl\", \"status\", \"nginx\"]. "
            "No shell is invoked; each element is a distinct argument."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
                "command": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Command and arguments as a JSON array of strings.",
                },
                "stdin": {"type": "string", "description": "Optional stdin string (max 1 MiB).", "default": ""},
                "timeout_s": {
                    "type": "integer",
                    "description": "Seconds to wait before giving up (1–300, default 30).",
                    "default": 30,
                },
            },
            "required": ["node", "vmid", "command"],
        },
    ),
    types.Tool(
        name="proxmox_vm_file_read",
        description="Read a file from inside a VM via the QEMU guest agent.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
                "path": {"type": "string", "description": "Absolute path inside the VM (e.g. /etc/os-release)."},
            },
            "required": ["node", "vmid", "path"],
        },
    ),
    types.Tool(
        name="proxmox_vm_file_write",
        description="Write text content to a file inside a VM via the QEMU guest agent. Max 1 MiB.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "VM ID."},
                "path": {"type": "string", "description": "Absolute path inside the VM (e.g. /tmp/deploy.sh)."},
                "content": {"type": "string", "description": "UTF-8 text to write. Maximum 1 MiB."},
            },
            "required": ["node", "vmid", "path", "content"],
        },
    ),
    # Containers (LXC)
    types.Tool(
        name="proxmox_list_containers",
        description="List all LXC containers on a node.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
            },
            "required": ["node"],
        },
    ),
    types.Tool(
        name="proxmox_container_status",
        description="Get current runtime status of an LXC container.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "Container ID."},
            },
            "required": ["node", "vmid"],
        },
    ),
    types.Tool(
        name="proxmox_container_config",
        description="Get configuration of an LXC container (cores, memory, rootfs, network).",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "Container ID."},
            },
            "required": ["node", "vmid"],
        },
    ),
    types.Tool(
        name="proxmox_container_start",
        description="Start a stopped LXC container.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "Container ID."},
            },
            "required": ["node", "vmid"],
        },
    ),
    types.Tool(
        name="proxmox_container_stop",
        description="Immediately stop an LXC container (forceful, no graceful shutdown).",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "Container ID."},
            },
            "required": ["node", "vmid"],
        },
    ),
    types.Tool(
        name="proxmox_container_shutdown",
        description="Gracefully shut down an LXC container.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "Container ID."},
            },
            "required": ["node", "vmid"],
        },
    ),
    types.Tool(
        name="proxmox_container_reboot",
        description="Reboot an LXC container.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "Container ID."},
            },
            "required": ["node", "vmid"],
        },
    ),
    types.Tool(
        name="proxmox_container_snapshot_list",
        description="List snapshots for an LXC container.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "Container ID."},
            },
            "required": ["node", "vmid"],
        },
    ),
    types.Tool(
        name="proxmox_container_snapshot_create",
        description="Create a snapshot of an LXC container.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "Container ID."},
                "snapname": {"type": "string", "description": "Snapshot name."},
                "description": {"type": "string", "description": "Optional description.", "default": ""},
            },
            "required": ["node", "vmid", "snapname"],
        },
    ),
    types.Tool(
        name="proxmox_container_snapshot_rollback",
        description="Rollback an LXC container to a previous snapshot.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "Container ID."},
                "snapname": {"type": "string", "description": "Snapshot name to restore."},
            },
            "required": ["node", "vmid", "snapname"],
        },
    ),
    types.Tool(
        name="proxmox_container_rrd",
        description="Get RRD performance time-series data for an LXC container.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "vmid": {"type": "integer", "description": "Container ID."},
                "timeframe": {
                    "type": "string",
                    "description": "One of: hour | day | week | month | year.",
                    "default": "hour",
                },
            },
            "required": ["node", "vmid"],
        },
    ),
    # Storage
    types.Tool(
        name="proxmox_list_storage",
        description="List storage pools. If node is provided, lists storage visible from that node. Empty = cluster-wide.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Optional node name.", "default": ""},
            },
            "required": [],
        },
    ),
    types.Tool(
        name="proxmox_storage_content",
        description="List content in a storage pool (disk images, templates, ISOs, backups).",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "storage": {"type": "string", "description": "Storage pool name."},
            },
            "required": ["node", "storage"],
        },
    ),
    types.Tool(
        name="proxmox_storage_status",
        description="Get capacity and usage statistics for a storage pool.",
        inputSchema={
            "type": "object",
            "properties": {
                "node": {"type": "string", "description": "Node name."},
                "storage": {"type": "string", "description": "Storage pool name."},
            },
            "required": ["node", "storage"],
        },
    ),
    # Pools
    types.Tool(
        name="proxmox_list_pools",
        description="List all resource pools in the cluster.",
        inputSchema={"type": "object", "properties": {}, "required": []},
    ),
    types.Tool(
        name="proxmox_pool_status",
        description="Get members and details of a resource pool.",
        inputSchema={
            "type": "object",
            "properties": {
                "poolid": {"type": "string", "description": "Pool name."},
            },
            "required": ["poolid"],
        },
    ),
]


# ── Tool dispatch ─────────────────────────────────────────────────────────────

async def _handle_tool(name: str, arguments: dict[str, Any]) -> str:
    # Misc
    if name == "proxmox_version":
        return _out(await _get("/version"))

    # Cluster
    if name == "proxmox_cluster_status":
        return _out(await _get("/cluster/status"))

    if name == "proxmox_cluster_resources":
        allowed = {"vm", "lxc", "node", "storage", "pool"}
        params: dict[str, Any] = {}
        rt = _arg(arguments, "resource_type", "")
        if rt:
            rt = rt.strip().lower()
            if rt not in allowed:
                return _out({"error": f"resource_type must be one of {sorted(allowed)}"})
            params["type"] = rt
        return _out(await _get("/cluster/resources", params))

    if name == "proxmox_cluster_tasks":
        return _out(await _get("/cluster/tasks"))

    # Nodes
    if name == "proxmox_list_nodes":
        return _out(await _get("/nodes"))

    if name == "proxmox_node_status":
        return _out(await _get(f"/nodes/{_vnode(arguments['node'])}/status"))

    if name == "proxmox_node_services":
        return _out(await _get(f"/nodes/{_vnode(arguments['node'])}/services"))

    if name == "proxmox_node_rrd":
        tf = _arg(arguments, "timeframe", "hour").strip().lower()
        if tf not in {"hour", "day", "week", "month", "year"}:
            return _out({"error": "timeframe must be one of: hour, day, week, month, year"})
        return _out(await _get(f"/nodes/{_vnode(arguments['node'])}/rrddata", {"timeframe": tf}))

    if name == "proxmox_node_tasks":
        limit = max(1, min(500, int(_arg(arguments, "limit", 50))))
        return _out(await _get(f"/nodes/{_vnode(arguments['node'])}/tasks", {"limit": limit}))

    # Tasks
    if name == "proxmox_task_status":
        return _out(await _get(
            f"/nodes/{_vnode(arguments['node'])}/tasks/{_vupid(arguments['upid'])}/status"
        ))

    if name == "proxmox_task_log":
        limit = max(1, min(10_000, int(_arg(arguments, "limit", 100))))
        return _out(await _get(
            f"/nodes/{_vnode(arguments['node'])}/tasks/{_vupid(arguments['upid'])}/log",
            {"limit": limit},
        ))

    if name == "proxmox_task_stop":
        return _out(await _delete(
            f"/nodes/{_vnode(arguments['node'])}/tasks/{_vupid(arguments['upid'])}"
        ))

    # VMs
    if name == "proxmox_list_vms":
        return _out(await _get(f"/nodes/{_vnode(arguments['node'])}/qemu"))

    if name == "proxmox_vm_status":
        return _out(await _get(
            f"/nodes/{_vnode(arguments['node'])}/qemu/{_vvmid(arguments['vmid'])}/status/current"
        ))

    if name == "proxmox_vm_config":
        return _out(await _get(
            f"/nodes/{_vnode(arguments['node'])}/qemu/{_vvmid(arguments['vmid'])}/config"
        ))

    if name == "proxmox_vm_start":
        return _out(await _post(
            f"/nodes/{_vnode(arguments['node'])}/qemu/{_vvmid(arguments['vmid'])}/status/start"
        ))

    if name == "proxmox_vm_stop":
        return _out(await _post(
            f"/nodes/{_vnode(arguments['node'])}/qemu/{_vvmid(arguments['vmid'])}/status/stop"
        ))

    if name == "proxmox_vm_shutdown":
        return _out(await _post(
            f"/nodes/{_vnode(arguments['node'])}/qemu/{_vvmid(arguments['vmid'])}/status/shutdown"
        ))

    if name == "proxmox_vm_reboot":
        return _out(await _post(
            f"/nodes/{_vnode(arguments['node'])}/qemu/{_vvmid(arguments['vmid'])}/status/reboot"
        ))

    if name == "proxmox_vm_reset":
        return _out(await _post(
            f"/nodes/{_vnode(arguments['node'])}/qemu/{_vvmid(arguments['vmid'])}/status/reset"
        ))

    if name == "proxmox_vm_suspend":
        return _out(await _post(
            f"/nodes/{_vnode(arguments['node'])}/qemu/{_vvmid(arguments['vmid'])}/status/suspend"
        ))

    if name == "proxmox_vm_resume":
        return _out(await _post(
            f"/nodes/{_vnode(arguments['node'])}/qemu/{_vvmid(arguments['vmid'])}/status/resume"
        ))

    if name == "proxmox_vm_snapshot_list":
        return _out(await _get(
            f"/nodes/{_vnode(arguments['node'])}/qemu/{_vvmid(arguments['vmid'])}/snapshot"
        ))

    if name == "proxmox_vm_snapshot_create":
        node = _vnode(arguments["node"])
        vmid = _vvmid(arguments["vmid"])
        data: dict[str, Any] = {"snapname": _vsnap(arguments["snapname"])}
        desc = _arg(arguments, "description", "")
        if desc:
            data["description"] = desc[:255]
        if _arg(arguments, "vmstate", False):
            data["vmstate"] = 1
        return _out(await _post(f"/nodes/{node}/qemu/{vmid}/snapshot", data))

    if name == "proxmox_vm_snapshot_rollback":
        return _out(await _post(
            f"/nodes/{_vnode(arguments['node'])}/qemu/{_vvmid(arguments['vmid'])}"
            f"/snapshot/{_vsnap(arguments['snapname'])}/rollback"
        ))

    if name == "proxmox_vm_snapshot_delete":
        return _out(await _delete(
            f"/nodes/{_vnode(arguments['node'])}/qemu/{_vvmid(arguments['vmid'])}"
            f"/snapshot/{_vsnap(arguments['snapname'])}"
        ))

    if name == "proxmox_vm_rrd":
        tf = _arg(arguments, "timeframe", "hour").strip().lower()
        if tf not in {"hour", "day", "week", "month", "year"}:
            return _out({"error": "timeframe must be one of: hour, day, week, month, year"})
        return _out(await _get(
            f"/nodes/{_vnode(arguments['node'])}/qemu/{_vvmid(arguments['vmid'])}/rrddata",
            {"timeframe": tf},
        ))

    # QEMU Guest Agent
    if name == "proxmox_vm_agent_ping":
        result = await _post(
            f"/nodes/{_vnode(arguments['node'])}/qemu/{_vvmid(arguments['vmid'])}/agent/ping"
        )
        return _out(result if result is not None else {"status": "pong"})

    if name == "proxmox_vm_agent_info":
        return _out(await _get(
            f"/nodes/{_vnode(arguments['node'])}/qemu/{_vvmid(arguments['vmid'])}/agent/info"
        ))

    if name == "proxmox_vm_agent_osinfo":
        return _out(await _get(
            f"/nodes/{_vnode(arguments['node'])}/qemu/{_vvmid(arguments['vmid'])}/agent/get-osinfo"
        ))

    if name == "proxmox_vm_agent_network":
        return _out(await _get(
            f"/nodes/{_vnode(arguments['node'])}/qemu/{_vvmid(arguments['vmid'])}/agent/network-get-interfaces"
        ))

    if name == "proxmox_vm_agent_fsinfo":
        return _out(await _get(
            f"/nodes/{_vnode(arguments['node'])}/qemu/{_vvmid(arguments['vmid'])}/agent/get-fsinfo"
        ))

    if name == "proxmox_vm_exec":
        node = _vnode(arguments["node"])
        vmid = _vvmid(arguments["vmid"])
        cmd = _vcmd(arguments["command"])
        data = {"command": cmd}
        stdin_val = _arg(arguments, "stdin", "")
        if stdin_val:
            encoded_stdin = stdin_val.encode("utf-8")
            if len(encoded_stdin) > _MAX_FILE_BYTES:
                return _out({"error": f"stdin exceeds maximum of {_MAX_FILE_BYTES} bytes"})
            data["input-data"] = base64.b64encode(encoded_stdin).decode()
        return _out(await _post_json(f"/nodes/{node}/qemu/{vmid}/agent/exec", data))

    if name == "proxmox_vm_exec_status":
        pid = arguments["pid"]
        if not isinstance(pid, int) or pid < 1:
            return _out({"error": "pid must be a positive integer"})
        node = _vnode(arguments["node"])
        vmid = _vvmid(arguments["vmid"])
        result = await _get(
            f"/nodes/{node}/qemu/{vmid}/agent/exec-status",
            {"pid": pid},
        )
        if isinstance(result, dict) and "error" not in result:
            return _out(_decode_exec_result(result))
        return _out(result)

    if name == "proxmox_vm_exec_sync":
        node = _vnode(arguments["node"])
        vmid = _vvmid(arguments["vmid"])
        cmd = _vcmd(arguments["command"])
        timeout = max(1, min(int(_arg(arguments, "timeout_s", 30)), 300))
        data = {"command": cmd}
        stdin_val = _arg(arguments, "stdin", "")
        if stdin_val:
            encoded_stdin = stdin_val.encode("utf-8")
            if len(encoded_stdin) > _MAX_FILE_BYTES:
                return _out({"error": f"stdin exceeds maximum of {_MAX_FILE_BYTES} bytes"})
            data["input-data"] = base64.b64encode(encoded_stdin).decode()
        start = await _post_json(f"/nodes/{node}/qemu/{vmid}/agent/exec", data)
        if isinstance(start, dict) and "error" in start:
            return _out(start)
        pid = start.get("pid") if isinstance(start, dict) else None
        if not isinstance(pid, int):
            return _out({"error": "Unexpected agent/exec response", "raw": start})
        return _out(await _poll_exec(node, vmid, pid, float(timeout)))

    if name == "proxmox_vm_file_read":
        node = _vnode(arguments["node"])
        vmid = _vvmid(arguments["vmid"])
        fp = _vpath(arguments["path"])
        result = await _get(
            f"/nodes/{node}/qemu/{vmid}/agent/file-read",
            {"file": fp},
        )
        if isinstance(result, dict) and "error" not in result:
            raw_val = result.get("content", "")
            truncated = bool(result.get("truncated", False))
            content = _try_b64_decode(raw_val)
            return _out({"path": fp, "content": content, "truncated": truncated})
        return _out(result)

    if name == "proxmox_vm_file_write":
        node = _vnode(arguments["node"])
        vmid = _vvmid(arguments["vmid"])
        fp = _vpath(arguments["path"])
        raw_bytes = arguments["content"].encode("utf-8")
        if len(raw_bytes) > _MAX_FILE_BYTES:
            return _out({"error": f"content exceeds maximum size of {_MAX_FILE_BYTES} bytes"})
        encoded = base64.b64encode(raw_bytes).decode()
        result = await _post_json(
            f"/nodes/{node}/qemu/{vmid}/agent/file-write",
            {"file": fp, "content": encoded},
        )
        return _out(result if result is not None else {"status": "ok", "path": fp})

    # Containers (LXC)
    if name == "proxmox_list_containers":
        return _out(await _get(f"/nodes/{_vnode(arguments['node'])}/lxc"))

    if name == "proxmox_container_status":
        return _out(await _get(
            f"/nodes/{_vnode(arguments['node'])}/lxc/{_vvmid(arguments['vmid'])}/status/current"
        ))

    if name == "proxmox_container_config":
        return _out(await _get(
            f"/nodes/{_vnode(arguments['node'])}/lxc/{_vvmid(arguments['vmid'])}/config"
        ))

    if name == "proxmox_container_start":
        return _out(await _post(
            f"/nodes/{_vnode(arguments['node'])}/lxc/{_vvmid(arguments['vmid'])}/status/start"
        ))

    if name == "proxmox_container_stop":
        return _out(await _post(
            f"/nodes/{_vnode(arguments['node'])}/lxc/{_vvmid(arguments['vmid'])}/status/stop"
        ))

    if name == "proxmox_container_shutdown":
        return _out(await _post(
            f"/nodes/{_vnode(arguments['node'])}/lxc/{_vvmid(arguments['vmid'])}/status/shutdown"
        ))

    if name == "proxmox_container_reboot":
        return _out(await _post(
            f"/nodes/{_vnode(arguments['node'])}/lxc/{_vvmid(arguments['vmid'])}/status/reboot"
        ))

    if name == "proxmox_container_snapshot_list":
        return _out(await _get(
            f"/nodes/{_vnode(arguments['node'])}/lxc/{_vvmid(arguments['vmid'])}/snapshot"
        ))

    if name == "proxmox_container_snapshot_create":
        node = _vnode(arguments["node"])
        vmid = _vvmid(arguments["vmid"])
        data = {"snapname": _vsnap(arguments["snapname"])}
        desc = _arg(arguments, "description", "")
        if desc:
            data["description"] = desc[:255]
        return _out(await _post(f"/nodes/{node}/lxc/{vmid}/snapshot", data))

    if name == "proxmox_container_snapshot_rollback":
        return _out(await _post(
            f"/nodes/{_vnode(arguments['node'])}/lxc/{_vvmid(arguments['vmid'])}"
            f"/snapshot/{_vsnap(arguments['snapname'])}/rollback"
        ))

    if name == "proxmox_container_rrd":
        tf = _arg(arguments, "timeframe", "hour").strip().lower()
        if tf not in {"hour", "day", "week", "month", "year"}:
            return _out({"error": "timeframe must be one of: hour, day, week, month, year"})
        return _out(await _get(
            f"/nodes/{_vnode(arguments['node'])}/lxc/{_vvmid(arguments['vmid'])}/rrddata",
            {"timeframe": tf},
        ))

    # Storage
    if name == "proxmox_list_storage":
        node = _arg(arguments, "node", "")
        if node:
            return _out(await _get(f"/nodes/{_vnode(node)}/storage"))
        return _out(await _get("/storage"))

    if name == "proxmox_storage_content":
        return _out(await _get(
            f"/nodes/{_vnode(arguments['node'])}/storage/{_vname(arguments['storage'], 'storage')}/content"
        ))

    if name == "proxmox_storage_status":
        return _out(await _get(
            f"/nodes/{_vnode(arguments['node'])}/storage/{_vname(arguments['storage'], 'storage')}/status"
        ))

    # Pools
    if name == "proxmox_list_pools":
        return _out(await _get("/pools"))

    if name == "proxmox_pool_status":
        return _out(await _get(f"/pools/{_vname(arguments['poolid'], 'pool')}"))

    raise ValueError(f"Unknown tool: {name}")


# ── MCP Server setup ─────────────────────────────────────────────────────────

server = Server("proxmox-mcp")


@server.list_tools()
async def list_tools() -> list[types.Tool]:
    return TOOLS


@server.call_tool()
async def call_tool(name: str, arguments: dict[str, Any] | None) -> list[types.TextContent]:
    try:
        result = await _handle_tool(name, arguments or {})
        return [types.TextContent(type="text", text=result)]
    except (ValueError, TypeError) as exc:
        return [types.TextContent(type="text", text=_out({"error": str(exc)}))]
    except Exception as exc:
        logger.exception("Tool %s failed", name)
        return [types.TextContent(type="text", text=_out({"error": str(exc)}))]


# ── Entry point ───────────────────────────────────────────────────────────────

async def main() -> None:
    async with mcp.server.stdio.stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )


if __name__ == "__main__":
    asyncio.run(main())
