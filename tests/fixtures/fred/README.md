Hand-written ALFRED-shaped fixtures (not real data) for `fred/series/observations`,
`output_type=1`, paginated with `limit=2`. Series CPIAUCSL:

- 2014-12-01: value 100 from vintage 2015-02-01, withdrawn (".") from vintage 2015-03-01.
- 2015-01-01: value 101 from vintage 2015-02-01, revised to 102 from vintage 2015-03-15.
- Earliest vintage is 2015-02-01 (flag `alfred_first_vintage`).
- 2015-03-01 is EST and 2015-03-15 is EDT (US DST began 2015-03-08).

Release-calendar fixtures (`fred/release/dates`, release 10, limit=2): page1/page2 hold 3
dates (2027-01-10, 02-10, 03-10); `rescheduled` holds only 2027-01-12; `empty` holds none.
