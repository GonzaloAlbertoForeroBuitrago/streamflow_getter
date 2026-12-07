"""Offline tests for local no-DA audits and exact feature-ID projection."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace

import numpy as np
import pytest
import xarray as xr

from streamflow_getter.nwm.retrospective_bulk.continuation_audit import (
    audit_no_da_source,
    plan_feature_alignment,
    project_raw_streamflow,
)
from streamflow_getter.operational_nwm import ForecastConfig


@pytest.fixture
def config():
    return ForecastConfig(date="2023-02-01", cycle=1, product="analysis_assim_no_da")


def _source(tmp_path, config, *, ids=(101, 179, 4800002), changes=None):
    stamp = np.datetime64(f"{config.date}T{config.cycle:02d}:00", "m")
    minute = int((stamp - np.datetime64("1970-01-01T00:00", "m")).astype(int))
    ds = xr.Dataset(
        {
            "streamflow": (
                "feature_id",
                np.resize(np.array([0, -999900, 708], dtype=np.int32), len(ids)),
                {
                    "_FillValue": np.int32(-999900),
                    "missing_value": np.int32(-999900),
                    "scale_factor": np.float32(0.01),
                    "add_offset": np.float32(0),
                    "units": "m3 s-1",
                },
            )
        },
        coords={
            "feature_id": ("feature_id", np.asarray(ids, dtype=np.int64)),
            "time": (
                "time",
                np.array([minute], dtype=np.int32),
                {"units": "minutes since 1970-01-01 00:00:00 UTC"},
            ),
            "reference_time": (
                "reference_time",
                np.array([minute - 180], dtype=np.int32),
                {"units": "minutes since 1970-01-01 00:00:00 UTC"},
            ),
        },
        attrs={
            "NWM_version_number": "v2.2",
            "code_version": "v5.2.0-beta2",
            "model_configuration": "analysis_and_assimilation",
            "model_output_type": "channel_rt",
            "model_initialization_time": "2023-01-31_22:00:00",
        },
    )
    if changes is not None:
        changes(ds)
    path = tmp_path / config.analysis_filename()
    ds.to_netcdf(path, engine="h5netcdf")
    return path


def test_local_audit_preserves_version_discrepancy_reference_and_extra_ids(
    tmp_path, config
):
    path = _source(tmp_path, config)
    report = audit_no_da_source(path, config, [101, 179])
    assert report.scheduled_operational_version == "2.1"
    assert report.reported_nwm_version == "v2.2"
    assert report.reported_code_version == "v5.2.0-beta2"
    assert report.version_discrepancy is True
    assert report.source_model_configuration == "analysis_and_assimilation"
    assert report.model_output_type == "channel_rt"
    assert report.nominal_cycle_utc == "2023-02-01T01:00:00Z"
    assert report.valid_time_utc == "2023-02-01T01:00:00Z"
    assert report.reference_time_utc == "2023-01-31T22:00:00Z"
    assert report.reference_to_valid_minutes == 180
    assert report.feature_alignment.extra_source_ids == (4800002,)
    assert report.feature_alignment.missing_reference_ids == ()
    assert report.coverage_ready_for_projection
    assert report.source_identity_status == "unbound_local"
    assert report.supplied_source_identity is None
    assert report.remote_identity_verified is False
    assert json.loads(json.dumps(asdict(report)))["reported_nwm_version"] == "v2.2"


def test_source_identity_and_known_hash_remain_supplied_not_remote_verified(
    tmp_path, config
):
    path = _source(tmp_path, config)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    url = config.analysis_native_url() + "?generation=1675216802111799"
    report = audit_no_da_source(
        path,
        config,
        [101, 179],
        expected_sha256=digest,
        source_url=url,
        generation="1675216802111799",
    )
    assert report.sha256 == digest
    assert report.expected_sha256_supplied
    assert report.supplied_source_identity == {
        "url": url,
        "generation": "1675216802111799",
    }
    assert report.source_identity_status == "unbound_local"
    assert report.remote_identity_verified is False


def test_audit_never_reads_streamflow_values(tmp_path, config, monkeypatch):
    path = _source(tmp_path, config)
    original = xr.DataArray.values

    def guarded_values(array):
        if array.name == "streamflow":
            raise AssertionError("Audit must not load streamflow values")
        return original.fget(array)

    monkeypatch.setattr(xr.DataArray, "values", property(guarded_values))
    assert audit_no_da_source(path, config, [101, 179]).coverage_ready_for_projection


@pytest.mark.parametrize(
    "product", ["analysis_assim", "short_range", "medium_range_no_da"]
)
def test_rejects_other_products_before_file_access(config, product):
    other = ForecastConfig(date=config.date, cycle=0, product=product)
    with pytest.raises(ValueError, match="analysis_assim_no_da"):
        audit_no_da_source("does-not-exist.nc", other, [101])


def test_rejects_wrong_requested_hour(tmp_path, config):
    path = _source(tmp_path, config)
    other = ForecastConfig(date=config.date, cycle=2, product=config.product)
    with pytest.raises(ValueError, match="valid time"):
        audit_no_da_source(path, other, [101, 179])


@pytest.mark.parametrize(
    "suffix",
    [
        "?generation=123&generation=456",
        "?generation=123&alt=media",
        "?generation=123#",
        "#fragment",
        "/",
        "?generation=0",
    ],
)
def test_rejects_noncanonical_source_url_before_file_access(config, suffix):
    with pytest.raises(ValueError, match="source_url"):
        audit_no_da_source(
            "missing.nc",
            config,
            [101],
            source_url=config.analysis_native_url() + suffix,
        )


def test_rejects_assimilated_url_and_conflicting_generation(config):
    with pytest.raises(ValueError, match="source_url"):
        audit_no_da_source(
            "missing.nc",
            config,
            [101],
            source_url=config.analysis_native_url().replace(
                "analysis_assim_no_da", "analysis_assim"
            ),
        )
    with pytest.raises(ValueError, match="generation"):
        audit_no_da_source(
            "missing.nc",
            config,
            [101],
            source_url=config.analysis_native_url() + "?generation=123",
            generation="456",
        )


@pytest.mark.parametrize("generation", [0, True, "", "0", "-1", "1.0", "123 456"])
def test_rejects_invalid_generation(config, generation):
    with pytest.raises(ValueError, match="generation"):
        audit_no_da_source("missing.nc", config, [101], generation=generation)


def test_rejects_wrong_hash_and_symlink(tmp_path, config):
    path = _source(tmp_path, config)
    with pytest.raises(ValueError, match="SHA-256"):
        audit_no_da_source(path, config, [101], expected_sha256="0" * 64)
    link = tmp_path / "linked.nc"
    link.symlink_to(path)
    with pytest.raises(ValueError, match="non-symlink"):
        audit_no_da_source(link, config, [101])


@pytest.mark.parametrize(
    "attribute,value",
    [
        ("model_configuration", "analysis_assim_no_da"),
        ("model_output_type", "reservoir"),
    ],
)
def test_rejects_incorrect_native_configuration_or_family(
    tmp_path, config, attribute, value
):
    path = _source(
        tmp_path, config, changes=lambda ds: ds.attrs.update({attribute: value})
    )
    with pytest.raises(ValueError, match="model_configuration|channel_rt"):
        audit_no_da_source(path, config, [101])


@pytest.mark.parametrize(
    "attribute,value,field",
    [
        ("scale_factor", np.float32(0.02), "scale_bits_hex"),
        ("scale_factor", np.float64(0.01), "scale_dtype"),
        ("add_offset", np.float32(1), "offset_bits_hex"),
    ],
)
def test_encoding_difference_blocks_projection_readiness(
    tmp_path, config, attribute, value, field
):
    path = _source(
        tmp_path,
        config,
        changes=lambda ds: ds.streamflow.attrs.update({attribute: value}),
    )
    report = audit_no_da_source(path, config, [101])
    assert not report.encoding_matches_reference
    assert field in report.encoding_mismatches
    assert not report.coverage_ready_for_projection


def test_missing_reference_ids_are_reported_without_claiming_coverage(tmp_path, config):
    path = _source(tmp_path, config)
    report = audit_no_da_source(path, config, [101, 999])
    assert report.feature_alignment.missing_reference_ids == (999,)
    assert not report.coverage_ready_for_projection


def test_identical_alignment_and_projection_preserve_native_values():
    ids = np.array([101, 179, 181], dtype=np.int64)
    raw = np.array([0, -999900, 708], dtype=np.int32)
    alignment = plan_feature_alignment(ids, ids)
    assert alignment.summary.identical_order
    assert (
        alignment.summary.source_ordered_sha256
        == alignment.summary.reference_ordered_sha256
    )
    assert alignment.source_indices.tolist() == [0, 1, 2]
    assert not alignment.source_indices.flags.writeable
    result = project_raw_streamflow(raw, alignment)
    np.testing.assert_array_equal(result, raw)
    assert result.dtype == np.dtype("int32")
    assert not np.shares_memory(result, raw)


def test_reordered_source_superset_is_joined_by_id():
    source = np.array([4800002, 181, 101, 179], dtype=np.int32)
    reference = np.array([101, 179, 181], dtype=np.int64)
    alignment = plan_feature_alignment(source, reference)
    assert alignment.source_indices.tolist() == [2, 3, 1]
    assert alignment.summary.extra_source_ids == (4800002,)
    assert alignment.summary.missing_reference_ids == ()
    assert not alignment.summary.identical_order
    raw = np.array([12345, 708, 0, -999900], dtype=np.int32)
    np.testing.assert_array_equal(
        project_raw_streamflow(raw, alignment), [0, -999900, 708]
    )
    np.testing.assert_array_equal(source, [4800002, 181, 101, 179])


def test_missing_ids_use_minus_one_and_projection_refuses_them():
    alignment = plan_feature_alignment([101, 179], [181, 101, 999])
    assert alignment.source_indices.tolist() == [-1, 0, -1]
    assert alignment.summary.missing_reference_ids == (181, 999)
    with pytest.raises(ValueError, match="missing reference"):
        project_raw_streamflow(np.array([0, 708], dtype=np.int32), alignment)


def test_project_rejects_duplicate_indices_in_externally_built_alignment():
    alignment = plan_feature_alignment([101, 179], [101, 179])
    invalid = replace(alignment, source_indices=np.array([0, 0], dtype=np.int64))
    with pytest.raises(ValueError, match="Duplicate source indices"):
        project_raw_streamflow(np.array([0, -999900], dtype=np.int32), invalid)


@pytest.mark.parametrize(
    "bad_ids",
    [
        [],
        [101, 101],
        [0, 101],
        [-1, 101],
        [True, False],
        [101.0, 179.0],
        [[101]],
        np.array([2**63], dtype=np.uint64),
    ],
)
@pytest.mark.parametrize("invalid_side", ["source", "reference"])
def test_rejects_invalid_source_and_reference_ids(bad_ids, invalid_side):
    source, reference = (
        (bad_ids, [101]) if invalid_side == "source" else ([101], bad_ids)
    )
    with pytest.raises(ValueError, match="IDs|ID|int64"):
        plan_feature_alignment(source, reference)


def test_ordered_id_hash_normalizes_integer_storage():
    signed = plan_feature_alignment(np.array([101, 179], dtype=np.int32), [101, 179])
    unsigned = plan_feature_alignment(np.array([101, 179], dtype=np.uint64), [101, 179])
    assert (
        signed.summary.source_ordered_sha256 == unsigned.summary.source_ordered_sha256
    )


@pytest.mark.parametrize(
    "raw",
    [
        np.array([0, 708], dtype=float),
        np.array([[0, 708]], dtype=np.int32),
        np.array([0], dtype=np.int32),
    ],
)
def test_project_rejects_decoded_wrong_rank_or_wrong_length(raw):
    alignment = plan_feature_alignment([101, 179], [101])
    with pytest.raises(ValueError, match="int32|length"):
        project_raw_streamflow(raw, alignment)
