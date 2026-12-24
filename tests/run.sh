#!/bin/sh
# Run every test, four groups at a time, and stop with an error if any group fails.
cd "$(dirname "$0")/.." || exit 1
python3 - <<'PY'
import concurrent.futures, re, subprocess, sys, unittest
def names(suite):
    for test in suite:
        yield from names(test) if isinstance(test, unittest.TestSuite) else [test.id()]
every = sorted(names(unittest.defaultTestLoader.discover(".", pattern="test_*.py")))
def run(group):
    return subprocess.run([sys.executable, "-W", "error::ResourceWarning", "-m", "unittest", *group], capture_output=True, text=True)
with concurrent.futures.ThreadPoolExecutor(4) as pool:
    done = list(pool.map(run, [every[n::8] for n in range(8)]))
ran = skipped = 0
for one in done:
    ran += int(re.search(r"Ran (\d+)", one.stderr)[1])
    skipped += int((re.search(r"skipped=(\d+)", one.stderr) or [0, 0])[1])
    print(one.stdout, end="")
    if one.returncode:
        print(one.stderr[-6000:])
failed = sum(bool(one.returncode) for one in done)
print(f"{ran} tests, {skipped} skipped, {'all passed' if not failed else 'FAILED'}")
sys.exit(failed > 0)
PY
