"""
Installable devmem/UIO reader using JSON-RPC over SSH.

The client streams this same file to the remote Python interpreter. The remote
side does not need this package installed; it only needs Python and access to
the requested device.
"""

from __future__ import annotations

import argparse
import getpass
import json
import mmap
import os
import platform
import re
import select
import shlex
import struct
import subprocess
import sys
import time
import traceback
from dataclasses import dataclass
from typing import Any, BinaryIO, Callable, Dict, List, Optional


BOOTSTRAP = r"""
import sys
n = int(sys.stdin.buffer.readline())
code = sys.stdin.buffer.read(n)
sys.argv = ["devmem_rpc.rpc", "--server"]
exec(compile(code, "<devmem-rpc-over-ssh>", "exec"), {"__name__": "__main__"})
"""


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class RpcProtocolError(Exception):
    pass


class JsonRpcPeer:
    def __init__(self, reader: BinaryIO, writer: BinaryIO) -> None:
        self.reader = reader
        self.writer = writer
        self.next_id = 1

    def send(self, obj: Dict[str, Any]) -> None:
        line = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
        self.writer.write(line.encode("utf-8") + b"\n")
        self.writer.flush()

    def recv(self, timeout: Optional[float] = None) -> Dict[str, Any]:
        if timeout is not None:
            ready, _, _ = select.select([self.reader], [], [], timeout)
            if not ready:
                raise TimeoutError("timed out waiting for RPC message")
        line = self.reader.readline()
        if not line:
            raise EOFError("RPC channel closed")
        try:
            obj = json.loads(line.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise RpcProtocolError(
                "non-JSON data appeared on the RPC channel: "
                + repr(line.decode("utf-8", errors="replace"))
            ) from exc
        if not isinstance(obj, dict):
            raise RpcProtocolError("RPC message must be a JSON object")
        return obj

    def call(self, method: str, params: Any = None, timeout: Optional[float] = None) -> Any:
        request_id = self.next_id
        self.next_id += 1
        request: Dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
        }
        if params is not None:
            request["params"] = params
        self.send(request)

        deadline = time.monotonic() + timeout if timeout is not None else None
        while True:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            if deadline is not None and remaining <= 0:
                raise TimeoutError("timed out waiting for matching RPC response")
            response = self.recv(remaining)
            if response.get("id") != request_id:
                continue
            if "error" in response:
                err = response["error"]
                if isinstance(err, dict):
                    raise RpcError(
                        int(err.get("code", -32000)),
                        str(err.get("message", "remote error")),
                        err.get("data"),
                    )
                raise RpcError(-32000, str(err))
            return response.get("result")


def protect_stdout_for_protocol() -> BinaryIO:
    protocol_stdout = os.fdopen(os.dup(1), "wb", buffering=0)
    os.dup2(2, 1)
    sys.stdout = os.fdopen(1, "w", buffering=1, encoding="utf-8", errors="replace")
    return protocol_stdout


def parse_int(value: Any) -> int:
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        return int(value, 0)
    raise RpcError(-32602, "expected integer or integer string")


ACCESS_WIDTHS = {
    "byte": 1,
    "word": 2,
    "dword": 4,
}


def access_width_bytes(width: Any) -> int:
    if isinstance(width, int):
        if width in (1, 2, 4):
            return width
    if isinstance(width, str):
        key = width.lower()
        if key in ACCESS_WIDTHS:
            return ACCESS_WIDTHS[key]
        parsed = int(width, 0) if key.isdigit() or key.startswith("0x") else None
        if parsed in (1, 2, 4):
            return parsed
    raise RpcError(-32602, "access width must be byte, word, dword, 1, 2, or 4")


def access_width_name(width_bytes: int) -> str:
    for name, size in ACCESS_WIDTHS.items():
        if size == width_bytes:
            return name
    raise AssertionError("invalid access width")


def require_aligned(offset: int, width_bytes: int) -> None:
    if offset % width_bytes != 0:
        raise RpcError(
            -32602,
            f"{access_width_name(width_bytes)} access requires offset alignment of {width_bytes} bytes",
        )


def decode_values(data: bytes, width_bytes: int) -> List[int]:
    if width_bytes == 1:
        return list(data)
    if width_bytes == 2:
        return list(struct.unpack("<" + "H" * (len(data) // 2), data))
    if width_bytes == 4:
        return list(struct.unpack("<" + "I" * (len(data) // 4), data))
    raise AssertionError("invalid access width")


def encode_values(values: Any, width_bytes: int) -> bytes:
    if isinstance(values, int):
        normalized = [values]
    elif isinstance(values, list):
        normalized = [parse_int(value) for value in values]
    else:
        raise RpcError(-32602, "write values must be an integer or list of integers")

    max_value = (1 << (width_bytes * 8)) - 1
    for value in normalized:
        if value < 0 or value > max_value:
            raise RpcError(
                -32602,
                f"value 0x{value:x} does not fit in {access_width_name(width_bytes)}",
            )

    if width_bytes == 1:
        return bytes(normalized)
    if width_bytes == 2:
        return struct.pack("<" + "H" * len(normalized), *normalized)
    if width_bytes == 4:
        return struct.pack("<" + "I" * len(normalized), *normalized)
    raise AssertionError("invalid access width")


def uio_index_from_path(path: str) -> int:
    match = re.search(r"uio(\d+)$", path)
    if not match:
        raise RpcError(-32602, f"cannot determine UIO index from path: {path}")
    return int(match.group(1))


def read_uio_map_size(uio_index: int, map_index: int) -> int:
    size_path = f"/sys/class/uio/uio{uio_index}/maps/map{map_index}/size"
    with open(size_path, "r", encoding="ascii") as fh:
        return int(fh.read().strip(), 0)


@dataclass
class MappingHandle:
    handle_id: int
    kind: str
    path: str
    fd: int
    mapping: mmap.mmap
    size: int
    base: int = 0
    map_index: int = 0
    map_offset: int = 0
    page_delta: int = 0

    def info(self) -> Dict[str, Any]:
        return {
            "handle": self.handle_id,
            "kind": self.kind,
            "path": self.path,
            "size": self.size,
            "base": self.base,
            "map_index": self.map_index,
            "map_offset": self.map_offset,
            "page_delta": self.page_delta,
        }

    def close(self) -> None:
        self.mapping.close()
        os.close(self.fd)


class DeviceManager:
    def __init__(self) -> None:
        self.next_handle = 1
        self.handles: Dict[int, MappingHandle] = {}

    def open(self, params: Any) -> Dict[str, Any]:
        if not isinstance(params, dict):
            raise RpcError(-32602, "open expects object params")
        kind = str(params.get("kind", "")).lower()
        if kind == "mem":
            handle = self.open_mem(params)
        elif kind == "uio":
            handle = self.open_uio(params)
        else:
            raise RpcError(-32602, "kind must be 'mem' or 'uio'")
        self.handles[handle.handle_id] = handle
        return handle.info()

    def open_mem(self, params: Dict[str, Any]) -> MappingHandle:
        path = str(params.get("path", "/dev/mem"))
        base = parse_int(params["base"])
        size = parse_int(params["size"])
        if size <= 0:
            raise RpcError(-32602, "size must be greater than zero")

        page_size = mmap.PAGESIZE
        map_offset = base - (base % page_size)
        page_delta = base - map_offset
        map_size = page_delta + size
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_SYNC", 0))
        try:
            mapping = mmap.mmap(fd, map_size, mmap.MAP_SHARED, mmap.PROT_READ, offset=map_offset)
        except Exception:
            os.close(fd)
            raise
        return self.new_handle("mem", path, fd, mapping, size, base, 0, map_offset, page_delta)

    def open_uio(self, params: Dict[str, Any]) -> MappingHandle:
        path = str(params.get("path", ""))
        if not path:
            uio_index = parse_int(params.get("uio", 0))
            path = f"/dev/uio{uio_index}"
        else:
            uio_index = uio_index_from_path(path)
        map_index = parse_int(params.get("map", 0))
        size = read_uio_map_size(uio_index, map_index)
        if size <= 0:
            raise RpcError(-32000, f"UIO map size is not positive: {size}")

        # Linux UIO maps mapN by passing N * page_size as mmap offset.
        map_offset = map_index * mmap.PAGESIZE
        fd = os.open(path, os.O_RDONLY)
        try:
            mapping = mmap.mmap(fd, size, mmap.MAP_SHARED, mmap.PROT_READ, offset=map_offset)
        except Exception:
            os.close(fd)
            raise
        return self.new_handle("uio", path, fd, mapping, size, 0, map_index, map_offset, 0)

    def new_handle(
        self,
        kind: str,
        path: str,
        fd: int,
        mapping: mmap.mmap,
        size: int,
        base: int,
        map_index: int,
        map_offset: int,
        page_delta: int,
    ) -> MappingHandle:
        handle = MappingHandle(
            handle_id=self.next_handle,
            kind=kind,
            path=path,
            fd=fd,
            mapping=mapping,
            size=size,
            base=base,
            map_index=map_index,
            map_offset=map_offset,
            page_delta=page_delta,
        )
        self.next_handle += 1
        return handle

    def read(self, params: Any) -> Dict[str, Any]:
        if not isinstance(params, dict):
            raise RpcError(-32602, "read expects object params")
        handle_id = parse_int(params["handle"])
        offset = parse_int(params.get("offset", 0))
        length = parse_int(params["length"])
        if length < 0:
            raise RpcError(-32602, "length must be non-negative")
        handle = self.handles.get(handle_id)
        if handle is None:
            raise RpcError(-32602, f"unknown handle: {handle_id}")
        if offset < 0 or offset + length > handle.size:
            raise RpcError(-32602, "read range is outside mapping")

        handle.mapping.seek(handle.page_delta + offset)
        data = handle.mapping.read(length)
        return {
            "handle": handle_id,
            "offset": offset,
            "length": length,
            "data_hex": data.hex(),
        }

    def read_access(self, params: Any) -> Dict[str, Any]:
        if not isinstance(params, dict):
            raise RpcError(-32602, "read_access expects object params")
        handle_id = parse_int(params["handle"])
        offset = parse_int(params.get("offset", 0))
        count = parse_int(params.get("count", 1))
        width_bytes = access_width_bytes(params.get("width", "dword"))
        if count < 0:
            raise RpcError(-32602, "count must be non-negative")
        require_aligned(offset, width_bytes)

        raw = self.read(
            {
                "handle": handle_id,
                "offset": offset,
                "length": width_bytes * count,
            }
        )
        data = bytes.fromhex(raw["data_hex"])
        return {
            "handle": handle_id,
            "offset": offset,
            "count": count,
            "width": access_width_name(width_bytes),
            "width_bytes": width_bytes,
            "data_hex": raw["data_hex"],
            "values": decode_values(data, width_bytes),
        }

    def write_access(self, params: Any) -> Dict[str, Any]:
        if not isinstance(params, dict):
            raise RpcError(-32602, "write_access expects object params")
        offset = parse_int(params.get("offset", 0))
        width_bytes = access_width_bytes(params.get("width", "dword"))
        require_aligned(offset, width_bytes)

        # Keep encode validation here so client/server agree on byte layout now,
        # even though actual device writes are intentionally disabled.
        encode_values(params.get("values"), width_bytes)
        raise RpcError(-32601, "device writes are not implemented yet")

    def close(self, params: Any) -> Dict[str, Any]:
        if not isinstance(params, dict):
            raise RpcError(-32602, "close expects object params")
        handle_id = parse_int(params["handle"])
        handle = self.handles.pop(handle_id, None)
        if handle is None:
            raise RpcError(-32602, f"unknown handle: {handle_id}")
        handle.close()
        return {"closed": handle_id}

    def close_all(self) -> None:
        for handle in list(self.handles.values()):
            handle.close()
        self.handles.clear()


DEVICE_MANAGER = DeviceManager()


def api_ping(params: Any) -> Dict[str, Any]:
    return {"ok": True}


def api_info(params: Any) -> Dict[str, Any]:
    return {
        "cwd": os.getcwd(),
        "executable": sys.executable,
        "hostname": platform.node(),
        "platform": platform.platform(),
        "python": sys.version,
        "user": getpass.getuser(),
    }


API: Dict[str, Callable[[Any], Any]] = {
    "ping": api_ping,
    "info": api_info,
    "open": DEVICE_MANAGER.open,
    "read": DEVICE_MANAGER.read,
    "read_access": DEVICE_MANAGER.read_access,
    "write_access": DEVICE_MANAGER.write_access,
    "close": DEVICE_MANAGER.close,
}


class RpcServer:
    def __init__(self) -> None:
        self.peer = JsonRpcPeer(sys.stdin.buffer, protect_stdout_for_protocol())

    def handle_request(self, request: Dict[str, Any]) -> bool:
        request_id = request.get("id")
        try:
            method = request.get("method")
            if request.get("jsonrpc") != "2.0" or not isinstance(method, str):
                raise RpcError(-32600, "invalid JSON RPC request")
            if method == "shutdown":
                DEVICE_MANAGER.close_all()
                self.peer.send({"jsonrpc": "2.0", "id": request_id, "result": "bye"})
                return False
            if method not in API:
                raise RpcError(-32601, f"unknown method: {method}")
            self.peer.send({"jsonrpc": "2.0", "id": request_id, "result": API[method](request.get("params"))})
        except RpcError as exc:
            self.peer.send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": exc.code, "message": exc.message, "data": exc.data},
                }
            )
        except Exception as exc:
            self.peer.send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {
                        "code": -32000,
                        "message": str(exc),
                        "data": traceback.format_exc(),
                    },
                }
            )
        return True

    def run(self) -> int:
        print("devmem-rpc server started", file=sys.stderr, flush=True)
        while True:
            try:
                request = self.peer.recv()
            except EOFError:
                DEVICE_MANAGER.close_all()
                return 0
            if not self.handle_request(request):
                return 0


@dataclass
class ClientConnection:
    peer: JsonRpcPeer
    process: subprocess.Popen

    def close(self) -> None:
        try:
            self.peer.call("shutdown", timeout=2.0)
        except Exception:
            pass
        try:
            if self.process.stdin:
                self.process.stdin.close()
        except Exception:
            pass
        try:
            self.process.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=1.0)


def read_own_source() -> bytes:
    with open(__file__, "rb") as fh:
        return fh.read()


def stream_source(process: subprocess.Popen) -> None:
    assert process.stdin is not None
    source = read_own_source()
    process.stdin.write(str(len(source)).encode("ascii") + b"\n")
    process.stdin.write(source)
    process.stdin.flush()


def shutil_which(name: str) -> Optional[str]:
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        candidate = os.path.join(directory, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def build_ssh_command(args: argparse.Namespace) -> List[str]:
    target = f"{args.user}@{args.host}" if args.user else args.host
    remote_python = shlex.quote(args.remote_python)
    if args.sudo:
        remote_python = "sudo -n " + remote_python
    remote_command = remote_python + " -u -c " + shlex.quote(BOOTSTRAP.strip())

    command: List[str] = ["ssh"]
    for option in args.ssh_option:
        command.extend(["-o", option])
    if args.port:
        command.extend(["-p", str(args.port)])
    command.extend([target, remote_command])
    if args.password:
        command = ["sshpass", "-e", *command]
    return command


def connect(args: argparse.Namespace) -> ClientConnection:
    if args.ask_password and not args.password:
        args.password = getpass.getpass("SSH password: ")
    if args.password and not shutil_which("sshpass"):
        raise SystemExit("--password and --ask-password require sshpass")
    command = build_ssh_command(args)
    if args.show_ssh_command:
        print("SSH command:", " ".join(shlex.quote(part) for part in command), file=sys.stderr)
    process = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=None,
        env={**os.environ, "SSHPASS": args.password} if args.password else None,
    )
    assert process.stdout is not None
    stream_source(process)
    return ClientConnection(JsonRpcPeer(process.stdout, process.stdin), process)


def print_json(value: Any) -> None:
    print(json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False))


def open_params_from_args(args: argparse.Namespace) -> Dict[str, Any]:
    if args.command in ("open-uio", "read-uio"):
        params: Dict[str, Any] = {"kind": "uio", "map": args.map}
        if args.path:
            params["path"] = args.path
        else:
            params["uio"] = args.uio
        return params
    if args.command in ("open-mem", "read-mem"):
        return {
            "kind": "mem",
            "path": args.path or "/dev/mem",
            "base": args.base,
            "size": args.size,
        }
    raise AssertionError("not an open/read command")


def run_info(args: argparse.Namespace) -> int:
    conn = connect(args)
    try:
        print_json(conn.peer.call("info", timeout=args.timeout))
        return 0
    finally:
        conn.close()


def run_open(args: argparse.Namespace) -> int:
    conn = connect(args)
    try:
        print_json(conn.peer.call("open", open_params_from_args(args), timeout=args.timeout))
        return 0
    finally:
        conn.close()


def run_read(args: argparse.Namespace) -> int:
    conn = connect(args)
    try:
        opened = conn.peer.call("open", open_params_from_args(args), timeout=args.timeout)
        if args.command in ("read-uio", "read-mem"):
            result = conn.peer.call(
                "read_access",
                {
                    "handle": opened["handle"],
                    "offset": args.offset,
                    "count": args.count,
                    "width": args.width,
                },
                timeout=args.timeout,
            )
        else:
            raise AssertionError("not a read command")
        result["open"] = opened
        print_json(result)
        return 0
    finally:
        conn.close()


def positive_int(text: str) -> int:
    value = int(text, 0)
    if value < 0:
        raise argparse.ArgumentTypeError("value must be non-negative")
    return value


def add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("host", help="SSH host")
    parser.add_argument("--user", help="SSH username")
    parser.add_argument("--password", help="SSH password, passed via sshpass")
    parser.add_argument("--ask-password", action="store_true", help="prompt for SSH password")
    parser.add_argument("--port", type=int, help="SSH port")
    parser.add_argument("--ssh-option", action="append", default=[], metavar="KEY=VALUE")
    parser.add_argument("--remote-python", default="python3")
    parser.add_argument("--sudo", action="store_true", help="run remote Python through sudo -n")
    parser.add_argument("--show-ssh-command", action="store_true")
    parser.add_argument("--timeout", type=float, default=10.0)


def add_access_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--offset", type=positive_int, default=0)
    parser.add_argument(
        "--width",
        choices=("byte", "word", "dword"),
        default="dword",
        help="access width, default: dword",
    )
    parser.add_argument("--count", type=positive_int, default=1, help="number of accesses")


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Remote devmem/UIO reader over SSH JSON-RPC.")
    parser.add_argument("--server", action="store_true", help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command")

    info = sub.add_parser("info", help="show remote Python/platform info")
    add_common(info)

    open_uio = sub.add_parser("open-uio", help="open /dev/uioX and report map size")
    add_common(open_uio)
    open_uio.add_argument("--uio", type=positive_int, default=0)
    open_uio.add_argument("--map", type=positive_int, default=0)
    open_uio.add_argument("--path")

    read_uio = sub.add_parser("read-uio", help="open /dev/uioX, read bytes, close")
    add_common(read_uio)
    read_uio.add_argument("--uio", type=positive_int, default=0)
    read_uio.add_argument("--map", type=positive_int, default=0)
    read_uio.add_argument("--path")
    add_access_args(read_uio)

    open_mem = sub.add_parser("open-mem", help="open /dev/mem and report mapping")
    add_common(open_mem)
    open_mem.add_argument("--path")
    open_mem.add_argument("--base", type=positive_int, required=True)
    open_mem.add_argument("--size", type=positive_int, required=True)

    read_mem = sub.add_parser("read-mem", help="open /dev/mem, read bytes, close")
    add_common(read_mem)
    read_mem.add_argument("--path")
    read_mem.add_argument("--base", type=positive_int, required=True)
    read_mem.add_argument("--size", type=positive_int, required=True)
    add_access_args(read_mem)

    args = parser.parse_args(argv)
    if not args.server and not args.command:
        parser.error("choose a command")
    return args


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.server:
        return RpcServer().run()
    if args.command == "info":
        return run_info(args)
    if args.command in ("open-uio", "open-mem"):
        return run_open(args)
    if args.command in ("read-uio", "read-mem"):
        return run_read(args)
    raise AssertionError("unreachable")


if __name__ == "__main__":
    raise SystemExit(main())
