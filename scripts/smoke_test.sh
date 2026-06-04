#!/bin/sh
set -eu

PYTHONPATH="${PYTHONPATH:+$PYTHONPATH:}src"
export PYTHONPATH

python3 -m devmem_rpc.rpc --help >/dev/null

python3 - <<'PY'
from devmem_rpc import __version__
from devmem_rpc import rpc

assert __version__
assert rpc.access_width_bytes("byte") == 1
assert rpc.access_width_bytes("word") == 2
assert rpc.access_width_bytes("dword") == 4

print("smoke test passed")
PY
