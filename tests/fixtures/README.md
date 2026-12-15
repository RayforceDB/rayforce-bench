Hand-written fixtures for `tests/test_rayforce_materialize.py`.

- `gb.csv` (groupby layout):
  - q6 `(id4,id5)`: `(1,1)` has one row → std null; `(4,4)` has two equal
    `v3` → std is a genuine `0.0`; `(2,1)`, `(3,2)` are ordinary.
  - q9 `(id2,id4)`: `(id001,1)` n=1 → null; `(id002,2)` constant `v1` → NaN;
    `(id004,4)` perfectly correlated → 1.0; `(id003,3)` ordinary.
- `left.csv` / `right.csv` (join layout): left row 1 matches a right row
  with `v2=0.0` (must stay 0.0), row 2 matches `v2=7.75`, row 3 is
  unmatched (`v2` must be null). Right row 9 is right-only.
