"""Each benchmark's description file (benchmarks/<name>/describe.json): what its `describe` answers, kept as data so a
Shakedown that runs packages only in sandboxes (hosted) lists the benchmark and its tasks without starting it.

    uv run python tools/describe.py           write every file
    uv run python tools/describe.py --check   fail when a file is not what its benchmark answers

The answer is the benchmark's own, from the command in its shakedown-package.toml run in its folder."""
import json
import subprocess
import sys
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
FILE = "describe.json"


def benchmarks():
    """The folder of every benchmark package under benchmarks/ (fuel-dispatch's lives in its own package: it needs
    ERPNext and OSRM, so it doesn't run in a hosted sandbox)."""
    for manifest in sorted(REPO.glob("benchmarks/*/shakedown-package.toml")):
        if tomllib.loads(manifest.read_text()).get("kind") == "benchmark":
            yield manifest.parent


def described(folder):
    """What the benchmark in `folder` answers to `describe`, as the file holds it."""
    run = tomllib.loads((folder / "shakedown-package.toml").read_text())["run"]
    req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "describe", "params": {}})
    out = subprocess.run(run["command"], cwd=folder, input=req + "\n", capture_output=True, text=True, check=True)
    resp = json.loads(out.stdout.splitlines()[0])
    if "result" not in resp:
        raise SystemExit(f"{folder.name}: describe failed: {resp.get('error')}")
    return json.dumps(resp["result"], indent=2, ensure_ascii=False) + "\n"


def main(check):
    stale = []
    for folder in benchmarks():
        text, path = described(folder), folder / FILE
        if check and (not path.is_file() or path.read_text() != text):
            stale.append(folder.name)
        elif not check:
            path.write_text(text)
            print(f"wrote {path.relative_to(REPO)}")
    if stale:
        raise SystemExit(f"stale {FILE}: {', '.join(stale)} (run: uv run python tools/describe.py)")


if __name__ == "__main__":
    main("--check" in sys.argv[1:])
