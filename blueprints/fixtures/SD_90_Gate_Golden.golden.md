# Plan: SD-90 Gate Fixture

**Source:** `SD_90_Gate_Golden.contract.md`. This overlay carries milestone structure only.

**Starting Number:** 1

**Global sections:** §1 + §2

1. **M1 - Alpha (Covers Contract §4.1).** Write `double` in `gate_pair.py` with its unit tests.
   REQUIRED test `test_double_of_three`: `double(3) == 6`.

2. **M2 - Beta (Covers Contract §4.2).** Add `negate` to `gate_pair.py` with its unit tests.
   REQUIRED test `test_negate_of_four`: `negate(4) == -4`.
