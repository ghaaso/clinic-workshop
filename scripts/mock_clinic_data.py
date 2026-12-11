#!/usr/bin/env python3
"""More sample medicines and stock for trying the screens locally (synthetic data only).

Run after the staging seed (deploy/world/seed_world.py), which creates the people, the pharmacy
location, the suppliers and the first eight items:

    DJANGO_SETTINGS_MODULE=clinic.settings.dev uv run --locked python deploy/world/seed_world.py \
        --layers identity,catalogue,purchasing,stock,issues,finance,pay --size small \
        --logins-out .local-logins.json
    DJANGO_SETTINGS_MODULE=clinic.settings.dev uv run --locked python scripts/mock_clinic_data.py

It adds common clinic medicines with packs, then receives stock for them in two deliveries
(received by one clerk, verified by another) through the application's own services. Every name
starts with "SYN " as the project's synthetic-data rule asks. A second run finds what is there and
creates nothing.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "clinic.settings.dev")
sys.path.insert(0, str(ROOT / "deploy" / "world"))
spec = importlib.util.spec_from_file_location(
    "seed_world", ROOT / "deploy" / "world" / "seed_world.py"
)
if spec is None or spec.loader is None:
    raise SystemExit("deploy/world/seed_world.py is missing")
world = importlib.util.module_from_spec(spec)
sys.modules["seed_world"] = world
spec.loader.exec_module(world)
world.bootstrap_django()

# sku, name, strength, form, base unit, ((pack, units per pack), ...), packs in, days to expiry
MEDICINES = (
    (
        "SYN-M-101",
        "SYN Metformin",
        "500 mg",
        "tablet",
        "tablet",
        (("strip", "10"), ("box", "100")),
        30,
        600,
    ),
    ("SYN-M-102", "SYN Amlodipine", "5 mg", "tablet", "tablet", (("strip", "10"),), 40, 720),
    ("SYN-M-103", "SYN Omeprazole", "20 mg", "capsule", "capsule", (("strip", "14"),), 25, 500),
    ("SYN-M-104", "SYN Cetirizine", "10 mg", "tablet", "tablet", (("strip", "10"),), 30, 800),
    ("SYN-M-105", "SYN Azithromycin", "500 mg", "tablet", "tablet", (("strip", "3"),), 20, 450),
    ("SYN-M-106", "SYN Ciprofloxacin", "500 mg", "tablet", "tablet", (("strip", "10"),), 15, 520),
    ("SYN-M-107", "SYN Metronidazole", "400 mg", "tablet", "tablet", (("strip", "10"),), 20, 60),
    ("SYN-M-108", "SYN Losartan", "50 mg", "tablet", "tablet", (("strip", "10"),), 30, 700),
    ("SYN-M-109", "SYN Atorvastatin", "20 mg", "tablet", "tablet", (("strip", "10"),), 30, 640),
    (
        "SYN-M-110",
        "SYN Salbutamol Inhaler",
        "100 mcg",
        "inhaler",
        "inhaler",
        (("box", "1"),),
        12,
        400,
    ),
    ("SYN-M-111", "SYN Diclofenac", "50 mg", "tablet", "tablet", (("strip", "10"),), 25, 20),
    ("SYN-M-112", "SYN Folic Acid", "5 mg", "tablet", "tablet", (("strip", "10"),), 20, 900),
    ("SYN-M-113", "SYN Ferrous Sulfate", "200 mg", "tablet", "tablet", (("strip", "10"),), 20, 540),
    ("SYN-M-114", "SYN Vitamin B Complex", "-", "tablet", "tablet", (("strip", "10"),), 15, 480),
    ("SYN-M-115", "SYN Insulin Glargine", "100 IU/ml", "injection", "pen", (("box", "5"),), 4, 200),
    ("SYN-M-116", "SYN Ceftriaxone", "1 g", "injection", "vial", (("box", "10"),), 5, 380),
    ("SYN-M-117", "SYN Dextrose", "5% 500 ml", "infusion", "bag", (("carton", "20"),), 3, 600),
    ("SYN-M-118", "SYN Hydrocortisone Cream", "1%", "cream", "tube", (("box", "10"),), 3, 330),
    (
        "SYN-M-119",
        "SYN Antacid Suspension",
        "200 ml",
        "suspension",
        "bottle",
        (("carton", "12"),),
        2,
        410,
    ),
    ("SYN-M-120", "SYN Zinc Sulfate", "20 mg", "tablet", "tablet", (("strip", "10"),), 20, 75),
)


def main() -> int:
    from clinic.catalogue import services as catalogue
    from clinic.catalogue.models import Item
    from clinic.shared import clock

    run = world.Run(size="small", logins={}, reissue=False, today=clock.local_date())
    tally = world.Tally()
    owner = run.authority("syn-owner")
    start = date(2026, 1, 1)
    items = {}
    for sku, name, strength, form, unit, packs, _qty, _days in MEDICINES:
        item = Item.objects.filter(sku=sku).first()
        if item is None:
            item = catalogue.create_item(
                owner,
                sku=sku,
                display_name=name,
                strength_text=strength,
                dosage_form=form,
                base_unit=unit,
                quantum="1",
                pack_label=packs[0][0],
                units_per_pack=packs[0][1],
                effective_from=start,
            )
            for label, per in packs[1:]:
                catalogue.add_pack_version(
                    owner, item, pack_label=label, units_per_pack=per, effective_from=start
                )
            tally.made("item")
        else:
            tally.found("item")
        items[sku] = item

    supplier_a = world.ensure_supplier(run, tally, world.SUPPLIERS[0])
    supplier_c = world.ensure_supplier(run, tally, world.SUPPLIERS[2])
    half = len(MEDICINES) // 2
    for supplier, reference, chunk in (
        (supplier_a, "SYN-M-DN-1", MEDICINES[:half]),
        (supplier_c, "SYN-M-DN-2", MEDICINES[half:]),
    ):
        lines = [
            world.LineSpec(items[sku], packs[0][0], str(qty), str(qty), "0", f"{sku}-L1", days)
            for sku, _n, _s, _f, _u, packs, qty, days in chunk
        ]
        world.ensure_delivery(
            run,
            tally,
            world.Spec(supplier, reference, lines, days_ago=1),
            receiver="syn-clerk-1",
            verifier="syn-clerk-2",
        )
    print({"created": tally.created, "existing": tally.existing})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
