"""
Command-line wrapper around earthwall.map_downloader: fetches the
built-in map imagery (NASA Blue Marble days at 21600x10800 downscaled to
10800x5400, Black Marble 2016 nights, Solar System Scope stylized set).
The imagery is deliberately not committed to the repository - run this
(or use the GUI's Maps tab download button) after checking out.

    python tools/fetch_hires_maps.py            # everything missing
    python tools/fetch_hires_maps.py --force    # re-fetch everything
    python tools/fetch_hires_maps.py --width 5400   # store smaller
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from earthwall import map_downloader  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--width", type=int, default=map_downloader.TARGET_WIDTH,
                        help="Stored Blue Marble width; height is width/2 "
                             f"(default {map_downloader.TARGET_WIDTH}).")
    parser.add_argument("--force", action="store_true",
                        help="Re-fetch even if a map already meets the target size.")
    parser.add_argument("--sets", nargs="*", default=None,
                        choices=map_downloader.builtin_set_ids(),
                        help="Which built-in map sets to fetch (default: all).")
    args = parser.parse_args()

    last = [""]

    def progress(msg: str) -> None:
        # Collapse the per-MB download ticks onto one line.
        end = "\r" if msg.split(":")[0] == last[0].split(":")[0] and "MB" in msg else "\n"
        print(f"  {msg}", end=end, flush=True)
        last[0] = msg

    map_downloader.download_builtin_maps(progress=progress, sets=args.sets,
                                         width=args.width, force=args.force)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
