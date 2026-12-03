"""Tokens made or revoked outside the running app (scripts/odysseus-token) take effect without a restart.

The bearer-auth middleware serves from an in-memory prefix cache that used to rebuild only when the Settings page
flagged it. Now an unknown token triggers one re-read (at most every 10 s), and the cache is re-read when older
than a minute, so a revoke from the shell stops the token within a minute.
"""
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CHILD = r'''
import json, subprocess, sys, os
import app as appmod
from starlette.testclient import TestClient

appmod.auth_manager.setup("jaron", "a-long-test-password-1")
c = TestClient(appmod.app, follow_redirects=False)
out = {}
cli = [sys.executable, "scripts/odysseus-token"]

def code(token):
    return c.get("/v1/models", headers={"Authorization": "Bearer " + token}).status_code

out["unknown"] = code("ody_" + "x" * 43)                       # loads the cache, 401
made = json.loads(subprocess.run(cli + ["create", "from-shell", "--scopes", "chat"], capture_output=True,
                                 text=True, check=True).stdout)
appmod.app.state._token_miss_refresh[0] = 0.0                  # the unknown-token re-read is more than 10 s ago
out["new_token"] = code(made["token"])                          # not in cache yet: re-read on miss
listed = json.loads(subprocess.run(cli + ["list"], capture_output=True, text=True, check=True).stdout)
out["listed"] = [(t["name"], t["last_used_ago"] != "never") for t in listed]
subprocess.run(cli + ["revoke", made["id"]], capture_output=True, text=True, check=True)
out["revoked_still_cached"] = code(made["token"])               # inside the minute: cache unchanged
appmod.app.state._token_cache_loaded[0] = 0.0                   # a minute later
out["revoked_after_refresh"] = code(made["token"])
print("RESULT " + json.dumps(out))
'''


def test_shell_made_and_revoked_tokens_take_effect_without_restart(tmp_path):
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TMPDIR")}
    env.update({
        "ODYSSEUS_ENV_FILE": "none",
        "ODYSSEUS_DATA_DIR": str(tmp_path / "data"),
        "ODYSSEUS_MODS_DIR": str(tmp_path / "data" / "mods"),
        "ODYSSEUS_GATEWAY_USAGE_DB": str(tmp_path / "none.db"),
        "DATABASE_URL": f"sqlite:///{tmp_path}/app.db",
        "ODYSSEUS_INTERNAL_BASE": "http://127.0.0.1:9",
        "CHROMADB_DISABLED": "1",
        "AUTH_ENABLED": "true",
        "LOCALHOST_BYPASS": "false",
        "PYTHONPATH": ROOT,
    })
    (tmp_path / "data").mkdir()
    p = subprocess.run([sys.executable, "-c", CHILD], cwd=ROOT, env=env, capture_output=True, text=True,
                       timeout=240)
    line = next((x for x in p.stdout.splitlines() if x.startswith("RESULT ")), None)
    assert line, f"child failed ({p.returncode}):\n{p.stdout[-3000:]}\n{p.stderr[-3000:]}"
    out = json.loads(line[len("RESULT "):])
    assert out["unknown"] == 401
    assert out["new_token"] != 401, out
    assert out["listed"] == [["from-shell", True]] or out["listed"] == [("from-shell", True)], out
    assert out["revoked_still_cached"] != 401, out   # documents the up-to-a-minute window
    assert out["revoked_after_refresh"] == 401, out
