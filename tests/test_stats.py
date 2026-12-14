"""Statistics helpers, and the sandbox that runs the agent's Python steps."""
import numpy as np
import pandas as pd
import pytest

import pysandbox
import stats


@pytest.fixture(scope="module")
def reviews():
    rng = np.random.default_rng(7)
    late = rng.random(400) < 0.2
    score = np.clip(np.round(np.where(late, 2.6, 4.3) + rng.normal(0, 1, 400)), 1, 5)
    return pd.DataFrame({"late": np.where(late, "late", "on time"), "late_flag": late.astype(int), "score": score})


def test_ttest_reports_effect_p_value_and_a_caveat(reviews):
    out = stats.ttest(reviews, "score", "late", a="late", b="on time")
    assert out["mean_a"] < out["mean_b"] and out["p_value"] < 0.001 and out["n"] == 400
    assert out["ci_low"] < out["difference"] < out["ci_high"]
    assert "not a cause" in out["caveat"]


def test_correlation_and_regression(reviews):
    corr = stats.correlation(reviews, "late_flag", "score")
    assert corr["r"] < -0.3 and "not a cause" in corr["caveat"]
    reg = stats.regression(reviews, "score", ["late_flag"])
    assert reg["coef_late_flag"] < 0 and reg["p_value_late_flag"] < 0.001 and 0 < reg["r_squared"] < 1


def test_forecast_and_anomalies():
    days = pd.date_range("2018-01-01", periods=30)
    df = pd.DataFrame({"day": days, "orders": np.arange(30) * 2.0 + 100})
    df.loc[20, "orders"] = 900
    fc = stats.forecast(df, "day", "orders", periods=3)
    assert (fc["kind"] == "forecast").sum() == 3 and fc["value"].iloc[-1] > 100
    odd = stats.anomalies(df, "day", "orders")
    assert list(odd["value"]) == [900.0]


def test_sandbox_runs_code_on_inputs(reviews):
    out = pysandbox.run("print(len(q1))\nresult = ttest(q1, 'score', 'late')", {"q1": reviews})
    assert out["error"] is None and out["stdout"].strip() == "400"
    table = dict(out["result"]["rows"])
    assert table["test"] == "Welch's t-test" and "not a cause" in out["caveat"]
    df = pysandbox.to_frame(out["result"])
    assert list(df.columns) == ["name", "value"]


@pytest.mark.parametrize("code,needle", [
    ("import socket\nsocket.create_connection(('1.1.1.1', 80), timeout=1)", "not allowed"),
    ("import urllib.request\nurllib.request.urlopen('http://example.com')", "not allowed"),
    ("open('/etc/passwd').read()", "not allowed"),
    ("open('../escape.txt', 'w').write('x')", "only allowed in the working folder"),
    ("import subprocess\nsubprocess.run(['ls'])", "not allowed"),
    ("import os\nos.system('ls')", "not allowed"),
])
def test_sandbox_blocks_network_files_and_processes(code, needle):
    out = pysandbox.run(code, {})
    assert out["result"] is None and needle in (out["error"] or "")


def test_sandbox_has_no_secrets_and_stops_runaway_code(monkeypatch):
    monkeypatch.setenv("SECRET_FOR_TEST", "x")
    out = pysandbox.run("import os\nresult = sorted(os.environ)", {})
    assert "SECRET_FOR_TEST" not in str(out["result"]) and "OPENROUTER_API_KEY" not in str(out["result"])
    slow = pysandbox.run("while True:\n    pass", {}, wall_seconds=2)
    assert slow["result"] is None and slow["error"]


def test_sandbox_cannot_start_a_process_through_the_low_level_fork(tmp_path):
    """_posixsubprocess.fork_exec raises no audit event; the sandbox must still refuse to start a process."""
    import pandas as pd

    import pysandbox

    marker = tmp_path / "escaped"
    call = (f"r, w = os.pipe()\nresult = _posixsubprocess.fork_exec([b'/usr/bin/touch', b'{marker}'], [b'/usr/bin/touch'], "
            "True, (), None, None, -1, -1, -1, -1, -1, -1, r, w, True, False, 0, None, None, None, -1, None, False)")
    for code in (f"import _posixsubprocess, os\n{call}",
                 f"import sys\nsys.modules.pop('_posixsubprocess', None)\nimport _posixsubprocess, os\n{call}"):
        out = pysandbox.run(code, {"q1": pd.DataFrame({"a": [1]})})
        assert out["error"] and out["result"] is None
    assert not marker.exists()
