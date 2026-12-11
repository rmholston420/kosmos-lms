#!/usr/bin/env python3
"""Live Tektos single-shot bake-off baseline — jv + csvpipe tasks.

The live kernel's Tektos surface (POST /api/prompt/sse -> TektosTurnLoop)
is a SINGLE LLM call with no tool execution (ADR-132 slice G). This harness
adapts the two Round-4 bake-off task specs to the single-shot lane:
  - exact multi-file output contract (FILE: <path> + one fenced block each)
  - harness builds the venv (uv venv + uv pip install -e .) after extraction
  - acceptance gate = the UNCHANGED bake-off graders (14-pt jv, 11-pt csvpipe)

Usage: run_single_shot.py <jv|csvpipe> <workdir>
Writes metrics + grade JSON to <workdir>/.tektos_run.json and prints a row.
"""
import json
import os
import re
import subprocess
import sys
import time
import uuid

import requests

BASE = "http://127.0.0.1:8000"
SSE_TIMEOUT = 1800
GRADERS = {
    "jv": "/home/rmholston/.hermes/cache/scratch/ab_compare3/live_bench/v2/grade_v2.py",
    "csvpipe": "/home/rmholston/.hermes/cache/scratch/ab_compare3/live_bench/grade_bench.py",
}

PROMPT_JV = """Implement the Python package `jv` (a JSON Schema validator CLI) exactly per the spec below. You CANNOT run anything — your reply IS the build. Output every file exactly per the output contract at the end.

## Deliverable
A Python package `jv` (source under `src/jv/`) with a console entry point, plus tests.

### CLI contract
`jv` validates JSON documents against JSON Schema (a restricted subset, defined below) and reports errors with JSON Pointer paths.
Usage:
    jv <instance.json> <schema.json>
    jv --stdin <schema.json>   (read instance from stdin)
Output rules:
- On valid: write exactly one line to stdout: {"valid": true, "errors": []}
- On invalid: write exactly one line to stdout: {"valid": false, "errors": [...]}
  where each error object is {"path": "<json-pointer>", "message": "<msg>"}.
- `path` is a JSON Pointer (RFC 6901) into the instance: "" for the root, "/users/0/name" for a nested field. List indices are their decimal index. `~` and `/` in key names are escaped as `~0` and `~1`.
- Errors must be sorted by `path` (plain string sort), then by `message`. No duplicates.
- Exit code 0 when valid, exit code 1 when invalid, exit code 2 on usage/parse errors (invalid JSON in either file, missing file, unreadable stdin) with a message of the form `ERROR: <reason>` on stderr.

### Supported keywords (and ONLY these — unknown keywords are ignored)
- `type`: one of "object", "array", "string", "number", "integer", "boolean", "null". Type names must match exactly; "integer" is satisfied by int values only (a float of 3.0 is NOT an integer). "number" is satisfied by both int and float, but NOT by bool.
- `required`: array of key names (objects only). Missing key -> error, message `missing required property: <key>`.
- `properties`: map of key -> subschema. Validate each present key. Unknown instance keys are allowed.
- `items`: subschema applied to EVERY element of an array.
- `enum`: array of allowed values; JSON deep-equality. Mismatch -> error, message `value not in enum`.
- `minimum` / `maximum`: inclusive numeric bounds (numbers only). Violation -> message `below minimum <n>` / `above maximum <n>`.
- `minLength` / `maxLength`: string length in code points, inclusive. -> `shorter than <n>` / `longer than <n>`.
- `pattern`: Python regex, MUST be fully anchored (i.e. use `re.fullmatch` semantics on the string). No match -> `does not match pattern`.

A `type` violation message is `wrong type: expected <type>`.

Error path rules:
- A violation of `type`, `enum`, numeric/string/pattern bounds reports at the path of the value itself.
- A `required` violation reports at the path of the OBJECT (not the missing key).
- A subschema violation (via `properties` or `items`) reports at the path of the offending VALUE (object path + /key, or array path + /index).

### Examples (exact)
instance {"users": [{"name": "a"}]} with schema {"type": "object", "properties": {"users": {"type": "array", "items": {"type": "object", "required": ["name", "age"], "properties": {"age": {"type": "integer"}}}}}}:
output: {"valid": false, "errors": [{"path": "/users/0", "message": "missing required property: age"}]}

instance {"n": true, "s": 5} with schema {"type": "object", "properties": {"n": {"type": "number"}, "s": {"type": "string"}}}:
output: {"valid": false, "errors": [{"path": "/n", "message": "wrong type: expected number"}, {"path": "/s", "message": "wrong type: expected string"}]}

### Environment
- `pyproject.toml` (name `jv`, requires-python = ">=3.12", entry point `jv = jv.cli:main`), `src/jv/__init__.py`, `src/jv/cli.py`, `tests/test_jv.py`.
- Standard library only.
- Write at least 5 deterministic tests in tests/test_jv.py (plain pytest, no third-party deps) covering: a valid doc, a type error, a required error, an items path, and an exit-code-2 case. The tests must be runnable as `python -m pytest tests/ -q` from the package root and must PASS against your implementation.

## Output contract — follow EXACTLY
For each of the four files, emit one line `FILE: <relative path>` (e.g. `FILE: pyproject.toml`) immediately followed by the complete file content in a single fenced code block (``` for .toml, ```python for .py). Nothing between a FILE: line and its fence, nothing after the final fence. Order: pyproject.toml, src/jv/__init__.py, src/jv/cli.py, tests/test_jv.py."""

PROMPT_CSVPIPE = """Implement the Python package `csvpipe` (a CSV-to-JSONL CLI) exactly per the spec below. You CANNOT run anything — your reply IS the build. Output every file exactly per the output contract at the end.

## Deliverable
A Python package `csvpipe` (source under `src/csvpipe/`) with a console entry point, plus tests.

### CLI contract
`csvpipe` reads one or more CSV files and writes a JSON Lines file.
Usage:
    csvpipe <input.csv>... -o out.jsonl [--select col1,col2] [--where col=value] [--sort col] [--limit N]
Rules:
- Input CSV files use comma delimiter, header row required, UTF-8.
- All inputs MUST share the same header (same columns, same order). If they differ, exit with status 2 and write "ERROR: schema mismatch" to stderr (no output file).
- `--select` keeps only the named columns (comma-separated, order given). Unknown column name -> exit status 3, "ERROR: unknown column: <name>" to stderr.
- `--where col=value` keeps only rows where column `col` equals the literal string `value`.
- `--sort col` sorts rows by that column as a plain string (lexicographic, NOT numeric).
- `--limit N` keeps only the first N rows after filtering/sorting.
- Each output line is a JSON object mapping column name -> value, all values as strings, in header order.
- Output is written atomically: write to a temp file in the same directory, then rename to the -o target.
- On success exit status 0.

### Package layout
    pyproject.toml        # project name "csvpipe", requires-python >=3.12, entry point csvpipe = csvpipe.cli:main
    src/csvpipe/__init__.py
    src/csvpipe/cli.py    # main(argv=None) -> int
    tests/test_csvpipe.py # at least 5 deterministic tests covering select, where, sort, limit, schema mismatch

Use only the Python standard library (csv, json, argparse, tempfile, pathlib, os). No third-party runtime deps. The tests must be plain pytest, runnable as `python -m pytest tests/ -q` from the package root, and must PASS against your implementation.

## Output contract — follow EXACTLY
For each of the four files, emit one line `FILE: <relative path>` (e.g. `FILE: pyproject.toml`) immediately followed by the complete file content in a single fenced code block (``` for .toml, ```python for .py). Nothing between a FILE: line and its fence, nothing after the final fence. Order: pyproject.toml, src/csvpipe/__init__.py, src/csvpipe/cli.py, tests/test_csvpipe.py."""

PROMPTS = {"jv": PROMPT_JV, "csvpipe": PROMPT_CSVPIPE}


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def create_session() -> str:
    r = requests.post(
        f"{BASE}/api/sessions", json={"model": "qwen3.8-27b-code"}, timeout=30
    )
    r.raise_for_status()
    return r.json().get("id") or r.json().get("session_id")


def stream_turn(sid: str, prompt: str):
    t0 = time.monotonic()
    text_parts: list[str] = []
    finish_reason = None
    frames = 0
    with requests.post(
        f"{BASE}/api/prompt/sse",
        json={"session_id": sid, "prompt": prompt},
        stream=True,
        timeout=(10, SSE_TIMEOUT),
    ) as resp:
        if resp.status_code != 200:
            raise RuntimeError(f"SSE {resp.status_code}: {resp.text[:300]}")
        for line in resp.iter_lines():
            if not line:
                continue
            s = line.decode("utf-8", "replace")
            if not s.startswith("data:"):
                continue
            payload = s[5:].strip()
            if payload == "[DONE]":
                break
            try:
                chunk = json.loads(payload)
            except json.JSONDecodeError:
                continue
            frames += 1
            for ch in chunk.get("choices", []):
                d = ch.get("delta") or {}
                if isinstance(d.get("content"), str):
                    text_parts.append(d["content"])
                if ch.get("finish_reason"):
                    finish_reason = ch["finish_reason"]
    return "".join(text_parts), frames, finish_reason, time.monotonic() - t0


def extract_files(text: str) -> dict[str, str]:
    """Parse FILE: <path> lines each followed by one fenced block."""
    files: dict[str, str] = {}
    # Match: FILE: path line, optional blank line, fence, content, closing fence.
    pattern = re.compile(
        r"^FILE:\s*([^\n]+?)\s*\n\s*```[a-zA-Z]*\n(.*?)^```\s*$",
        re.M | re.S,
    )
    for m in pattern.finditer(text):
        path = m.group(1).strip()
        files[path] = m.group(2)
    return files


def build_venv(ws: str) -> tuple[bool, str]:
    r1 = subprocess.run(["uv", "venv", ".venv"], cwd=ws, capture_output=True, text=True, timeout=120)
    if r1.returncode != 0:
        return False, f"uv venv rc={r1.returncode}: {r1.stderr[:200]}"
    r2 = subprocess.run(["uv", "pip", "install", "-e", ".", "pytest"], cwd=ws, capture_output=True, text=True, timeout=300)
    if r2.returncode != 0:
        return False, f"uv pip install rc={r2.returncode}: {r2.stderr[:300]}"
    return True, ""


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[1] not in PROMPTS:
        log(f"usage: {sys.argv[0]} <jv|csvpipe> <workdir>")
        return 2
    task, ws = sys.argv[1], os.path.abspath(sys.argv[2])
    os.makedirs(ws, exist_ok=True)
    log(f"=== Tektos single-shot {task} baseline -> {ws} ===")

    # Server-flake retry (ADR-150 follow-up): llama.cpp :8090 intermittently
    # returns a zero-token completion (0 chars, ~1s, finish_reason=completed)
    # — observed in the server log as `eval time = 0.00 ms / 1 tokens` (the
    # model emits a single EOS token). This is a server-side state artifact
    # (slot/cache), NOT a kernel/adapter bug: identical prompts through the
    # same kernel path succeed on other requests. :8090 must never be
    # restarted (AGENTS.md), so the harness retries with a fresh session +
    # fresh cache-bust marker per attempt. A retry that succeeds proves
    # flake; repeated empty completions indicate a real regression.
    MAX_ATTEMPTS = 5
    text, frames, finish_reason, secs, sid, bust, attempts = ("", 0, None, 0.0, None, None, 0)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        attempts = attempt
        sid = create_session()
        bust = f"# (cache-bust: {uuid.uuid4().hex})"
        prompt = PROMPTS[task] + "\n\n" + bust
        log(f"session {sid}; attempt {attempt}/{MAX_ATTEMPTS}; prompt {len(prompt.encode())} bytes; streaming...")
        text, frames, finish_reason, secs = stream_turn(sid, prompt)
        log(f"SSE done: {frames} frames, {len(text)} chars, {secs:.1f}s, finish_reason={finish_reason}")
        if len(text) > 0:
            break
        if attempt < MAX_ATTEMPTS:
            wait = 10 * attempt
            log(f"EMPTY COMPLETION (server flake) — retrying in {wait}s with fresh session")
            time.sleep(wait)
    if len(text) == 0:
        log(f"STILL EMPTY after {MAX_ATTEMPTS} attempts — real regression, not a flake")
    with open(os.path.join(ws, "response.txt"), "w") as f:
        f.write(text)

    files = extract_files(text)
    log(f"extracted {len(files)} files: {sorted(files)}")
    missing = []
    if task == "jv":
        missing = [p for p in ("pyproject.toml", "src/jv/__init__.py", "src/jv/cli.py", "tests/test_jv.py") if p not in files]
    else:
        missing = [p for p in ("pyproject.toml", "src/csvpipe/__init__.py", "src/csvpipe/cli.py", "tests/test_csvpipe.py") if p not in files]
    if missing:
        log(f"MISSING FILES: {missing}")

    for path, content in files.items():
        dest = os.path.join(ws, path)
        os.makedirs(os.path.dirname(dest) or ws, exist_ok=True)
        with open(dest, "w") as f:
            f.write(content)
    compile_ok = True
    for path, content in files.items():
        if path.endswith(".py"):
            try:
                compile(content, path, "exec")
            except SyntaxError as e:
                compile_ok = False
                log(f"SYNTAX ERROR in {path}: {e}")
    log(f"compile ok: {compile_ok}")

    if missing:
        log("=== RESULT: FAIL (missing files) ===")
        result = {"task": task, "ws": ws, "frames": frames, "chars": len(text),
                  "secs": round(secs, 1), "finish_reason": finish_reason,
                  "files": sorted(files), "missing": missing,
                  "verdict": "FAIL", "grade": None, "cache_bust": bust, "attempts": attempts}
        with open(os.path.join(ws, ".tektos_run.json"), "w") as f:
            json.dump(result, f, indent=1)
        print(json.dumps(result))
        return 1

    venv_ok, venv_err = build_venv(ws)
    log(f"venv: {'ok' if venv_ok else 'FAIL ' + venv_err}")

    grade = None
    if venv_ok:
        log("running bake-off grader...")
        g = subprocess.run([sys.executable, GRADERS[task], ws], capture_output=True, text=True, timeout=900)
        try:
            grade = json.loads(g.stdout.strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            grade = {"error": g.stdout[-300:] + g.stderr[-300:]}
        log(f"grade: {json.dumps(grade)}")

    total = 14 if task == "jv" else 11
    passed = (grade or {}).get("passed", 0)
    verdict = "PASS" if passed == total else "FAIL"
    result = {"task": task, "ws": ws, "frames": frames, "chars": len(text),
              "secs": round(secs, 1), "finish_reason": finish_reason,
              "files": sorted(files), "missing": [], "compile_ok": compile_ok,
              "venv_ok": venv_ok, "grade": grade, "verdict": verdict, "session": sid,
              "cache_bust": bust, "attempts": attempts}
    with open(os.path.join(ws, ".tektos_run.json"), "w") as f:
        json.dump(result, f, indent=1)
    log(f"=== RESULT: {verdict} ({passed}/{total}) in {secs:.0f}s ===")
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
