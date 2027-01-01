"""Turn a selftest run into a verdict for the weekly health workflow.

`selftest` says why each adapter returned nothing. This groups those results so that
only adapters whose own code looks wrong raise an alert; a site that blocks the
runner, wants a login or has no API key is listed but never opens an issue.

Verdicts: healthy, broken (at least one FAIL or ERROR) and crashed (selftest did not
finish, so nothing is known). Exit 0 = healthy, 1 = broken or crashed.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

LINE = re.compile(r"  ([\w-]+)\s+(ok|SKIP|BLOCKED|LOGIN|NETWORK|FAIL|ERROR)\b\s*(.*)")
FOOTER = re.compile(r"^\d+/\d+ adapters returned data\.", re.M)

GROUPS = [
    ("Working", ("ok",)),
    ("Broken: our adapter needs a fix", ("FAIL", "ERROR")),
    ("Blocked: the site refused this runner", ("BLOCKED",)),
    ("Needs a login", ("LOGIN",)),
    ("Not reachable", ("NETWORK",)),
    ("Skipped: disabled or no API key", ("SKIP",)),
]


def parse(output: str) -> dict[str, tuple[str, str]]:
    """{site: (status, detail)} from selftest's output."""
    results = {}
    # Everything after the footer is selftest explaining its own status words.
    for line in FOOTER.split(output)[0].splitlines():
        m = LINE.match(line)
        if m:
            results[m.group(1)] = (m.group(2), m.group(3).strip())
    return results


def triage(output: str) -> tuple[str, list[str], str]:
    """(verdict, broken sites, markdown summary)."""
    results = parse(output)
    broken = [k for k, (status, _) in results.items() if status in ("FAIL", "ERROR")]
    # The footer is printed last. Without it selftest died part way, and reading that
    # as "nothing failed" is how an import error once passed as a healthy week.
    if not results or not FOOTER.search(output):
        tail = "\n".join(output.strip().splitlines()[-15:])
        return "crashed", broken, (
            "## Adapter health\n\n**selftest did not finish**, so this run says nothing "
            f"about the adapters. Last output:\n\n```\n{tail}\n```"
        )

    lines = ["## Adapter health", ""]
    for title, statuses in GROUPS:
        sites = [(k, d) for k, (s, d) in results.items() if s in statuses]
        if not sites:
            continue
        if title == "Working":
            lines.append(f"- **{title}** ({len(sites)}): " + ", ".join(k for k, _ in sites))
        else:
            lines.append(f"- **{title}** ({len(sites)})")
            lines += [f"  - {k}: {d}" for k, d in sites]
    if broken:
        lines += ["", "Reproduce with: `python -m shoppinghub.cli selftest --site "
                  + ",".join(broken) + "`"]
    return ("broken" if broken else "healthy"), broken, "\n".join(lines)


def main(argv: list[str]) -> int:
    cmd = [sys.executable, "-m", "shoppinghub.cli", "selftest"]
    if len(argv) > 1 and argv[1]:
        cmd += ["--site", argv[1]]
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=1800, env=env)
        output = (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired as e:
        partial = e.stdout or b""
        if isinstance(partial, bytes):
            partial = partial.decode("utf-8", "replace")
        output = partial + "\nselftest timed out after 30 minutes"
    print(output)

    verdict, broken, text = triage(output)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(text + "\n")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
            fh.write(f"verdict={verdict}\nfailing={','.join(broken)}\n")
    return 0 if verdict == "healthy" else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
