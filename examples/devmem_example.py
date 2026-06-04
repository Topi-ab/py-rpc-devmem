"""
Example client for devmem-rpc.

This file shows how an application can use the devmem_rpc API directly instead
of shelling out to the `devmem-rpc` command-line tool.

The example assumes a memory-mapped register block exposed through Linux UIO,
for example /dev/uio4. It opens the UIO map on the remote machine, asks the
RPC server to perform width-aware reads, and prints the integer values returned
by the API.

No writes are performed.
"""

from __future__ import annotations

import argparse
import json
import time
from dataclasses import dataclass
from typing import Any, Dict, List

from devmem_rpc import rpc


@dataclass
class SshTarget:
    """Connection settings required by devmem_rpc.rpc.connect."""

    host: str
    user: str
    password: str
    ask_password: bool
    port: int
    ssh_option: List[str]
    remote_python: str
    sudo: bool
    show_ssh_command: bool

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> "SshTarget":
        return cls(
            host=args.host,
            user=args.user,
            password=args.password,
            ask_password=args.ask_password,
            port=args.port,
            ssh_option=args.ssh_option,
            remote_python=args.remote_python,
            sudo=args.sudo,
            show_ssh_command=args.show_ssh_command,
        )

    def to_rpc_args(self) -> argparse.Namespace:
        return argparse.Namespace(
            host=self.host,
            user=self.user,
            password=self.password,
            ask_password=self.ask_password,
            port=self.port,
            ssh_option=self.ssh_option,
            remote_python=self.remote_python,
            sudo=self.sudo,
            show_ssh_command=self.show_ssh_command,
        )


@dataclass
class UioReadRequest:
    """Application-level request for a UIO register read."""

    uio: int
    map_index: int
    offset: int
    width: str
    count: int
    perf: bool
    perf_duration: float

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> "UioReadRequest":
        width = "dword" if args.perf else args.width
        count = 16 if args.perf else args.count
        return cls(
            uio=args.uio,
            map_index=args.map,
            offset=args.offset,
            width=width,
            count=count,
            perf=args.perf,
            perf_duration=args.perf_duration,
        )

    @property
    def width_bytes(self) -> int:
        return rpc.access_width_bytes(self.width)

    @property
    def byte_length(self) -> int:
        return self.count * self.width_bytes


class RegisterFormatter:
    """Presentation-only helper for lab/debug output."""

    @staticmethod
    def print_register_dump(offset: int, width_bytes: int, values: List[int]) -> None:
        """Print decoded register values with byte offsets.

        The RPC layer has already performed little-endian byte/word/dword
        decoding. This method only formats integer values for human-readable
        debug output.
        """

        digits = width_bytes * 2
        for index, value in enumerate(values):
            absolute_offset = offset + index * width_bytes
            print(f"0x{absolute_offset:04x}: 0x{value:0{digits}x}")


class UioRegisterClient:
    """Thin application client over the devmem_rpc JSON-RPC API."""

    def __init__(self, target: SshTarget) -> None:
        self.connection = rpc.connect(target.to_rpc_args())
        self.peer = self.connection.peer

    def close(self) -> None:
        self.connection.close()

    def remote_info(self) -> Dict[str, Any]:
        return self.peer.call("info", timeout=20.0)

    def open_uio(self, request: UioReadRequest) -> Dict[str, Any]:
        """Open a remote UIO map and return server-side handle metadata.

        The server queries sysfs for the map size. For /dev/uio4 map0, that
        means:

            /sys/class/uio/uio4/maps/map0/size

        The returned handle is a server-side resource. Reuse it for reads, then
        close the SSH/RPC connection so the server closes the mmap and file
        descriptor.
        """

        return self.peer.call(
            "open",
            {
                "kind": "uio",
                "uio": request.uio,
                "map": request.map_index,
            },
            timeout=20.0,
        )

    def read_registers(self, handle: int, request: UioReadRequest) -> Dict[str, Any]:
        """Request width-aware register reads from an opened remote mapping.

        Offsets are relative to the beginning of the UIO map, not the physical
        address shown in device tree or sysfs. The server verifies map bounds
        and access-width alignment before reading.

        The returned object includes raw `data_hex` plus decoded integer
        `values`. Little-endian conversion is performed by devmem_rpc.rpc on
        the server response path, not by this example.
        """

        return self.peer.call(
            "read_access",
            {
                "handle": handle,
                "offset": request.offset,
                "width": request.width,
                "count": request.count,
            },
            timeout=20.0,
        )

    def read_uio_registers(self, request: UioReadRequest) -> Dict[str, Any]:
        opened = self.open_uio(request)
        size = int(opened["size"])
        self.validate_bounds(request, size)
        read_result = self.read_registers(int(opened["handle"]), request)
        read_result["open"] = opened
        return read_result

    @staticmethod
    def validate_bounds(request: UioReadRequest, size: int) -> None:
        if request.offset + request.byte_length > size:
            raise SystemExit(
                f"requested read 0x{request.offset:x}+0x{request.byte_length:x} "
                f"exceeds remote map size 0x{size:x}"
            )

    def perf_read_uio_registers(
        self,
        request: UioReadRequest,
        seconds: float,
    ) -> Dict[str, Any]:
        opened = self.open_uio(request)
        self.validate_bounds(request, int(opened["size"]))

        handle = int(opened["handle"])
        # Warm up one read so the timed window measures steady-state RPC/device
        # reads, not the first-call path.
        self.read_registers(handle, request)

        loops = 0
        started = time.perf_counter()
        deadline = started + seconds
        last_result: Dict[str, Any] = {}
        while time.perf_counter() < deadline:
            last_result = self.read_registers(handle, request)
            loops += 1
        elapsed = time.perf_counter() - started

        return {
            "duration_requested": seconds,
            "elapsed": elapsed,
            "loops": loops,
            "loops_per_second": loops / elapsed,
            "rpc_calls_per_second": loops / elapsed,
            "dwords_per_loop": request.count,
            "dwords_per_second": (loops * request.count) / elapsed,
            "bytes_per_loop": request.byte_length,
            "bytes_per_second": (loops * request.byte_length) / elapsed,
            "open": opened,
            "last_read": last_result,
        }


class ExampleApp:
    """Coordinates the example workflow and output."""

    def __init__(self, target: SshTarget, request: UioReadRequest) -> None:
        self.target = target
        self.request = request

    def run(self) -> int:
        client = UioRegisterClient(self.target)
        try:
            self.print_remote_info(client.remote_info())
            if self.request.perf:
                result = client.perf_read_uio_registers(
                    self.request,
                    seconds=self.request.perf_duration,
                )
                self.print_perf_result(result)
            else:
                result = client.read_uio_registers(self.request)
                self.print_open_result(result["open"])
                self.print_read_result(result)
            return 0
        finally:
            client.close()

    @staticmethod
    def print_remote_info(remote_info: Dict[str, Any]) -> None:
        print("Remote:")
        print(json.dumps(remote_info, indent=2, sort_keys=True))

    @staticmethod
    def print_open_result(opened: Dict[str, Any]) -> None:
        print("\nOpened UIO map:")
        print(json.dumps(opened, indent=2, sort_keys=True))

    def print_read_result(self, read_result: Dict[str, Any]) -> None:
        print("\nRaw read result:")
        print(json.dumps(read_result, indent=2, sort_keys=True))

        print(f"\nDecoded little-endian {self.request.width} registers:")
        RegisterFormatter.print_register_dump(
            self.request.offset,
            int(read_result["width_bytes"]),
            list(read_result["values"]),
        )

    def print_perf_result(self, result: Dict[str, Any]) -> None:
        self.print_open_result(result["open"])
        print("\nPerformance result:")
        print(json.dumps(result, indent=2, sort_keys=True))

        print("\nLast decoded little-endian dword read:")
        last_read = result["last_read"]
        RegisterFormatter.print_register_dump(
            self.request.offset,
            int(last_read["width_bytes"]),
            list(last_read["values"]),
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Example direct API client for remote UIO register reads."
    )
    parser.add_argument("host", help="SSH host running the target hardware")
    parser.add_argument("--user", help="SSH username")
    parser.add_argument("--password", help="SSH password, passed via sshpass")
    parser.add_argument("--ask-password", action="store_true", help="prompt for SSH password")
    parser.add_argument("--port", type=int, help="SSH port")
    parser.add_argument(
        "--ssh-option",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="extra OpenSSH -o option; repeat as needed",
    )
    parser.add_argument("--remote-python", default="python3")
    parser.add_argument(
        "--sudo",
        action="store_true",
        help="run remote Python through sudo -n for device access",
    )
    parser.add_argument("--show-ssh-command", action="store_true")
    parser.add_argument("--uio", type=int, default=4, help="UIO index, default: 4")
    parser.add_argument("--map", type=int, default=0, help="UIO map index, default: 0")
    parser.add_argument(
        "--offset",
        type=lambda text: int(text, 0),
        default=0,
        help="byte offset within the UIO map, default: 0",
    )
    parser.add_argument(
        "--width",
        choices=("byte", "word", "dword"),
        default="dword",
        help="access width, default: dword",
    )
    parser.add_argument(
        "--count",
        type=lambda text: int(text, 0),
        default=4,
        help="number of accesses to read, default: 4",
    )
    parser.add_argument(
        "--perf",
        action="store_true",
        help="loop reading the first 16 dwords for --perf-duration seconds",
    )
    parser.add_argument(
        "--perf-duration",
        type=float,
        default=3.0,
        help="seconds for --perf mode, default: 3.0",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    request = UioReadRequest.from_args(args)
    if request.offset < 0 or request.count <= 0:
        raise SystemExit("--offset must be >= 0 and --count must be > 0")
    if request.perf and request.perf_duration <= 0:
        raise SystemExit("--perf-duration must be > 0")
    return ExampleApp(SshTarget.from_args(args), request).run()


if __name__ == "__main__":
    raise SystemExit(main())
