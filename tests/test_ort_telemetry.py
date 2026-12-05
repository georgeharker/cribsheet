"""crib turns off onnxruntime's default telemetry before fastembed can load it,
and leaves an explicit user setting alone."""

import os
import subprocess
import sys

SNIPPET = "import crib, os; print(os.environ.get('ORT_DISABLE_TELEMETRY'))"


def _run(env):
    out = subprocess.run(
        [sys.executable, "-B", "-c", SNIPPET],
        env=env, capture_output=True, text=True, timeout=60, check=True,
    )
    return out.stdout.strip()


def test_importing_crib_disables_onnxruntime_telemetry():
    env = {k: v for k, v in os.environ.items() if k != "ORT_DISABLE_TELEMETRY"}
    assert _run(env) == "1"


def test_an_explicit_user_setting_wins():
    env = dict(os.environ, ORT_DISABLE_TELEMETRY="0")
    assert _run(env) == "0"
