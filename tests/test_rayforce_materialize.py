"""Regression tests for the rayforce adapter's to_numpy() materialisation.

Two layers:

* ``table_to_polars`` unit tests with stand-in column objects — no engine
  needed; pin dtype/byte-order/null-sentinel/overflow handling and the
  explicit error for wrappers older than the tested floor.
* End-to-end tests on tiny hand-written CSVs (``tests/fixtures``) that run
  the real engine for groupby_q6, groupby_q9 and join_left, then compare
  with the polars reference through check.py's canonicalisation — the
  same path ``make check`` uses. See ``tests/fixtures/README.md`` for what
  each fixture row exercises.
"""

from __future__ import annotations

import math
import subprocess
import sys
from pathlib import Path

import numpy as np
import polars as pl
import pytest

from bench.adapters.rayforce_adapter import RAYFORCE_PY_MIN, table_to_polars
from bench.check import _canonicalize, _compare

FIXTURES = Path(__file__).parent / "fixtures"
ROOT = Path(__file__).resolve().parents[1]
I64_MIN = np.iinfo(np.int64).min
I64_MAX = np.iinfo(np.int64).max


# ---------------------------------------------------------------------------
# table_to_polars with stand-in columns (engine-independent)
# ---------------------------------------------------------------------------

class _Name:
    def __init__(self, v):
        self.value = v


class _NumpyCol:
    def __init__(self, arr):
        self._arr = arr

    def to_numpy(self):
        return self._arr


class _ListCol:
    def __init__(self, items):
        self._items = items

    def to_list(self):
        return list(self._items)


class _BareCol:
    """Mimics rayforce-py 0.5.x Vector: iterable, no to_numpy/to_list."""

    def __iter__(self):
        return iter([1, 2])


class _FakeTable:
    def __init__(self, cols: dict):
        self._cols = cols

    def columns(self):
        return [_Name(k) for k in self._cols]

    def values(self):
        return list(self._cols.values())


class _ValidityCol(_NumpyCol):
    """Numpy export plus per-element access reporting engine nulls."""

    def __init__(self, arr, null_pos, null):
        super().__init__(arr)
        self._null_pos = set(null_pos)
        self._null = null
        self.queried = []

    def __getitem__(self, i):
        assert type(i) is int  # adapter must pass plain ints
        self.queried.append(i)
        return self._null if i in self._null_pos else int(self._arr[i])


_FAKE_NULL = object()


@pytest.fixture
def fake_null(monkeypatch):
    import bench.adapters.rayforce_adapter as mod
    monkeypatch.setattr(mod, "_engine_null", lambda: _FAKE_NULL)
    return _FAKE_NULL


@pytest.mark.parametrize("dtype", ["<i8", ">i8"])
def test_i64_validity_nulls_only_flagged_sentinels(fake_null, dtype):
    arr = np.array([I64_MAX, I64_MIN, I64_MIN + 1, I64_MIN, 0], dtype=dtype)
    col = _ValidityCol(arr, null_pos=[3], null=fake_null)
    df = table_to_polars(_FakeTable({"v": col}))
    assert df.schema["v"] == pl.Int64
    # slot 1: real INT64_MIN value (valid) kept; slot 3: engine null.
    assert df["v"].to_list() == [int(I64_MAX), int(I64_MIN),
                                 int(I64_MIN) + 1, None, 0]
    assert col.queried == [1, 3]  # only sentinel candidates are inspected


@pytest.mark.parametrize("dtype", ["<i8", ">i8"])
def test_i64_valid_sentinel_never_nulled(fake_null, dtype):
    arr = np.array([I64_MIN, 0], dtype=dtype)
    col = _ValidityCol(arr, null_pos=[], null=fake_null)
    df = table_to_polars(_FakeTable({"v": col}))
    assert df["v"].null_count() == 0
    assert df["v"].to_list() == [int(I64_MIN), 0]


@pytest.mark.parametrize("dtype", ["<i8", ">i8"])
def test_i64_without_validity_metadata_preserves_bits(dtype):
    # _NumpyCol has no __getitem__: no way to tell null from INT64_MIN.
    arr = np.array([5, I64_MIN], dtype=dtype)
    df = table_to_polars(_FakeTable({"v": _NumpyCol(arr)}))
    assert df["v"].to_list() == [5, int(I64_MIN)]


def test_i64_without_importable_engine_null_preserves_bits(monkeypatch):
    import bench.adapters.rayforce_adapter as mod
    monkeypatch.setattr(mod, "_engine_null", lambda: None)
    col = _ValidityCol(np.array([I64_MIN, 1]), null_pos=[0], null=object())
    df = table_to_polars(_FakeTable({"v": col}))
    assert df["v"].to_list() == [int(I64_MIN), 1]
    assert col.queried == []


def test_compare_distinguishes_i64_null_from_int64_min():
    """Negative control: check.py must not equate INT64_MIN with null."""
    with_min = pl.DataFrame({"k": [1, 2], "v": [int(I64_MIN), 0]})
    with_null = pl.DataFrame({"k": [1, 2], "v": [None, 0]},
                             schema={"k": pl.Int64, "v": pl.Int64})
    assert _compare(with_min, with_null) is not None
    assert _compare(with_null, with_min) is not None
    assert _compare(with_min, with_min.clone()) is None
    assert _compare(with_null, with_null.clone()) is None


def test_i64_without_sentinel_is_untouched():
    arr = np.array([1, -1, 2**53 + 1], dtype=np.int64)
    df = table_to_polars(_FakeTable({"v": _NumpyCol(arr)}))
    assert df["v"].null_count() == 0
    assert df["v"].to_list() == [1, -1, 2**53 + 1]  # no float round-trip


def test_f64_nan_kept_and_zero_not_nulled():
    arr = np.array([0.0, math.nan, -0.0, 7.75], dtype=np.float64)
    df = table_to_polars(_FakeTable({"v": _NumpyCol(arr)}))
    assert df.schema["v"] == pl.Float64
    out = df["v"].to_list()
    assert out[0] == 0.0 and out[2] == 0.0 and out[3] == 7.75
    assert math.isnan(out[1])
    # After canonicalisation NaN is null, zero is still zero.
    canon = _canonicalize(df)["v"].to_list()
    assert canon.count(None) == 1
    assert sorted(x for x in canon if x is not None) == [0.0, 0.0, 7.75]


@pytest.mark.parametrize("dtype", [">f8", ">i8", "<f8", "<i8"])
def test_non_native_byte_order_normalised(dtype):
    src = [1, 2, 258] if "i" in dtype else [1.5, -2.25, 1e300]
    arr = np.array(src, dtype=dtype)
    df = table_to_polars(_FakeTable({"v": _NumpyCol(arr)}))
    assert df["v"].to_list() == src
    assert df.schema["v"] in (pl.Int64, pl.Float64)


def test_string_and_list_columns():
    df = table_to_polars(_FakeTable({
        "id": _NumpyCol(np.array(["id001", "id002"])),
        "l": _ListCol([1.0, None]),
    }))
    assert df.schema["id"] == pl.String
    assert df["id"].to_list() == ["id001", "id002"]
    assert df["l"].to_list() == [1.0, None]


def test_old_wrapper_without_export_raises_clear_error():
    with pytest.raises(RuntimeError, match=rf"rayforce-py>={RAYFORCE_PY_MIN}"):
        table_to_polars(_FakeTable({"v": _BareCol()}))


# ---------------------------------------------------------------------------
# End-to-end against the real engine (tiny fixtures)
# ---------------------------------------------------------------------------

try:
    import rayforce
    _RF_VERSION = str(rayforce.version)
except ImportError:  # unit tests above still run without the engine
    rayforce = None
    _RF_VERSION = "0"


def _version_tuple(v: str):
    return tuple(int(p) for p in v.split("+")[0].split(".")[:3] if p.isdigit())


pytestmark_engine = pytest.mark.skipif(
    rayforce is None
    or _version_tuple(_RF_VERSION) < _version_tuple(RAYFORCE_PY_MIN),
    reason=f"needs rayforce-py>={RAYFORCE_PY_MIN} (found {_RF_VERSION})",
)


def _materialize(adapter_cls_name: str, op: str):
    if adapter_cls_name == "rayforce":
        from bench.adapters.rayforce_adapter import RayforceAdapter as A
    else:
        from bench.adapters.polars_adapter import PolarsAdapter as A
    a = A()
    if op.startswith("join_"):
        a.load_data(FIXTURES / "left.csv", table_name="left")
        return a.materialize(op, right_path=FIXTURES / "right.csv")
    a.load_data(FIXTURES / "gb.csv")
    return a.materialize(op)


@pytestmark_engine
@pytest.mark.parametrize("op", ["groupby_q6", "groupby_q9", "join_left"])
def test_matches_polars_reference(op):
    ref = _materialize("polars", op)
    got = _materialize("rayforce", op)
    assert _compare(ref, got) is None


def _rows(df, keys, val):
    c = _canonicalize(df)
    return {tuple(r[k] for k in keys): r[val] for r in c.iter_rows(named=True)}


@pytestmark_engine
def test_q6_std_of_one_is_null_but_equal_values_give_zero():
    raw = _materialize("rayforce", "groupby_q6")
    assert raw.schema["v3_std"] == pl.Float64
    assert "_cnt" not in raw.columns
    std = _rows(raw, ("id4", "id5"), "v3_std")
    assert std[(1, 1)] is None                      # n=1 → typed null
    assert std[(4, 4)] == 0.0                       # genuine zero, not null
    assert std[(2, 1)] == pytest.approx(math.sqrt(2.0), rel=1e-9)
    assert std[(3, 2)] == pytest.approx(2.5166114784235836, rel=1e-9)


@pytestmark_engine
def test_q9_r2_null_for_n1_and_constant_and_values_otherwise():
    raw = _materialize("rayforce", "groupby_q9")
    assert raw.schema["r2"] == pl.Float64
    assert "_cnt" not in raw.columns
    r2 = _rows(raw, ("id2", "id4"), "r2")
    assert r2[("id001", 1)] is None                 # n=1
    assert r2[("id002", 2)] is None                 # constant v1 → NaN
    assert r2[("id004", 4)] == pytest.approx(1.0, rel=1e-9)
    assert r2[("id003", 3)] == pytest.approx(27 / 28, rel=1e-9)


@pytestmark_engine
def test_join_left_unmatched_null_vs_matched_zero():
    raw = _materialize("rayforce", "join_left")
    assert raw.schema["v2"] == pl.Float64
    v2_raw = dict(zip(raw["id1"].to_list(), raw["v2"].to_list()))
    assert v2_raw[1] == 0.0 and not math.isnan(v2_raw[1])
    assert math.isnan(v2_raw[3])                    # 0Nf → NaN, not 0.0
    v2 = _rows(raw, ("id1",), "v2")
    assert v2 == {(1,): 0.0, (2,): 7.75, (3,): None}


@pytestmark_engine
def test_compare_detects_null_vs_zero_swap():
    """Negative control: the check must fail if null and 0.0 are confused."""
    ref = _materialize("polars", "join_left")
    got = _materialize("rayforce", "join_left")
    zeroed = got.with_columns(pl.col("v2").fill_nan(0.0))
    assert _compare(ref, zeroed) is not None
    nulled = got.with_columns(
        pl.when(pl.col("id1") == 1).then(None).otherwise(pl.col("v2")).alias("v2"))
    assert _compare(ref, nulled) is not None


@pytestmark_engine
@pytest.mark.parametrize("op", ["groupby_q6", "groupby_q9", "join_left"])
def test_check_worker_ipc_roundtrip(op):
    """Same subprocess + Arrow IPC path `make check` uses."""
    cmd = [sys.executable, "-m", "bench.check_worker", "--adapter", "rayforce",
           "--op", op]
    if op.startswith("join_"):
        cmd += ["--data", str(FIXTURES / "left.csv"),
                "--right", str(FIXTURES / "right.csv")]
    else:
        cmd += ["--data", str(FIXTURES / "gb.csv")]
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, timeout=120)
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    import io
    got = pl.read_ipc(io.BytesIO(proc.stdout))
    assert _compare(_materialize("polars", op), got) is None


def _rf_i64_vector(items):
    return rayforce.Vector(items=items, ray_type=rayforce.I64)


@pytestmark_engine
def test_real_i64_vectors_share_bytes_but_differ_in_validity():
    """Engine fact the adapter relies on: same buffer, different validity."""
    real_min = _rf_i64_vector([-2**63, 0])
    null_vec = _rf_i64_vector([None, 0])
    a, b = np.asarray(real_min.to_numpy()), np.asarray(null_vec.to_numpy())
    assert a.dtype == b.dtype == np.int64
    assert a.tobytes() == b.tobytes()
    assert real_min[0] is not rayforce.Null
    assert null_vec[0] is rayforce.Null


@pytestmark_engine
def test_real_i64_min_value_is_preserved():
    df = table_to_polars(_FakeTable({"v": _rf_i64_vector([-2**63, 0])}))
    assert df.schema["v"] == pl.Int64
    assert df["v"].to_list() == [-2**63, 0]
    assert df["v"].null_count() == 0


@pytestmark_engine
def test_real_i64_null_becomes_polars_null():
    df = table_to_polars(_FakeTable({"v": _rf_i64_vector([None, 0])}))
    assert df.schema["v"] == pl.Int64
    assert df["v"].to_list() == [None, 0]


@pytestmark_engine
def test_real_i64_min_and_null_compare_unequal():
    got_min = table_to_polars(_FakeTable({"v": _rf_i64_vector([-2**63, 0])}))
    got_null = table_to_polars(_FakeTable({"v": _rf_i64_vector([None, 0])}))
    assert _compare(got_min, got_null) is not None
    assert _compare(pl.DataFrame({"v": [-2**63, 0]}), got_min) is None
    assert _compare(pl.DataFrame({"v": [None, 0]},
                                 schema={"v": pl.Int64}), got_null) is None
