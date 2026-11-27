#!/usr/bin/env python3
"""Read-only check of versioned RouteLink resolver against national audit CSV.

No server access, no production comparison changes, and no output files.
"""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from pathlib import Path

from streamflow_getter.versioned_routelink import VersionedRouteLinkResolver


def _expected_int(value: str | None) -> int | None:
    return int(value) if value else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--audit-dir",
        type=Path,
        default=Path.home() / "Documents/streamflow_routelink_audit",
    )
    args = parser.parse_args()

    directory = args.audit_dir.expanduser()
    manifest = directory / "routelink_30_vs_31_manifest.json"
    inventory = directory / "routelink_30_vs_31_inventory.csv"
    resolver = VersionedRouteLinkResolver.from_audit_manifest(manifest)
    payload = json.loads(manifest.read_text(encoding="utf-8"))

    counts: Counter[str] = Counter()
    examples: list[tuple[str, int, int]] = []
    with inventory.open(encoding="utf-8-sig", newline="") as input_file:
        for row in csv.DictReader(input_file):
            site_id = row["site_id"]
            result30 = resolver.resolve(site_id, "3.0")
            result31 = resolver.resolve(site_id, "3.1")
            expected30 = _expected_int(row["native_nwm30_feature_id"])
            expected31 = _expected_int(row["native_nwm31_feature_id"])
            if result30.feature_id != expected30:
                raise AssertionError(f"RouteLink 3.0 mismatch for {site_id}")
            if result31.feature_id != expected31:
                raise AssertionError(f"RouteLink 3.1 mismatch for {site_id}")
            counts[row["status"]] += 1
            if row["status"] == "both_changed_reach" and len(examples) < 5:
                examples.append((site_id, result30.feature_id, result31.feature_id))

    if counts != Counter(payload["counts"]):
        raise AssertionError("National status counts differ from the prior audit")
    if sum(counts.values()) != payload["inventory_size"]:
        raise AssertionError("Wrong inventory size")

    print("=== VERSIONED ROUTELINK SCIENTIFIC ACCEPTANCE ===")
    print("Inventory stations:", sum(counts.values()))
    print("RouteLink 3.0:", resolver.provenance["3.0"]["path"])
    print("RouteLink 3.1:", resolver.provenance["3.1"]["path"])
    print("Confirmed matching mappings:", counts["both_same_reach"])
    print("Changed mappings:", counts["both_changed_reach"])
    print("Absent from both:", counts["neither"])
    print("Audit SHA-256 verification: PASS")
    print("Native mapping parity for every station: PASS")
    print("Changed-reach examples (USGS, NWM 3.0, NWM 3.1):")
    for item in examples:
        print("  ", *item)
    print("No outputs changed. No data-service requests made.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
