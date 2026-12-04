"""Archive inventory coverage, byte accounting, and metadata-only I/O tests."""

from __future__ import annotations

import io
from dataclasses import FrozenInstanceError, replace

import pytest

from streamflow_getter.nwm.retrospective_bulk import batch
from streamflow_getter.nwm.retrospective_bulk import inventory as inv
from streamflow_getter.nwm.retrospective_bulk.acquire import (
    BlockDownloadPlan,
    SourceObject,
)
from streamflow_getter.nwm.retrospective_bulk.planner import (
    HOURS_PER_BLOCK,
    SOURCE_HOURS,
    SOURCE_METADATA_SHA256,
    SOURCE_REACHES,
    SOURCE_ROOT,
    SourceProfile,
)


@pytest.fixture(scope="module")
def source():
    return SourceProfile(
        metadata_sha256=SOURCE_METADATA_SHA256,
        source_root=SOURCE_ROOT,
        total_hours=SOURCE_HOURS,
        reach_count=SOURCE_REACHES,
        hours_per_block=HOURS_PER_BLOCK,
        reaches_per_chunk=30_000,
        time_block_count=574,
        reach_chunk_count=93,
    )


@pytest.fixture(scope="module")
def objects():
    entries = []
    for ti in range(574):
        for ri in range(93):
            key = f"streamflow/{ti}.{ri}"
            entries.append(
                SourceObject(f"{SOURCE_ROOT}/{key}", key, 101, '"flow-etag"')
            )
    for ti in range(574):
        key = f"time/{ti}"
        entries.append(SourceObject(f"{SOURCE_ROOT}/{key}", key, 17, '"time-etag"'))
    entries.append(
        SourceObject(
            f"{SOURCE_ROOT}/feature_id/0", "feature_id/0", 53, '"feature-etag"'
        )
    )
    return tuple(entries)


@pytest.fixture(scope="module")
def inventory(source, objects):
    return inv.ArchiveInventory(source, objects)


class ListingS3:
    """No payload exists: opening anything except .zmetadata is an error."""

    metadata = b"test pinned metadata"

    def __init__(self, objects, mutate=None):
        self.objects = objects
        self.mutate = mutate
        self.opens = []
        self.infos = []
        self.finds = []

    def info(self, key):
        self.infos.append(key)
        assert key == f"{SOURCE_ROOT}/.zmetadata"
        return {"size": len(self.metadata)}

    def open(self, key, mode):
        self.opens.append(key)
        assert key == f"{SOURCE_ROOT}/.zmetadata"
        assert mode == "rb"
        return io.BytesIO(self.metadata)

    def find(self, prefix, *, detail):
        assert detail is True
        self.finds.append(prefix)
        result = {
            item.source_key: {
                "name": item.source_key,
                "size": item.size_bytes,
                "ETag": item.etag,
                "type": "file",
            }
            for item in self.objects
            if item.source_key.startswith(prefix + "/")
        }
        # These array metadata objects are not chunk payload.
        result[prefix + "/.zarray"] = {"size": 200, "type": "file"}
        result[prefix + "/.zattrs"] = {"size": 100, "type": "file"}
        result[prefix + "/"] = {"size": 0, "type": "file"}
        if self.mutate is not None:
            return self.mutate(prefix, result)
        return result


@pytest.fixture
def listing(monkeypatch, source, objects):
    parsed = []

    def pinned_parser(blob):
        assert blob == ListingS3.metadata
        parsed.append(blob)
        return source

    monkeypatch.setattr(batch, "parse_source_metadata", pinned_parser)
    return ListingS3(objects), parsed


def block_plan(inventory, index=288):
    entries = inventory.objects_for_block(index)
    objects = tuple(
        replace(item, local_key=f"streamflow/0.{ri}")
        for ri, item in enumerate(entries[:93])
    ) + (
        replace(entries[-2], local_key="time/0"),
        entries[-1],
    )
    return BlockDownloadPlan(
        index=index,
        hours=min(672, SOURCE_HOURS - index * 672),
        objects=objects,
        metadata={},
        source_metadata_sha256=SOURCE_METADATA_SHA256,
        source_metadata_bytes=14027,
        source_profile=inventory.source,
    )


def test_full_inventory_reads_only_two_metadata_payloads_and_three_listings(listing):
    fs, parsed = listing
    result = inv.inspect_archive_inventory(fs)
    assert len(result.objects) == 53_957
    assert len(parsed) == 2
    assert fs.opens == [f"{SOURCE_ROOT}/.zmetadata"] * 2
    assert fs.infos == [f"{SOURCE_ROOT}/.zmetadata"] * 2
    assert fs.finds == [
        f"{SOURCE_ROOT}/{name}" for name in ("streamflow", "time", "feature_id")
    ]
    assert result.objects[0].local_key == "streamflow/0.0"
    assert result.objects[53_381].local_key == "streamflow/573.92"
    assert result.objects[-2].local_key == "time/573"


def test_native_retention_accounts_for_repeated_feature_coordinate(inventory):
    assert inventory.archive_bytes == 53_382 * 101 + 574 * 17 + 53
    assert inventory.block_bytes(0) == 93 * 101 + 17 + 53
    assert inventory.repeated_block_bytes == 574 * inventory.block_bytes(0)
    assert inventory.repeated_block_bytes - inventory.archive_bytes == 573 * 53


def test_last_block_mapping_keeps_global_keys_and_same_feature_coordinate(inventory):
    objects = inventory.objects_for_block(573)
    assert len(objects) == 95
    assert objects[0].local_key == "streamflow/573.0"
    assert objects[-2].local_key == "time/573"
    assert objects[-1] is inventory.objects_for_block(0)[-1]
    inv.validate_block_against_inventory(inventory, block_plan(inventory, 573))


@pytest.mark.parametrize("index", [True, False, -1, 574, 1.0, "1", None])
def test_block_index_rejects_invalid_or_boolean_values(inventory, index):
    with pytest.raises(ValueError, match="index"):
        inventory.objects_for_block(index)
    with pytest.raises(ValueError, match="index"):
        inventory.block_bytes(index)


def test_inventory_is_frozen(inventory):
    with pytest.raises(FrozenInstanceError):
        inventory.objects = ()


def test_inventory_constructor_cannot_hide_missing_or_duplicate_chunks(inventory):
    with pytest.raises(ValueError, match="53957"):
        replace(inventory, objects=inventory.objects[:-1])
    with pytest.raises(ValueError, match="out-of-order"):
        replace(inventory, objects=(inventory.objects[1],) + inventory.objects[1:])


@pytest.mark.parametrize("key", ["streamflow/573.92", "time/573", "feature_id/0"])
def test_missing_chunk_is_an_error_even_at_last_array_edges(listing, key):
    fs, _ = listing

    def remove(prefix, result):
        result.pop(f"{SOURCE_ROOT}/{key}", None)
        return result

    fs.mutate = remove
    with pytest.raises(RuntimeError, match="1 chunk objects missing"):
        inv.inspect_archive_inventory(fs)


@pytest.mark.parametrize(
    "key",
    [
        "streamflow/574.0",
        "streamflow/0.93",
        "streamflow/00.0",
        "streamflow/-1.0",
        "streamflow/0.0.extra",
        "streamflow/.zarray.bak",
        "streamflow/nested/0.0",
        "time/574",
        "feature_id/1",
    ],
)
def test_unexpected_chunk_or_metadata_names_rejected(listing, key):
    fs, _ = listing

    def add(prefix, result):
        array = key.split("/")[0]
        if prefix == f"{SOURCE_ROOT}/{array}":
            result[f"{SOURCE_ROOT}/{key}"] = {"size": 20, "ETag": "extra"}
        return result

    fs.mutate = add
    with pytest.raises(RuntimeError, match="Unexpected source chunk key"):
        inv.inspect_archive_inventory(fs)


@pytest.mark.parametrize(
    "size", [True, False, 0, -1, 64 * 1024**2 + 1, 101.0, "101", None]
)
def test_malformed_compressed_sizes_rejected(listing, size):
    fs, _ = listing

    def alter(prefix, result):
        key = f"{SOURCE_ROOT}/streamflow/0.0"
        if key in result:
            result[key]["size"] = size
        return result

    fs.mutate = alter
    with pytest.raises(RuntimeError, match="source object size"):
        inv.inspect_archive_inventory(fs)


@pytest.mark.parametrize("etag", [None, "", "  ", False, 123])
def test_missing_or_malformed_etags_rejected(listing, etag):
    fs, _ = listing

    def alter(prefix, result):
        key = f"{SOURCE_ROOT}/streamflow/0.0"
        if key in result:
            result[key]["ETag"] = etag
        return result

    fs.mutate = alter
    with pytest.raises(RuntimeError, match="ETag"):
        inv.inspect_archive_inventory(fs)


def test_duplicate_listing_entries_rejected(listing):
    class RepeatedItems(dict):
        def items(self):
            yield from super().items()
            yield next(iter(super().items()))

    fs, _ = listing
    fs.mutate = lambda prefix, result: RepeatedItems(result)
    with pytest.raises(RuntimeError, match="Duplicate"):
        inv.inspect_archive_inventory(fs)


@pytest.mark.parametrize(
    "defect", ["outside", "name", "directory", "not_mapping", "not_detail"]
)
def test_listing_structure_cannot_alias_or_reinterpret_source_keys(listing, defect):
    fs, _ = listing

    def alter(prefix, result):
        key = f"{SOURCE_ROOT}/streamflow/0.0"
        if key not in result:
            return result
        if defect == "outside":
            result["other-bucket/streamflow/0.0"] = result.pop(key)
        elif defect == "name":
            result[key]["name"] = f"{SOURCE_ROOT}/streamflow/0.1"
        elif defect == "directory":
            result[key]["type"] = "directory"
        elif defect == "not_mapping":
            result[key] = []
        else:
            return list(result)
        return result

    fs.mutate = alter
    with pytest.raises((RuntimeError, TypeError)):
        inv.inspect_archive_inventory(fs)


@pytest.mark.parametrize("size", [1, False, None])
def test_only_exact_zero_byte_array_root_markers_are_ignored(listing, size):
    fs, _ = listing

    def alter(prefix, result):
        result[prefix + "/"]["size"] = size
        return result

    fs.mutate = alter
    with pytest.raises(RuntimeError, match="array-root marker"):
        inv.inspect_archive_inventory(fs)


def test_metadata_pin_failure_stops_before_any_listing(monkeypatch, listing):
    fs, _ = listing

    def fail(_):
        raise ValueError("Source .zmetadata SHA-256 differs from the audited source")

    monkeypatch.setattr(inv, "load_source_profile", fail)
    with pytest.raises(ValueError, match="SHA-256"):
        inv.inspect_archive_inventory(fs)
    assert fs.finds == []


def test_metadata_rechecked_after_listings(monkeypatch, source, listing):
    fs, _ = listing
    profiles = iter((source, replace(source, metadata_sha256="0" * 64)))
    monkeypatch.setattr(inv, "load_source_profile", lambda fs: next(profiles))
    with pytest.raises(RuntimeError, match="metadata changed"):
        inv.inspect_archive_inventory(fs)


@pytest.mark.parametrize("index", [0, 288, 573])
def test_native_plan_matches_source_identity_and_global_to_local_mapping(
    inventory, index
):
    inv.validate_block_against_inventory(inventory, block_plan(inventory, index))


@pytest.mark.parametrize(
    "change", ["etag", "size", "source_key", "local_key", "boolean_size"]
)
def test_block_source_changes_fail_before_transfer(inventory, change):
    plan = block_plan(inventory)
    first = plan.objects[0]
    changes = {
        "etag": {"etag": "changed-same-byte-size"},
        "size": {"size_bytes": first.size_bytes + 1},
        "source_key": {"source_key": first.source_key + ".wrong"},
        "local_key": {"local_key": "streamflow/288.0"},
        "boolean_size": {"size_bytes": True},
    }
    bad = replace(plan, objects=(replace(first, **changes[change]),) + plan.objects[1:])
    with pytest.raises(RuntimeError, match="changed since archive inventory"):
        inv.validate_block_against_inventory(inventory, bad)


def test_duplicate_or_missing_native_objects_rejected(inventory):
    plan = block_plan(inventory)
    with pytest.raises(RuntimeError, match="coverage"):
        inv.validate_block_against_inventory(
            inventory, replace(plan, objects=plan.objects[:-1])
        )
    duplicate = (plan.objects[1],) + plan.objects[1:]
    with pytest.raises(RuntimeError, match="changed since archive inventory"):
        inv.validate_block_against_inventory(
            inventory, replace(plan, objects=duplicate)
        )


@pytest.mark.parametrize(
    "change", ["last_hours", "source", "metadata_sha", "metadata_size"]
)
def test_block_metadata_must_match_inventory(inventory, change):
    plan = block_plan(inventory, 573)
    changes = {
        "last_hours": {"hours": 672},
        "source": {"source_profile": replace(plan.source_profile, source_root="other")},
        "metadata_sha": {"source_metadata_sha256": "0" * 64},
        "metadata_size": {"source_metadata_bytes": True},
    }
    with pytest.raises(RuntimeError, match="metadata differs"):
        inv.validate_block_against_inventory(
            inventory, replace(plan, **changes[change])
        )
