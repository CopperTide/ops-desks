"""Each benchmark's describe.json is what the benchmark answers (tools/describe.py writes them): a hosted Shakedown
lists the benchmark and plans its runs from the file alone."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import describe  # noqa: E402


def test_every_benchmark_ships_its_description():
    names = [f.name for f in describe.benchmarks()]
    assert names and all((describe.REPO / "benchmarks" / n / describe.FILE).is_file() for n in names)


def test_each_description_file_is_what_its_benchmark_answers():
    describe.main(check=True)
