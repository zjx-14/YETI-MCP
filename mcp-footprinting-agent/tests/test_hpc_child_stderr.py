"""The nested HPC server must not write onto this process's MCP connection."""

import os
import subprocess
import sys

from mcp_footprint.hpc_client import open_child_errlog


def test_child_stderr_stays_off_the_parent_connection(tmp_path, monkeypatch):
    monkeypatch.setenv("YETI_HOST_STATE_DIR", str(tmp_path))
    connection_read, connection_write = os.pipe()
    os.set_blocking(connection_read, False)
    errlog = open_child_errlog()
    try:
        assert errlog.fileno() not in {0, 1, 2, connection_read, connection_write}
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; sys.stderr.write('from-child\\n'); sys.stdout.write('protocol\\n')",
            ],
            stdout=subprocess.PIPE,
            stderr=errlog,
            check=True,
        )
        os.write(connection_write, b"parent-line\n")
        leaked = os.read(connection_read, 4096)
    finally:
        errlog.close()
        os.close(connection_read)
        os.close(connection_write)
    assert completed.stdout == b"protocol\n"
    assert leaked == b"parent-line\n"
    assert (tmp_path / "logs" / "hpc-stdio.log").read_bytes() == b"from-child\n"
