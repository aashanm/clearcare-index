# Test fixtures

Tiny, hand-written, **synthetic** files shaped like the official sources (column names and
layout copied from the real files; every value invented). Never commit real data here.

* `reference/catalog.json`: DCAT-US catalog shaped like https://data.cms.gov/data.json
* `reference/pos.csv`: POS "Hospital & other" extract columns (subset)
* `reference/enrollments.csv`: Hospital Enrollments columns
* `reference/addendum_b.txt`: OPPS Addendum B text layout (zipped in tests)
* `reference/clfs.csv`: CLFS public use file CSV layout (zipped in tests)
* `reference/license_page.html`, `quarter_page.html`: cms.gov page fragments
* NPPES: built in `tests/test_reference.py` from the real header names
