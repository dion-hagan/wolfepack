"""Exit-code wrapper around alertwatch.py for a WolfeDen schedule check_cmd.

The WolfeDen server scheduler fires the incident-watch schedule only when the
check_cmd exits non-zero (trigger_on "nonzero") and interpolates its stdout into
the reply prompt at the {check_output} marker. alertwatch.py always exits 0, so
this wrapper classifies its output and picks the exit code:

  Code 0: quiet, or only already-handled STILL OPEN lines (zero LLM tokens)
  Code 1: a NEW incident block is present (the schedule fires)
  Code 2: ALERTWATCH READ FAILED (the schedule fires and the prompt says report once)

stdout is the alertwatch output verbatim, so the schedule run log and the
interpolated prompt show exactly what the watch saw. The wrapper never marks
incidents as handled; only the agent runs alertwatch.py --mark after a responder.
"""

import pathlib
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
WATCH = HERE / "alertwatch.py"
WATCH_TIMEOUT_S = 25


def main():
    try:
        proc = subprocess.run(
            [sys.executable, str(WATCH)],
            capture_output=True,
            text=True,
            timeout=WATCH_TIMEOUT_S,
        )
    except Exception as exc:
        print("ALERTWATCH READ FAILED: wrapper could not run alertwatch.py: " + str(exc)[:160])
        return 2
    out = (proc.stdout or "").strip()
    if out:
        print(out)
    if "ALERTWATCH READ FAILED" in out:
        return 2
    for line in out.splitlines():
        if line.startswith("NEW:"):
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())