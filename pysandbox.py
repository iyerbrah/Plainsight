"""Run model-written pandas code in a separate, locked-down Python process.

    run(code, inputs={"q1": df, ...})  ->  {"result": {columns, rows} | None, "stdout": str, "error": str | None,
                                            "ms": int, "caveat": str | None}

The child is `python -I` with an empty environment, a fresh temp folder as its working directory, and a
preamble that, before the code runs:
  - caps CPU time (RLIMIT_CPU), memory (RLIMIT_AS, where the OS honours it) and file size;
  - installs an audit hook that refuses network sockets, subprocesses, ctypes, writes outside the temp
    folder and reads outside Python's own install and the temp folder;
and the parent kills it after WALL_SECONDS. Inputs go in as pickles the parent writes; the result comes back as
JSON (never a pickle), so nothing the child makes is unpickled here. The code sets `result = ...`.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pandas as pd

CPU_SECONDS = 10
MEMORY_BYTES = 1024 ** 3
WALL_SECONDS = 20
MAX_STDOUT = 4000
MAX_RESULT_ROWS = 500
MAX_CODE_CHARS = 8000
HERE = Path(__file__).resolve().parent

PREAMBLE = r'''
import sys, os, io, json, math, contextlib, resource
TMP = os.path.realpath(os.getcwd())
for _lim, _val in ((resource.RLIMIT_CPU, {cpu}), (resource.RLIMIT_AS, {mem}), (resource.RLIMIT_FSIZE, 50 * 1024 ** 2)):
    try:
        resource.setrlimit(_lim, (_val, _val))
    except (ValueError, OSError):
        pass
sys.path.insert(0, TMP)
import numpy as np
import pandas as pd
import scipy.stats
import stats
from stats import correlation, ttest, regression, forecast, anomalies

_READ_OK = tuple({{os.path.realpath(p) for p in (sys.prefix, sys.base_prefix, sys.exec_prefix, TMP)}}) + (
    "/dev/", "/usr/", "/System/", "/Library/", "/private/var/db/timezone", "/etc/localtime")
_DENY = {{"socket.connect", "socket.bind", "socket.getaddrinfo", "socket.gethostbyname", "socket.sendto",
         "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.fork", "os.forkpty",
         "os.kill", "os.killpg", "pty.spawn", "ctypes.dlopen", "ctypes.dlsym", "ctypes.cdata", "ctypes.call_function",
         "ctypes.string_at", "urllib.Request",
         "webbrowser.open", "sys.setprofile", "sys.settrace", "os.chdir", "os.putenv", "os.unsetenv"}}
_WRITES = {{"os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.chmod", "os.chown", "os.link", "os.symlink",
           "os.truncate", "os.utime", "shutil.rmtree", "shutil.move", "shutil.copyfile"}}

def _inside(path, roots):
    try:
        p = os.path.realpath(os.fsdecode(path)) if not isinstance(path, int) else None
    except Exception:
        return False
    return p is not None and any(p == r.rstrip("/") or p.startswith(r.rstrip("/") + "/") or p.startswith(r) for r in roots)

def _hook(event, args):
    if event in _DENY:
        raise PermissionError(f"{{event}} is not allowed here")
    if event == "import" and args and str(args[0]).split(".")[0] in ("ctypes", "_ctypes"):
        raise PermissionError(f"importing {{args[0]}} is not allowed here")
    if event == "open":
        path, mode = args[0], args[1] if len(args) > 1 else "r"
        if isinstance(path, int):
            return
        flags = args[2] if len(args) > 2 and isinstance(args[2], int) else 0
        writing = isinstance(mode, str) and any(m in mode for m in "wax+")
        writing = writing or bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT))
        if writing and not _inside(path, (TMP,)):
            raise PermissionError("writing files is only allowed in the working folder")
        if not _inside(path, _READ_OK):
            raise PermissionError("reading files outside the working folder is not allowed")
    if event in _WRITES and args and not _inside(args[0], (TMP,)):
        raise PermissionError(f"{{event}} outside the working folder is not allowed")
    if event in ("os.listdir", "os.scandir") and args and args[0] is not None and not _inside(args[0], _READ_OK):
        raise PermissionError("listing folders outside the working folder is not allowed")

import pickle
_INPUTS = {{}}
for _name in {names!r}:
    with open(os.path.join(TMP, _name + ".pkl"), "rb") as _f:
        _INPUTS[_name] = pickle.load(_f)
del pickle
# Some ways to start a process raise no audit event (_posixsubprocess.fork_exec). Take them out of reach, and have
# the kernel refuse any new process from this one: with RLIMIT_NPROC at 0 a fork fails whatever calls it.
import subprocess as _sp, _posixsubprocess as _pp
_pp.__dict__.pop("fork_exec", None)
_sp.__dict__.pop("_fork_exec", None)
del _sp, _pp
try:
    resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))
except (ValueError, OSError):
    pass
sys.addaudithook(_hook)

def _jsonable(v):
    if v is None:
        return None
    if isinstance(v, pd.Timestamp):
        return None if pd.isna(v) else (v.date().isoformat() if v == v.normalize() else v.isoformat())
    if isinstance(v, pd.Timedelta):
        return v.total_seconds() / 86400
    if hasattr(v, "item"):
        try:
            v = v.item()
        except Exception:
            pass
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    if isinstance(v, (int, float, str, bool)):
        return v
    return str(v)

def _flat(d, prefix=""):
    out = {{}}
    for k, v in d.items():
        key = f"{{prefix}}{{k}}"
        if isinstance(v, dict):
            out.update(_flat(v, key + "_"))
        elif isinstance(v, (list, tuple)) and len(v) <= 20 and all(not isinstance(x, (dict, list)) for x in v):
            for i, x in enumerate(v):
                out[f"{{key}}_{{i + 1}}"] = x
        else:
            out[key] = v
    return out

def _table(r):
    caveat = None
    if isinstance(r, pd.Series):
        r = r.reset_index() if r.index.name or not isinstance(r.index, pd.RangeIndex) else r.to_frame()
    if isinstance(r, pd.DataFrame):
        caveat = r.attrs.get("caveat")
        if not isinstance(r.index, pd.RangeIndex) or r.index.name:
            r = r.reset_index()
        r.columns = [str(c) for c in r.columns]
        rows = [[_jsonable(v) for v in row] for row in r.head({max_rows}).itertuples(index=False)]
        return {{"columns": list(r.columns), "rows": rows, "row_count": int(len(r))}}, caveat
    if isinstance(r, dict):
        flat = _flat(r)
        caveat = flat.get("caveat")
        rows = [[str(k), _jsonable(v)] for k, v in flat.items()]
        return {{"columns": ["name", "value"], "rows": rows, "row_count": len(rows)}}, caveat
    if r is None:
        return None, None
    return {{"columns": ["name", "value"], "rows": [["result", _jsonable(r)]], "row_count": 1}}, None

_out = io.StringIO()
_ns = dict(_INPUTS, pd=pd, np=np, scipy=scipy, stats=stats, correlation=correlation, ttest=ttest,
           regression=regression, forecast=forecast, anomalies=anomalies)
_payload = {{"error": None}}
try:
    with contextlib.redirect_stdout(_out), contextlib.redirect_stderr(_out):
        exec(compile(open(os.path.join(TMP, "code.py")).read(), "<analysis>", "exec"), _ns)
    _payload["result"], _payload["caveat"] = _table(_ns.get("result"))
except BaseException as e:
    _payload["error"] = f"{{type(e).__name__}}: {{e}}"[:800]
    _payload["result"] = None
_payload["stdout"] = _out.getvalue()[-{max_stdout}:]
with open(os.path.join(TMP, "result.json"), "w") as _f:
    json.dump(_payload, _f, default=str)
'''


def run(code: str, inputs: dict[str, pd.DataFrame] | None = None, wall_seconds: float = WALL_SECONDS) -> dict:
    """Run `code` with each input as a DataFrame named by its id. Never raises for the code's own errors."""
    started = time.monotonic()
    inputs = inputs or {}
    if len(code) > MAX_CODE_CHARS:
        return {"result": None, "stdout": "", "error": f"Code is longer than {MAX_CODE_CHARS} characters.", "ms": 0,
                "caveat": None}
    names = [n for n in inputs if n.isidentifier()]
    tmp = tempfile.mkdtemp(prefix="plainsight-py-")
    try:
        for name in names:
            inputs[name].to_pickle(os.path.join(tmp, f"{name}.pkl"))
        shutil.copy(HERE / "stats.py", os.path.join(tmp, "stats.py"))
        Path(tmp, "code.py").write_text(code, encoding="utf-8")
        Path(tmp, "runner.py").write_text(PREAMBLE.format(cpu=CPU_SECONDS, mem=MEMORY_BYTES, names=names,
                                                          max_rows=MAX_RESULT_ROWS, max_stdout=MAX_STDOUT),
                                          encoding="utf-8")
        env = {"OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1", "LANG": "C.UTF-8"}
        try:
            proc = subprocess.run([sys.executable, "-I", "runner.py"], cwd=tmp, env=env, capture_output=True,
                                  timeout=wall_seconds, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return {"result": None, "stdout": "", "error": f"Stopped after {wall_seconds:g} seconds.",
                    "ms": int((time.monotonic() - started) * 1000), "caveat": None}
        out_path = Path(tmp, "result.json")
        if not out_path.exists() or out_path.stat().st_size > 5 * 1024 ** 2:
            tail = (proc.stderr or b"").decode("utf-8", "replace").strip().splitlines()[-1:] or ["no output"]
            reason = "ran out of CPU time or memory" if proc.returncode in (-9, -24, 137, 152) else tail[0][:300]
            return {"result": None, "stdout": "", "error": f"The Python step failed: {reason}",
                    "ms": int((time.monotonic() - started) * 1000), "caveat": None}
        payload = json.loads(out_path.read_text(encoding="utf-8"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    result = payload.get("result")
    if result is not None and not (isinstance(result, dict) and isinstance(result.get("columns"), list)
                                   and isinstance(result.get("rows"), list)):
        result = None
    return {"result": result, "stdout": str(payload.get("stdout") or "")[:MAX_STDOUT],
            "error": payload.get("error"), "ms": int((time.monotonic() - started) * 1000),
            "caveat": payload.get("caveat") if isinstance(payload.get("caveat"), str) else None}


def to_frame(result: dict | None) -> pd.DataFrame | None:
    """A python step's JSON result as a DataFrame, for charts and grounding."""
    if not result:
        return None
    df = pd.DataFrame(result["rows"], columns=result["columns"])
    for c in df.columns:
        if df[c].dtype == object or pd.api.types.is_string_dtype(df[c]):
            conv = pd.to_numeric(df[c], errors="coerce")
            if conv.notna().sum() == df[c].notna().sum() and df[c].notna().any():
                df[c] = conv
    return df
