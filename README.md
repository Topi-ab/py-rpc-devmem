# devmem-rpc

`devmem-rpc` is an experimental Python demonstration for read-only remote
`/dev/mem` and Linux UIO access over SSH.

The client connects to a remote machine with `ssh`, starts a remote Python
interpreter, streams the same Python module to it, and then uses the SSH
stdin/stdout pipes as a newline-delimited JSON-RPC transport. The remote side
does not need `devmem-rpc` installed; it only needs Python and permission to
open the requested device.

Supported targets:

- `/dev/uioX`, with the map size discovered from `/sys/class/uio/...`
- `/dev/mem`, with caller-provided physical base address and mapping size

Writes are intentionally not implemented.

## Safety

This is lab/debug tooling, not a hardened production RPC framework.

Reading from `/dev/mem` or UIO devices can be hardware-specific and may have
side effects depending on the target device. Use it only on systems where you
understand the mapped address range and access width requirements.

`--sudo` runs the remote Python process through `sudo -n`. That requires
passwordless sudo or a sudo credential that is already valid on the remote
machine. Interactive sudo password prompts are not supported because the RPC
source stream uses stdin.

Do not expose this to untrusted SSH users. Anyone who can run the client with
valid SSH credentials can ask the remote process to open and read the device
ranges permitted by that account.

## Requirements

Client machine:

- Python 3.8 or newer
- OpenSSH client
- Optional: `sshpass`, only if using `--password` or `--ask-password`

Remote machine:

- SSH server
- Python 3 available as `python3`, or another command supplied with
  `--remote-python`
- Access to the requested `/dev/uioX` or `/dev/mem` device

## Install

From this repository, create a virtual environment and install the package:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install .
```

Run the command:

```bash
.venv/bin/devmem-rpc --help
```

Or activate the virtual environment:

```bash
. .venv/bin/activate
devmem-rpc --help
```

## Smoke Test

Run a local import and CLI smoke test without connecting to a remote host:

```bash
sh scripts/smoke_test.sh
```

Or run the command help directly from the source tree:

```bash
PYTHONPATH=src python3 -m devmem_rpc.rpc --help
```

Build the package before publishing:

```bash
python3 -m pip install build
python3 -m build
```

## Examples

Show remote Python and platform information:

```bash
devmem-rpc info remote-host --user user
```

Open UIO device `0`, map `0`, and report the discovered map size:

```bash
devmem-rpc open-uio remote-host --user user --uio 0 --map 0
```

Read four little-endian 32-bit words from UIO device `0`:

```bash
devmem-rpc read-uio remote-host --user user \
  --uio 0 \
  --offset 0 \
  --width dword \
  --count 4
```

Open `/dev/mem` at physical base `0xA0000000`:

```bash
devmem-rpc open-mem remote-host --user user \
  --base 0xA0000000 \
  --size 0x1000 \
  --sudo
```

Read four little-endian 32-bit words from `/dev/mem`:

```bash
devmem-rpc read-mem remote-host --user user \
  --base 0xA0000000 \
  --size 0x1000 \
  --offset 0 \
  --width dword \
  --count 4 \
  --sudo
```

Pass extra OpenSSH options by repeating `--ssh-option`:

```bash
devmem-rpc info remote-host --user user \
  --ssh-option StrictHostKeyChecking=no \
  --ssh-option UserKnownHostsFile=/dev/null
```

For direct Python API usage, see `examples/devmem_example.py`.

## Access Widths

Read access widths are:

- `byte`: 8-bit, no alignment requirement
- `word`: 16-bit little-endian, offset must be 2-byte aligned
- `dword`: 32-bit little-endian, offset must be 4-byte aligned

The server validates alignment and bounds before touching the mapping. Invalid
requests return JSON-RPC errors.

Responses include raw bytes as `data_hex` and decoded integer values as
`values`.

## How It Works

The installed command runs only on the client machine. It builds an SSH command
that starts remote Python like this:

```text
python3 -u -c <bootstrap>
```

The bootstrap reads the local `devmem_rpc.rpc` source from SSH stdin, compiles
it in memory, and runs it with `--server`. After that startup phase, the same
SSH stdin/stdout channel carries JSON-RPC request and response messages.

The server protects the protocol stream by saving a private duplicate of the
original stdout pipe and redirecting ordinary stdout to stderr. This keeps
accidental `print()` output and child-process stdout away from the JSON-RPC
transport.

## Limitations

- Read-only device access; writes are deliberately disabled.
- One request followed by one response; no pipelining or concurrent requests.
- JSON payloads only; binary data is returned as hex text.
- Authentication and transport security come from SSH.
- No schema system beyond the explicit validation in the server methods.
- Tested as demonstration/lab code, not as a long-running service.

## Troubleshooting

If `--password` or `--ask-password` fails, install `sshpass` on the client or use
normal SSH key/agent authentication instead.

If `--sudo` fails, verify that this command works on the remote host without an
interactive password prompt:

```bash
ssh user@remote-host 'sudo -n python3 --version'
```

If UIO open fails, check that the device and sysfs map exist:

```bash
ssh user@remote-host 'ls -l /dev/uio0 /sys/class/uio/uio0/maps/map0/size'
```

If a read returns an alignment error, adjust `--offset` for the selected
`--width`. `word` reads require 2-byte alignment and `dword` reads require
4-byte alignment.

If a read range is outside the mapping, reduce `--offset`, `--count`, or
`--width`, or verify the UIO map size reported by `open-uio`.

## License

`devmem-rpc` is licensed under the GNU Lesser General Public License, version 3
or later. See `LICENSE`.
