"""Executes the quick-start walk-through from docs/QUICKSTART.md exactly as written, so the documentation cannot rot."""
import json
import os
import re
import shutil
import socket
import subprocess
import sys

import pytest

DOC = os.path.join(os.path.dirname(__file__), "..", "docs", "QUICKSTART.md")


def script() -> str:
    text = open(DOC).read()
    m = re.search(r"```sh quickstart\n(.*?)\n```", text, re.S)
    assert m, "docs/QUICKSTART.md has no ```sh quickstart block"
    return m.group(1)


@pytest.mark.skipif(not (shutil.which("curl") and shutil.which("bash")), reason="needs bash and curl")
def test_quickstart_runs_as_documented(tmp_path):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    env = dict(os.environ, PORT=str(port), PATH=os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"])
    r = subprocess.run(["bash", "-eu", "-o", "pipefail", "-c", script()], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, (r.stdout[-3000:], r.stderr[-3000:])
    out = r.stdout
    assert '"duplicate":true' in out and '"duplicate":false' in out        # idempotent repeat of the transfer
    assert out.count('"ok": true') >= 2                                      # offline verify of the data and of the restored copy
    assert '"ok":true' in out                                                # online verify through the API
    assert '"balance":7450' in out and '"balance":2550' in out               # 100.00 - 25.50 and 25.50
    assert os.path.isdir(tmp_path / "restored" / "wal")
    log = (tmp_path / "service.log").read_text().splitlines()
    assert all(json.loads(line) for line in log)                              # service log is structured JSON
