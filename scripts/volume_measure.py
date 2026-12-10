"""Build the synthetic volume world in the development database, then time and fingerprint every
money page, report and export per persona (query follow-up of S11 N1; synthetic data only).

Usage (this checkout's own database from .env; never a shared or real one):
    uv run --locked python scripts/volume_measure.py build --units 40 --bulk 40000
    uv run --locked python scripts/volume_measure.py measure --out <dir> --label before
    uv run --locked python scripts/volume_measure.py census
Two ``measure`` runs with different labels write ``<dir>/<label>/`` bodies to compare file by
file and ``<dir>/<label>.json`` with each page's status, query count, median time and digest.
"""

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    parser.add_argument("action", choices=("build", "measure", "census"))
    parser.add_argument("--units", type=int, default=0)
    parser.add_argument("--bulk", type=int, default=0)
    parser.add_argument("--out", type=Path, default=Path("volume-out"))
    parser.add_argument("--label", default="before")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--personas", default="", help="Comma-separated personas (default all).")
    parser.add_argument("--only-day", action="store_true", help="Only the one-day exports.")
    args = parser.parse_args(argv)
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "clinic.settings.test")
    sys.path.insert(0, str(ROOT / "src"))
    import django

    django.setup()
    from clinic.reporting import volume_testing as volume
    from clinic.shared import clock

    if args.action == "build":
        moment = volume.Moment(volume.START)
        clock.now = moment.now
        world = volume.build_volume_world(moment)
        for number in range(args.units):
            volume.add_unit(world)
            print(f"unit {number + 1} at {moment.now().isoformat()}", flush=True)
        done = 0
        while done < args.bulk:
            step = min(1000, args.bulk - done)
            started = datetime.now()  # noqa: DTZ005 (progress display only)
            volume.add_bulk(world, step)
            done += step
            took = (datetime.now() - started).total_seconds()  # noqa: DTZ005
            print(f"bulk {done} ({took:.0f} s per 1000) at {moment.now().isoformat()}", flush=True)
    elif args.action == "measure":
        volume.measure(
            args.out,
            repeats=args.repeats,
            label=args.label,
            say=lambda s: print(s, flush=True),
            personas=tuple(name for name in args.personas.split(",") if name),
            only_day=args.only_day,
        )
    print(json.dumps(volume.census()), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
