#!/usr/bin/env python
"""Follow seat 2's bot log for the recorded demo: only the lines worth pointing at.

    python scripts/seat2_demo_log.py demo/out/t2/bot.log        # waits for the file, then follows it

Kept, with a colour for each kind:
- CONNECT / DISCONNECT / FEES (the venues);
- the finale rule;
- TELL → FOLLOW/FADE, NEWS scores (the decisions);
- FILL;
- HALT / FLASH / RESUME (the risk guards);
- the BOOKS position table.

Dropped:
- position tables with no rows: the restarted second venue is a fresh, empty account;
- the console's duplicate "Session: …" lines.
Read-only: it never touches the bot.
"""

from __future__ import annotations

import re
import sys
import time
from pathlib import Path

KEEP = re.compile(r"CONNECT|FINALE rule|FEES |TELL .* →|NEWS [hN]\d+|FILL |HALT |FLASH |RESUME ")
COLOUR = [(re.compile(r"HALT |FLASH |RESUME |DISCONNECT"), "1;31"), (re.compile(r"TELL "), "1;36"),
          (re.compile(r"NEWS "), "1;35"), (re.compile(r"FILL "), "32"), (re.compile(r"CONNECT|FEES "), "34"),
          (re.compile(r"BOOKS|FINALE"), "1;33")]
ROW = re.compile(r"^    [A-Z0-9]+ +[+-]\d")


def paint(line: str) -> str:
    for rx, code in COLOUR:
        if rx.search(line):
            return f"\033[{code}m{line}\033[0m"
    return line


def follow(path: Path):
    while not path.exists():
        time.sleep(0.5)
    with open(path) as fh:
        while True:
            line = fh.readline()
            if line:
                yield line.rstrip("\n")
            else:
                time.sleep(0.2)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    table: list[str] | None = None            # a BOOKS block being collected
    for line in follow(Path(argv[1])):
        if table is not None:
            if line.startswith("    "):
                table.append(line)
                continue
            if any(ROW.match(r) for r in table):
                print("\n".join([paint(table[0])] + table[1:]), flush=True)
            table = None
        if " BOOKS " in line:
            table = [line]
        elif KEEP.search(line) and not line.startswith("Session"):
            print(paint(line), flush=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv))
    except KeyboardInterrupt:
        pass
