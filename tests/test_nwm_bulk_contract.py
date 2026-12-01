"""Offline synthetic L0 contracts for the proposed NWM bulk scientific layer.

These tests exercise a minimal source-independent validator; they do not
measure downloads, Zarr, native-file integrity or national query latency.
"""

import dataclasses

import numpy as np
import pytest
import xarray as xr

from streamflow_getter.nwm_bulk_contract import (
    decode_raw_streamflow,
    inspect_native_channel_dataset,
    validate_same_cycle,
)

EPOCH_MINUTES = 29609280  # 2026-04-19 00:00:00 UTC, observed local L1 source


def make_dataset(*, ids=(77, 101, 9001), raw=(0, -999900, 708), lead=1,
                 reference=EPOCH_MINUTES, version="v3.0", scale=np.float32(0.01)):
    """Make an intentionally *raw-encoded* NWM-like xarray dataset."""
    ids = np.asarray(ids)
    raw = np.asarray(raw, dtype=np.int32)
    return xr.Dataset(
        data_vars={
            "streamflow": ("feature_id", raw, {
                "_FillValue": np.int32(-999900),
                "missing_value": np.int32(-999900),
                "scale_factor": scale,
                "add_offset": np.float32(0.0),
                "units": "m3 s-1",
            }),
        },
        coords={
            "feature_id": ("feature_id", ids),
            "reference_time": ("reference_time", [reference], {
                "units": "minutes since 1970-01-01 00:00:00 UTC",
            }),
            "time": ("time", [reference + lead * 60], {
                "units": "minutes since 1970-01-01 00:00:00 UTC",
            }),
        },
        attrs={"NWM_version_number": version},
    )


def test_l0_preserves_valid_zero_and_missing_fill():
    ds = make_dataset()
    meta = inspect_native_channel_dataset(ds)
    assert meta.feature_count == 3
    assert meta.raw_dtype == "int32"
    assert meta.missing_value == -999900
    assert meta.lead_minutes == 60
    actual = decode_raw_streamflow(
        ds["streamflow"].values,
        fill_value=meta.missing_value,
        scale_factor=ds.streamflow.attrs["scale_factor"],
        add_offset=ds.streamflow.attrs["add_offset"],
    )
    assert actual.dtype == np.float64
    assert actual[0] == 0.0
    assert np.isnan(actual[1])
    assert actual[2] == 7.079999841749668


def test_l0_scale_factor_retains_binary_float32_precision():
    ds = make_dataset(ids=(101, 179, 180), raw=(38, 708, -999900))
    meta = inspect_native_channel_dataset(ds)
    assert meta.scale_dtype == "float32"
    assert bytes.fromhex(meta.scale_bits_hex) == np.float32(0.01).astype("<f4").tobytes()
    assert np.float64(ds.streamflow.attrs["scale_factor"]) == 0.009999999776482582


def test_l0_reach_order_fingerprint_is_order_sensitive():
    a = inspect_native_channel_dataset(make_dataset(ids=(9001, 77, 101), lead=1))
    b = inspect_native_channel_dataset(make_dataset(ids=(77, 101, 9001), lead=2))
    assert a.ordered_feature_sha256 != b.ordered_feature_sha256
    assert a.feature_count == b.feature_count
    with pytest.raises(ValueError, match="ordered_feature_sha256"):
        validate_same_cycle([a, b], [1, 2])


@pytest.mark.parametrize("bad_ids", [(0, 1, 3), (-1, 2, 3), (1, 1, 2), (1.0, 2.0, 3.0)])
def test_l0_rejects_invalid_feature_ids(bad_ids):
    with pytest.raises(ValueError, match="feature_id"):
        inspect_native_channel_dataset(make_dataset(ids=bad_ids))


def test_l0_accepts_noncontiguous_shuffled_positive_ids():
    meta = inspect_native_channel_dataset(make_dataset(ids=(9001, 77, 101)))
    assert meta.feature_count == 3


def test_l0_rejects_accidentally_cf_decoded_flow():
    ds = make_dataset()
    ds["streamflow"] = ds["streamflow"].astype(np.float64)
    with pytest.raises(ValueError, match="native int32"):
        inspect_native_channel_dataset(ds)


@pytest.mark.parametrize("field", ["_FillValue", "missing_value", "scale_factor", "add_offset", "units"])
def test_l0_rejects_missing_encoding_metadata(field):
    ds = make_dataset()
    del ds.streamflow.attrs[field]
    with pytest.raises(ValueError, match="Missing native streamflow attribute"):
        inspect_native_channel_dataset(ds)


def test_l0_rejects_source_version_mismatch():
    a = inspect_native_channel_dataset(make_dataset(lead=1))
    b = inspect_native_channel_dataset(make_dataset(lead=2, version="v3.1"))
    with pytest.raises(ValueError, match="nwm_version"):
        validate_same_cycle([a, b], [1, 2])


def test_l0_rejects_duplicate_time_or_invalid_lead():
    a = inspect_native_channel_dataset(make_dataset(lead=1))
    b = inspect_native_channel_dataset(make_dataset(lead=2))
    with pytest.raises(ValueError, match="Duplicate lead"):
        validate_same_cycle([a, b], [1, 1])
    with pytest.raises(ValueError, match="Incorrect UTC"):
        validate_same_cycle([a, b], [1, 3])


def test_l0_same_valid_time_from_different_forecast_cycles_is_distinct():
    a = inspect_native_channel_dataset(make_dataset(lead=2, reference=EPOCH_MINUTES))
    b = inspect_native_channel_dataset(make_dataset(lead=1, reference=EPOCH_MINUTES + 60))
    assert a.valid_minutes == b.valid_minutes
    assert a.reference_minutes != b.reference_minutes
    with pytest.raises(ValueError, match="reference_minutes"):
        validate_same_cycle([a, b], [2, 1])


def test_l0_rejects_missing_utc_units():
    ds = make_dataset()
    ds.time.attrs["units"] = "hours since 1970-01-01"
    with pytest.raises(ValueError, match="Unsupported UTC encoding for time"):
        inspect_native_channel_dataset(ds)


def test_l0_rejects_missing_version_metadata():
    ds = make_dataset()
    del ds.attrs["NWM_version_number"]
    with pytest.raises(ValueError, match="Missing NWM version"):
        inspect_native_channel_dataset(ds)


def test_l0_compatible_18_leads_as_metadata_only():
    snapshots = [inspect_native_channel_dataset(make_dataset(lead=h)) for h in range(1, 19)]
    validate_same_cycle(snapshots, list(range(1, 19)))
    assert [x.lead_minutes for x in snapshots] == [60*h for h in range(1, 19)]


def test_l0_rejects_changed_native_encoding():
    a = inspect_native_channel_dataset(make_dataset(lead=1))
    b = inspect_native_channel_dataset(make_dataset(lead=2, scale=np.float32(0.02)))
    with pytest.raises(ValueError, match="scale_bits_hex"):
        validate_same_cycle([a, b], [1, 2])


def test_l0_metadata_record_is_immutable():
    meta = inspect_native_channel_dataset(make_dataset())
    with pytest.raises(dataclasses.FrozenInstanceError):
        meta.feature_count = 99


def test_l0_decode_matches_xarray_cf_on_all_fixture_values():
    ds = make_dataset(ids=(1, 2, 3, 4, 5), raw=(0, 38, -999900, 708, 1))
    raw = np.asarray(ds.streamflow.values, dtype=np.int32)
    attrs = dict(ds.streamflow.attrs)
    decoded = xr.decode_cf(ds, mask_and_scale=True)["streamflow"].values
    ours = decode_raw_streamflow(
        raw,
        fill_value=int(attrs["_FillValue"]),
        scale_factor=attrs["scale_factor"],
        add_offset=attrs["add_offset"],
    )
    np.testing.assert_array_equal(ours, decoded, strict=True)
