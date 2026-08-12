#!/usr/bin/env python3
"""Measure how fast this actually types through the portal.

Why this exists: a portal-based input path in another project was measured at
3-4 characters per second and the author called it unusable. That number, if
it were also true here, would sink the whole approach — so it should be a
number anyone can reproduce, not a claim.

Run it, then paste the output into a bug report or a README. It types into
whatever window has focus, so open a text editor first and click into it.

    python bench/typing_speed.py

The portal will ask for permission once.
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from wayland_computer_use.core import LinuxComputer, PortalInput, char_keysym  # noqa: E402

ASCII = "the quick brown fox jumps over the lazy dog"
CYRILLIC = "съешь ещё этих мягких французских булок да выпей чаю"
LONG = ("this line is deliberately longer than the clipboard threshold so the "
        "paste path is exercised instead of per-character typing, which is the "
        "whole point of having a threshold at all")


async def raw_keysym_rate(p: PortalInput, sample: str) -> float:
    """Round-trip cost of the portal call itself, with no pacing at all.

    This is the ceiling: whatever pacing is layered on top, the transport
    cannot go faster than this.
    """
    t0 = time.perf_counter()
    for ch in sample:
        sym = char_keysym(ch)
        await p.keysym(sym, True)
        await p.keysym(sym, False)
    return len(sample) / (time.perf_counter() - t0)


async def typed_rate(c: LinuxComputer, sample: str) -> tuple[float, str]:
    t0 = time.perf_counter()
    mode = await c.type_text(sample)
    return len(sample) / (time.perf_counter() - t0), mode


async def main() -> None:
    print("Focus a text field now — typing starts in 3 seconds.")
    await asyncio.sleep(3)

    c = LinuxComputer()
    p = await c._input()

    print("\n--- transport ceiling (no pacing, ASCII) ---")
    rate = await raw_keysym_rate(p, ASCII)
    print(f"  {rate:6.1f} chars/sec   raw portal round trips")

    print("\n--- transport ceiling (no pacing, Cyrillic) ---")
    rate = await raw_keysym_rate(p, CYRILLIC)
    print(f"  {rate:6.1f} chars/sec   raw portal round trips, non-ASCII")

    print("\n--- type_text as callers actually use it ---")
    for label, sample in (("ASCII", ASCII), ("Cyrillic", CYRILLIC), ("long", LONG)):
        rate, mode = await typed_rate(c, sample)
        print(f"  {rate:6.1f} chars/sec   {label:<9} ({len(sample)} chars, path: {mode})")

    print("\nFor reference: a portal input path in another project was reported")
    print("at 3-4 chars/sec and called unusable.")
    print("Set WCU_INPUT_STYLE=instant and re-run to see the unpaced numbers.")


if __name__ == "__main__":
    asyncio.run(main())
