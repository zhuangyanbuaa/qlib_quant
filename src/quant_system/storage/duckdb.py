"""DuckDB analytical views over immutable Parquet datasets."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from types import TracebackType
from zoneinfo import ZoneInfo

import duckdb
import pandas as pd


class DuckDBAnalytics:
    """Own the local analytical database and its rebuildable views."""

    def __init__(
        self,
        database_path: Path,
        daily_prices_root: Path,
        news_articles_root: Path | None = None,
        company_events_root: Path | None = None,
    ) -> None:
        self.database_path = database_path.resolve()
        self.daily_prices_root = daily_prices_root.resolve()
        raw_root = self.daily_prices_root.parent
        self.news_articles_root = (
            news_articles_root.resolve() if news_articles_root else raw_root / "news"
        )
        self.company_events_root = (
            company_events_root.resolve() if company_events_root else raw_root / "company_events"
        )
        self.security_lifecycle_root = raw_root / "security_lifecycle"
        self.intraday_snapshots_root = raw_root / "intraday_snapshots"
        self.market_observations_root = raw_root / "market_observations"
        self.macro_observations_root = raw_root / "macro_observations"
        self.macro_release_fetches_root = raw_root / "macro_release_fetches"
        self.macro_release_dates_root = raw_root / "macro_release_dates"
        self.manual_events_root = raw_root / "manual_events"
        self.federal_register_root = raw_root / "federal_register_documents"
        self.survey_observations_root = raw_root / "survey_observations"
        self.earnings_calendar_fetches_root = raw_root / "earnings_calendar_fetches"
        self.earnings_calendar_upcoming_root = raw_root / "earnings_calendar_upcoming"
        self.option_quotes_root = raw_root / "option_quotes"
        self.option_fetch_runs_root = raw_root / "option_fetch_runs"
        self.industry_observations_root = raw_root / "industry_observations"
        self.industry_fetch_runs_root = raw_root / "industry_fetch_runs"
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = duckdb.connect(str(self.database_path))

    def refresh_views(self) -> None:
        """Create raw and deduplicated analytical views."""
        self._refresh_daily_price_views()
        self._refresh_news_views()
        self._refresh_company_event_views()
        self._refresh_lifecycle_views()
        self._refresh_intraday_views()
        self._refresh_market_context_views()

    def refresh_macro_views(self) -> None:
        """Register macro views separately so refresh_views() never depends on them (D-B13)."""
        if list(self.macro_observations_root.rglob("*.parquet")):
            self._create_raw_view_from_parquet(
                "raw_macro_observations", self.macro_observations_root
            )
        else:
            self.connection.execute("""
                CREATE OR REPLACE VIEW raw_macro_observations AS SELECT
                CAST(NULL AS VARCHAR) AS series_id, CAST(NULL AS DATE) AS observation_date,
                CAST(NULL AS DOUBLE) AS value, CAST(NULL AS VARCHAR) AS units,
                CAST(NULL AS TIMESTAMPTZ) AS released_at_utc,
                CAST(NULL AS DATE) AS realtime_end,
                CAST(NULL AS VARCHAR) AS source, CAST(NULL AS VARCHAR) AS source_version,
                CAST(NULL AS TIMESTAMPTZ) AS fetched_at_utc,
                CAST(NULL AS TIMESTAMPTZ) AS available_at_utc,
                CAST(NULL AS VARCHAR) AS ingestion_run_id, CAST(NULL AS BOOLEAN) AS is_stale,
                CAST([] AS VARCHAR[]) AS quality_flags, CAST(NULL AS VARCHAR) AS filename
                WHERE false
            """)
        # One row per (series_id, observation_date, released_at_utc); raw stays append-only.
        self.connection.execute("""
            CREATE OR REPLACE VIEW macro_observations AS
            SELECT * EXCLUDE (_row_number, filename) FROM (
                SELECT *, row_number() OVER (
                    PARTITION BY series_id, observation_date, released_at_utc
                    ORDER BY fetched_at_utc DESC, filename DESC
                ) AS _row_number FROM raw_macro_observations
            ) WHERE _row_number = 1
        """)
        self._refresh_macro_event_views()

    def _refresh_macro_event_views(self) -> None:
        sources = (
            ("raw_macro_release_fetches", self.macro_release_fetches_root,
             "CAST(NULL AS BIGINT) AS release_id, CAST(NULL AS BIGINT) AS row_count,"),
            ("raw_macro_release_dates", self.macro_release_dates_root,
             "CAST(NULL AS BIGINT) AS release_id, CAST(NULL AS VARCHAR) AS release_name, "
             "CAST(NULL AS DATE) AS release_date, CAST(NULL AS VARCHAR) AS local_time, "
             "CAST(NULL AS VARCHAR) AS timezone, "
             "CAST(NULL AS TIMESTAMPTZ) AS scheduled_at_utc,"),
            ("raw_manual_events", self.manual_events_root,
             "CAST(NULL AS VARCHAR) AS event_id, CAST(NULL AS VARCHAR) AS event_type, "
             "CAST(NULL AS DATE) AS event_date, CAST(NULL AS VARCHAR) AS local_time, "
             "CAST(NULL AS VARCHAR) AS timezone, CAST(NULL AS VARCHAR) AS title, "
             "CAST(NULL AS VARCHAR) AS source_url, CAST(NULL AS VARCHAR) AS note,"),
            ("raw_federal_register_documents", self.federal_register_root,
             "CAST(NULL AS VARCHAR) AS document_number, CAST(NULL AS DATE) AS publication_date, "
             "CAST(NULL AS VARCHAR) AS title, CAST(NULL AS VARCHAR) AS type, "
             "CAST(NULL AS VARCHAR) AS abstract, CAST(NULL AS VARCHAR) AS html_url, "
             "CAST(NULL AS VARCHAR) AS pdf_url, CAST([] AS VARCHAR[]) AS agency_slugs, "
             "CAST(NULL AS VARCHAR) AS matched_query,"),
            ("raw_survey_observations", self.survey_observations_root,
             "CAST(NULL AS VARCHAR) AS series_id, CAST(NULL AS DATE) AS observation_date, "
             "CAST(NULL AS DOUBLE) AS value, CAST(NULL AS VARCHAR) AS units,"),
            ("raw_earnings_calendar_fetches", self.earnings_calendar_fetches_root,
             "CAST(NULL AS BIGINT) AS row_count,"),
            ("raw_earnings_calendar_upcoming", self.earnings_calendar_upcoming_root,
             "CAST(NULL AS VARCHAR) AS symbol, CAST(NULL AS VARCHAR) AS name, "
             "CAST(NULL AS DATE) AS report_date, CAST(NULL AS DATE) AS fiscal_date_ending, "
             "CAST(NULL AS DOUBLE) AS estimate, CAST(NULL AS VARCHAR) AS currency, "
             "CAST(NULL AS VARCHAR) AS time_of_day,"),
            ("raw_option_quotes", self.option_quotes_root,
             "CAST(NULL AS VARCHAR) AS contract_symbol, CAST(NULL AS VARCHAR) AS symbol, "
             "CAST(NULL AS DATE) AS expiry, CAST(NULL AS VARCHAR) AS \"right\", "
             "CAST(NULL AS DOUBLE) AS strike, CAST(NULL AS DOUBLE) AS bid, "
             "CAST(NULL AS DOUBLE) AS ask, CAST(NULL AS DOUBLE) AS last_price, "
             "CAST(NULL AS TIMESTAMPTZ) AS last_trade_utc, CAST(NULL AS BIGINT) AS volume, "
             "CAST(NULL AS BIGINT) AS open_interest, "
             "CAST(NULL AS DOUBLE) AS implied_volatility, "
             "CAST(NULL AS DOUBLE) AS underlying_price, "
             "CAST(NULL AS TIMESTAMPTZ) AS underlying_time_utc, "
             "CAST(NULL AS DATE) AS quote_session, CAST(NULL AS VARCHAR) AS purpose, "
             "CAST(NULL AS DATE) AS earnings_date,"),
            ("raw_option_fetch_runs", self.option_fetch_runs_root,
             "CAST(NULL AS VARCHAR) AS symbol, CAST(NULL AS DATE) AS quote_session, "
             "CAST(NULL AS BIGINT) AS row_count, CAST(NULL AS VARCHAR) AS status,"),
        )  # fmt: skip
        for view, root, columns in sources:
            if list(root.rglob("*.parquet")):
                self._create_raw_view_from_parquet(view, root)
            else:
                self.connection.execute(
                    f"CREATE OR REPLACE VIEW {view} AS SELECT {columns} "
                    "CAST(NULL AS VARCHAR) AS source, CAST(NULL AS VARCHAR) AS source_version, "
                    "CAST(NULL AS TIMESTAMPTZ) AS fetched_at_utc, "
                    "CAST(NULL AS TIMESTAMPTZ) AS available_at_utc, "
                    "CAST(NULL AS VARCHAR) AS ingestion_run_id, CAST(NULL AS BOOLEAN) AS is_stale, "
                    "CAST([] AS VARCHAR[]) AS quality_flags, CAST(NULL AS VARCHAR) AS filename "
                    "WHERE false"
                )
        self.connection.execute(
            "CREATE OR REPLACE VIEW macro_release_fetches AS "
            "SELECT * EXCLUDE (filename) FROM raw_macro_release_fetches"
        )
        self.connection.execute(
            "CREATE OR REPLACE VIEW macro_release_dates AS "
            "SELECT * EXCLUDE (filename) FROM raw_macro_release_dates"
        )
        self.connection.execute(
            "CREATE OR REPLACE VIEW manual_events AS "
            "SELECT * EXCLUDE (filename) FROM raw_manual_events"
        )
        # B1.3 views: every fetched row is kept; readers pick the row (D-C1, D-C2).
        for view in (
            "federal_register_documents",
            "survey_observations",
            "earnings_calendar_fetches",
            "earnings_calendar_upcoming",
            "option_quotes",
            "option_fetch_runs",
        ):
            self.connection.execute(
                f"CREATE OR REPLACE VIEW {view} AS SELECT * EXCLUDE (filename) FROM raw_{view}"
            )

    def refresh_industry_views(self) -> None:
        """Register industry views on their own; display only, no other view depends on them."""
        sources = (
            ("raw_industry_observations", self.industry_observations_root,
             "CAST(NULL AS VARCHAR) AS series_id, CAST(NULL AS DATE) AS period_start, "
             "CAST(NULL AS DATE) AS period_end, CAST(NULL AS VARCHAR) AS period_type, "
             "CAST(NULL AS DOUBLE) AS value, CAST(NULL AS VARCHAR) AS units, "
             "CAST(NULL AS VARCHAR) AS entry_method, CAST(NULL AS VARCHAR) AS source_url, "
             "CAST(NULL AS VARCHAR) AS source_locator, CAST(NULL AS DATE) AS published_date,"),
            ("raw_industry_fetch_runs", self.industry_fetch_runs_root,
             "CAST(NULL AS VARCHAR) AS status, CAST(NULL AS BIGINT) AS rows_seen, "
             "CAST(NULL AS BIGINT) AS rows_written,"),
        )  # fmt: skip
        for view, root, columns in sources:
            if list(root.rglob("*.parquet")):
                self._create_raw_view_from_parquet(view, root)
            else:
                self.connection.execute(
                    f"CREATE OR REPLACE VIEW {view} AS SELECT {columns} "
                    "CAST(NULL AS VARCHAR) AS source, CAST(NULL AS VARCHAR) AS source_version, "
                    "CAST(NULL AS TIMESTAMPTZ) AS fetched_at_utc, "
                    "CAST(NULL AS TIMESTAMPTZ) AS available_at_utc, "
                    "CAST(NULL AS VARCHAR) AS ingestion_run_id, CAST(NULL AS BOOLEAN) AS is_stale, "
                    "CAST([] AS VARCHAR[]) AS quality_flags, CAST(NULL AS VARCHAR) AS filename "
                    "WHERE false"
                )
        for view in ("industry_observations", "industry_fetch_runs"):
            self.connection.execute(
                f"CREATE OR REPLACE VIEW {view} AS SELECT * EXCLUDE (filename) FROM raw_{view}"
            )

    def query_industry_observations(
        self, *, cutoff_utc: datetime, series_ids: tuple[str, ...] | None = None
    ) -> pd.DataFrame:
        """Per (series_id, period_end), the latest fetched row of a successful run (D-I13).

        Rows whose run has no success marker at the cutoff are invisible.
        Requires ``refresh_industry_views()``.
        """
        cutoff = self._utc_cutoff(cutoff_utc)
        parameters: list[object] = [cutoff] * 4
        series_filter = ""
        if series_ids is not None:
            series_filter = "AND series_id IN (SELECT unnest(?::VARCHAR[]))"
            parameters.append(list(series_ids))
        return self.connection.execute(
            f"""
            SELECT * EXCLUDE (_row_number, filename) FROM (
                SELECT *, row_number() OVER (
                    PARTITION BY series_id, period_end
                    ORDER BY fetched_at_utc DESC, filename DESC
                ) AS _row_number FROM raw_industry_observations
                WHERE ingestion_run_id IN (
                    SELECT ingestion_run_id FROM raw_industry_fetch_runs
                    WHERE status = 'success' AND fetched_at_utc <= ? AND available_at_utc <= ?
                ) AND fetched_at_utc <= ? AND available_at_utc <= ? {series_filter}
            ) WHERE _row_number = 1 ORDER BY series_id, period_end
            """,
            parameters,
        ).fetchdf()

    def query_federal_register_documents(
        self, *, cutoff_utc: datetime, published_since: date | None = None
    ) -> pd.DataFrame:
        """Per document_number, the row known at the cutoff (requires refresh_macro_views()).

        Only rows with ``available_at_utc <= cutoff`` count. Among them the row with the
        latest ``fetched_at_utc <= cutoff`` wins; a document first fetched after the
        cutoff (backfill) falls back to its earliest fetched row.
        """
        cutoff = self._utc_cutoff(cutoff_utc)
        parameters: list[object] = [cutoff, cutoff, cutoff]
        since_filter = ""
        if published_since is not None:
            since_filter = "AND publication_date >= ?"
            parameters.append(published_since)
        return self.connection.execute(
            f"""
            SELECT * EXCLUDE (_row_number, _fetched_by_cutoff, _distance) FROM (
                SELECT *, row_number() OVER (
                    PARTITION BY document_number
                    ORDER BY _fetched_by_cutoff DESC, _distance ASC
                ) AS _row_number FROM (
                    SELECT *, fetched_at_utc <= ? AS _fetched_by_cutoff,
                        CASE WHEN fetched_at_utc <= ?
                            THEN -epoch_us(fetched_at_utc) ELSE epoch_us(fetched_at_utc)
                        END AS _distance
                    FROM federal_register_documents
                    WHERE available_at_utc <= ? {since_filter}
                )
            ) WHERE _row_number = 1 ORDER BY publication_date, document_number
            """,
            parameters,
        ).fetchdf()

    def query_survey_observations(
        self, *, cutoff_utc: datetime, series_ids: tuple[str, ...] | None = None
    ) -> pd.DataFrame:
        """Per (series_id, observation_date), the latest fetch known at the cutoff.

        Requires ``refresh_macro_views()``. Only rows fetched / available by the cutoff
        count, and rows whose observation_date is after the cutoff's New York date are
        ignored (a future-dated row can never be known).
        """
        cutoff = self._utc_cutoff(cutoff_utc)
        cutoff_date_ny = cutoff.astimezone(ZoneInfo("America/New_York")).date()
        parameters: list[object] = [cutoff, cutoff, cutoff_date_ny]
        series_filter = ""
        if series_ids is not None:
            series_filter = "AND series_id IN (SELECT unnest(?::VARCHAR[]))"
            parameters.append(list(series_ids))
        return self.connection.execute(
            f"""
            SELECT * EXCLUDE (_row_number, filename) FROM (
                SELECT *, row_number() OVER (
                    PARTITION BY series_id, observation_date
                    ORDER BY fetched_at_utc DESC, filename DESC
                ) AS _row_number FROM raw_survey_observations
                WHERE available_at_utc <= ? AND fetched_at_utc <= ?
                  AND observation_date <= ? {series_filter}
            ) WHERE _row_number = 1 ORDER BY series_id, observation_date
            """,
            parameters,
        ).fetchdf()

    def query_earnings_calendar_upcoming(
        self, *, cutoff_utc: datetime, symbols: tuple[str, ...] | None = None
    ) -> pd.DataFrame:
        """Rows of the latest successful snapshot with ``fetched_at_utc <= cutoff``.

        An empty latest snapshot returns no rows. Requires ``refresh_macro_views()``.
        """
        parameters: list[object] = [self._utc_cutoff(cutoff_utc)]
        symbol_filter = ""
        if symbols is not None:
            symbol_filter = "WHERE u.symbol IN (SELECT unnest(?::VARCHAR[]))"
            parameters.append([symbol.upper() for symbol in symbols])
        return self.connection.execute(
            f"""
            WITH latest AS (
                SELECT ingestion_run_id FROM raw_earnings_calendar_fetches
                WHERE fetched_at_utc <= ?
                ORDER BY fetched_at_utc DESC, filename DESC LIMIT 1
            )
            SELECT u.* FROM earnings_calendar_upcoming u
            JOIN latest l USING (ingestion_run_id)
            {symbol_filter}
            ORDER BY u.report_date, u.symbol
            """,
            parameters,
        ).fetchdf()

    def query_option_quotes(
        self, *, cutoff_utc: datetime, symbols: tuple[str, ...] | None = None
    ) -> pd.DataFrame:
        """Rows of the latest run per (symbol, quote_session) known at the cutoff.

        The latest run marker with ``fetched_at_utc <= cutoff`` decides; only that run's
        rows are returned, so contracts of different runs are never mixed. An empty or
        failed latest run yields no rows (missing). Intraday runs (null quote_session)
        are ignored. Requires ``refresh_macro_views()``.
        """
        cutoff = self._utc_cutoff(cutoff_utc)
        parameters: list[object] = [cutoff, cutoff]
        symbol_filter = ""
        if symbols is not None:
            symbol_filter = "AND symbol IN (SELECT unnest(?::VARCHAR[]))"
            parameters.append([symbol.upper() for symbol in symbols])
        return self.connection.execute(
            f"""
            WITH latest AS (
                SELECT symbol, quote_session, ingestion_run_id, status FROM (
                    SELECT *, row_number() OVER (
                        PARTITION BY symbol, quote_session
                        ORDER BY fetched_at_utc DESC, filename DESC
                    ) AS _row_number FROM raw_option_fetch_runs
                    WHERE fetched_at_utc <= ? AND available_at_utc <= ?
                      AND quote_session IS NOT NULL {symbol_filter}
                ) WHERE _row_number = 1 AND status = 'ok'
            )
            SELECT q.* FROM option_quotes q
            JOIN latest l ON q.ingestion_run_id = l.ingestion_run_id
                AND q.symbol = l.symbol AND q.quote_session = l.quote_session
            ORDER BY q.symbol, q.quote_session, q.expiry, q.purpose, q."right", q.strike
            """,
            parameters,
        ).fetchdf()

    def query_macro_release_dates(
        self, *, cutoff_utc: datetime, release_ids: tuple[int, ...] | None = None
    ) -> pd.DataFrame:
        """Snapshot semantics: per release_id, the dates of the latest successful fetch.

        Only fetches with ``fetched_at_utc <= cutoff`` count; an empty latest snapshot
        returns no rows for that release (dates dropped by the provider are not kept).
        Requires ``refresh_macro_views()``.
        """
        parameters: list[object] = [self._utc_cutoff(cutoff_utc)]
        release_filter = ""
        if release_ids is not None:
            release_filter = "AND release_id IN (SELECT unnest(?::BIGINT[]))"
            parameters.append(list(release_ids))
        return self.connection.execute(
            f"""
            WITH latest AS (
                SELECT release_id, ingestion_run_id FROM (
                    SELECT *, row_number() OVER (
                        PARTITION BY release_id ORDER BY fetched_at_utc DESC, filename DESC
                    ) AS _row_number FROM raw_macro_release_fetches
                    WHERE fetched_at_utc <= ? {release_filter}
                ) WHERE _row_number = 1
            )
            SELECT d.* FROM macro_release_dates d
            JOIN latest l USING (release_id, ingestion_run_id)
            ORDER BY d.release_id, d.release_date
            """,
            parameters,
        ).fetchdf()

    def query_manual_events(
        self, *, cutoff_utc: datetime, event_types: tuple[str, ...] | None = None
    ) -> pd.DataFrame:
        """Manual events entered at or before the cutoff (available_at = entry time)."""
        parameters: list[object] = [self._utc_cutoff(cutoff_utc)]
        type_filter = ""
        if event_types is not None:
            type_filter = "AND event_type IN (SELECT unnest(?::VARCHAR[]))"
            parameters.append(list(event_types))
        return self.connection.execute(
            f"""
            SELECT * FROM manual_events
            WHERE available_at_utc <= ? {type_filter}
            ORDER BY event_date, available_at_utc, event_id
            """,
            parameters,
        ).fetchdf()

    def query_macro_observations(
        self, *, cutoff_utc: datetime, series_ids: tuple[str, ...] | None = None
    ) -> pd.DataFrame:
        """Return, per (series_id, observation_date), the vintage known at the cutoff.

        Rows with ``available_at_utc <= cutoff`` are considered and the one with the
        largest ``released_at_utc`` wins; its value may be null (a withdrawn value).
        Unlike ``query_market_observations`` this does NOT filter on ``fetched_at_utc``:
        ALFRED vintages are archived historical records, so a later backfill legitimately
        reconstructs what was known at an earlier cutoff. Requires ``refresh_macro_views()``.
        """
        parameters: list[object] = [self._utc_cutoff(cutoff_utc)]
        series_filter = ""
        if series_ids is not None:
            series_filter = "AND series_id IN (SELECT unnest(?::VARCHAR[]))"
            parameters.append(list(series_ids))
        return self.connection.execute(
            f"""
            SELECT * EXCLUDE (_row_number) FROM (
                SELECT *, row_number() OVER (
                    PARTITION BY series_id, observation_date
                    ORDER BY released_at_utc DESC
                ) AS _row_number FROM macro_observations
                WHERE available_at_utc <= ? {series_filter}
            ) WHERE _row_number = 1 ORDER BY series_id, observation_date
            """,
            parameters,
        ).fetchdf()

    def _refresh_market_context_views(self) -> None:
        if list(self.market_observations_root.rglob("*.parquet")):
            self._create_raw_view_from_parquet(
                "raw_market_observations", self.market_observations_root
            )
        else:
            self.connection.execute("""
                CREATE OR REPLACE VIEW raw_market_observations AS SELECT
                CAST(NULL AS VARCHAR) AS series_id,
                CAST(NULL AS TIMESTAMPTZ) AS observed_at_utc,
                CAST(NULL AS DATE) AS observation_date, CAST(NULL AS DOUBLE) AS value,
                CAST(NULL AS VARCHAR) AS units, CAST(NULL AS VARCHAR) AS label,
                CAST(NULL AS VARCHAR) AS source_url, CAST(NULL AS VARCHAR) AS input_reference,
                CAST(NULL AS VARCHAR) AS source, CAST(NULL AS VARCHAR) AS source_version,
                CAST(NULL AS TIMESTAMPTZ) AS fetched_at_utc,
                CAST(NULL AS TIMESTAMPTZ) AS available_at_utc,
                CAST(NULL AS VARCHAR) AS ingestion_run_id, CAST(NULL AS BOOLEAN) AS is_stale,
                CAST([] AS VARCHAR[]) AS quality_flags, CAST(NULL AS VARCHAR) AS filename
                WHERE false
            """)

    def query_market_observations(self, *, cutoff_utc: datetime) -> pd.DataFrame:
        return self.connection.execute(
            """
            SELECT * EXCLUDE (_row_number, filename) FROM (
                SELECT *, row_number() OVER (
                    PARTITION BY series_id, observed_at_utc
                    ORDER BY available_at_utc DESC, fetched_at_utc DESC, filename DESC
                ) AS _row_number FROM raw_market_observations
                WHERE available_at_utc<=? AND fetched_at_utc<=? AND observed_at_utc<=?
            ) WHERE _row_number=1 ORDER BY observed_at_utc, available_at_utc
        """,
            [self._utc_cutoff(cutoff_utc)] * 3,
        ).fetchdf()

    def query_vix_context(self, *, cutoff_utc: datetime, session: date) -> pd.DataFrame:
        """Context requires actual local observation; never backdate a newly fetched bar."""
        return self.connection.execute(
            """
            SELECT * EXCLUDE (_row_number) FROM (
                SELECT *, row_number() OVER (
                    PARTITION BY session_date_ny ORDER BY fetched_at_utc DESC, filename DESC
                ) AS _row_number FROM raw_daily_prices
                WHERE symbol='^VIX' AND session_date_ny<=?
                AND available_at_utc<=? AND fetched_at_utc<=? AND timestamp_utc<=?
            ) WHERE _row_number=1 ORDER BY session_date_ny
        """,
            [session, *[self._utc_cutoff(cutoff_utc)] * 3],
        ).fetchdf()

    def _refresh_intraday_views(self) -> None:
        if list(self.intraday_snapshots_root.rglob("*.parquet")):
            self._create_raw_view_from_parquet(
                "raw_intraday_snapshots", self.intraday_snapshots_root
            )
        else:
            self.connection.execute("""
                CREATE OR REPLACE VIEW raw_intraday_snapshots AS SELECT
                CAST(NULL AS VARCHAR) AS symbol, CAST(NULL AS DOUBLE) AS last_price,
                CAST(NULL AS TIMESTAMPTZ) AS quote_at_utc,
                CAST(NULL AS DATE) AS session_date_ny,
                CAST(NULL AS VARCHAR) AS news_risk, CAST(NULL AS VARCHAR) AS liquidity_status,
                CAST(NULL AS VARCHAR) AS note, CAST(NULL AS VARCHAR) AS source,
                CAST(NULL AS VARCHAR) AS source_version,
                CAST(NULL AS TIMESTAMPTZ) AS fetched_at_utc,
                CAST(NULL AS TIMESTAMPTZ) AS available_at_utc,
                CAST(NULL AS VARCHAR) AS ingestion_run_id, CAST(NULL AS BOOLEAN) AS is_stale,
                CAST([] AS VARCHAR[]) AS quality_flags, CAST(NULL AS VARCHAR) AS filename
                WHERE false
            """)

    def query_intraday_snapshots(self, *, session: date, cutoff_utc: datetime) -> pd.DataFrame:
        return self.connection.execute(
            """
            SELECT * EXCLUDE (_row_number) FROM (
                SELECT *, row_number() OVER (
                    PARTITION BY symbol ORDER BY quote_at_utc DESC,
                    available_at_utc DESC, fetched_at_utc DESC, filename DESC
                ) AS _row_number
                FROM raw_intraday_snapshots WHERE session_date_ny=?
                AND available_at_utc<=? AND fetched_at_utc<=? AND quote_at_utc<=?
            ) WHERE _row_number=1
        """,
            [session, *[self._utc_cutoff(cutoff_utc)] * 3],
        ).fetchdf()

    def query_security_lifecycle(self, *, cutoff_utc: datetime) -> pd.DataFrame:
        """Filter availability before resolving the newest visible event revision."""
        return self.connection.execute(
            """
            SELECT * EXCLUDE (_row_number) FROM (
                SELECT *, row_number() OVER (
                    PARTITION BY event_id ORDER BY fetched_at_utc DESC, filename DESC
                ) AS _row_number
                FROM raw_security_lifecycle WHERE available_at_utc <= ?
            ) WHERE _row_number = 1
            """,
            [self._utc_cutoff(cutoff_utc)],
        ).fetchdf()

    def _refresh_lifecycle_views(self) -> None:
        if list(self.security_lifecycle_root.rglob("*.parquet")):
            self._create_raw_view_from_parquet(
                "raw_security_lifecycle", self.security_lifecycle_root
            )
        else:
            self.connection.execute("""
                CREATE OR REPLACE VIEW raw_security_lifecycle AS SELECT
                CAST(NULL AS VARCHAR) AS event_id, CAST(NULL AS VARCHAR) AS security_id,
                CAST(NULL AS VARCHAR) AS symbol, CAST(NULL AS VARCHAR) AS event_type,
                CAST(NULL AS VARCHAR) AS successor_symbol,
                CAST(NULL AS VARCHAR) AS successor_security_id,
                CAST(NULL AS VARCHAR) AS source_url, CAST(NULL AS DATE) AS effective_session,
                CAST(NULL AS VARCHAR) AS source, CAST(NULL AS VARCHAR) AS source_version,
                CAST(NULL AS TIMESTAMPTZ) AS fetched_at_utc,
                CAST(NULL AS TIMESTAMPTZ) AS available_at_utc,
                CAST(NULL AS VARCHAR) AS ingestion_run_id, CAST(NULL AS BOOLEAN) AS is_stale,
                CAST([] AS VARCHAR[]) AS quality_flags, CAST(NULL AS VARCHAR) AS filename
                WHERE false
            """)

    def symbol_date_range(self, symbol: str) -> tuple[date | None, date | None]:
        """Return the first and last available sessions for one symbol."""
        result = self.connection.execute(
            """
            SELECT min(session_date_ny), max(session_date_ny)
            FROM daily_prices
            WHERE symbol = ?
            """,
            [symbol.upper()],
        ).fetchone()
        if result is None:
            return None, None
        return result[0], result[1]

    def stored_symbols(self) -> list[str]:
        """Return all symbols currently represented in the curated view."""
        rows = self.connection.execute(
            "SELECT DISTINCT symbol FROM daily_prices ORDER BY symbol"
        ).fetchall()
        return [row[0] for row in rows]

    def latest_sessions(self, symbols: tuple[str, ...]) -> dict[str, date]:
        """Return the latest stored session for each requested symbol."""
        if not symbols:
            return {}
        rows = self.connection.execute(
            """
            SELECT symbol, max(session_date_ny)
            FROM daily_prices
            WHERE symbol IN (SELECT unnest(?))
            GROUP BY symbol
            """,
            [list(symbols)],
        ).fetchall()
        return {symbol: session for symbol, session in rows}

    def query_daily_prices(
        self,
        symbol: str,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        cutoff_utc: datetime | None = None,
    ) -> pd.DataFrame:
        """Inspect latest prices, or explicitly query a historical snapshot."""
        if cutoff_utc is not None:
            return self._query_price_snapshot(
                (symbol.upper(),),
                start_date=start_date,
                end_date=end_date,
                cutoff_utc=cutoff_utc,
            )
        return self.connection.execute(
            """
            SELECT *
            FROM daily_prices
            WHERE symbol = ?
              AND (? IS NULL OR session_date_ny >= CAST(? AS DATE))
              AND (? IS NULL OR session_date_ny <= CAST(? AS DATE))
            ORDER BY session_date_ny
            """,
            [symbol.upper(), start_date, start_date, end_date, end_date],
        ).fetchdf()

    def query_price_history(
        self,
        symbols: tuple[str, ...],
        *,
        start_date: date,
        end_date: date,
        cutoff_utc: datetime,
    ) -> pd.DataFrame:
        """Read a historical snapshot, filtering availability before deduplication."""
        return self._query_price_snapshot(
            symbols,
            start_date=start_date,
            end_date=end_date,
            cutoff_utc=cutoff_utc,
        )

    def _query_price_snapshot(
        self,
        symbols: tuple[str, ...],
        *,
        start_date: date | str | None,
        end_date: date | str | None,
        cutoff_utc: datetime,
    ) -> pd.DataFrame:
        cutoff_utc = self._utc_cutoff(cutoff_utc)
        if not symbols:
            return pd.DataFrame()
        return self.connection.execute(
            """
            SELECT * EXCLUDE (_row_number, filename)
            FROM (
                SELECT *, row_number() OVER (
                    PARTITION BY symbol, session_date_ny
                    ORDER BY fetched_at_utc DESC, filename DESC
                ) AS _row_number
                FROM raw_daily_prices
                WHERE symbol IN (SELECT unnest(?))
                  AND (? IS NULL OR session_date_ny >= CAST(? AS DATE))
                  AND (? IS NULL OR session_date_ny <= CAST(? AS DATE))
                  AND available_at_utc <= ?
            )
            WHERE _row_number = 1
            ORDER BY session_date_ny, symbol
            """,
            [list(symbols), start_date, start_date, end_date, end_date, cutoff_utc],
        ).fetchdf()

    def query_price_versions(
        self,
        symbols: tuple[str, ...],
        *,
        start_date: date,
        end_date: date,
        cutoff_utc: datetime,
    ) -> pd.DataFrame:
        """Load raw versions once for per-decision causal feature construction."""
        cutoff_utc = self._utc_cutoff(cutoff_utc)
        if not symbols:
            return pd.DataFrame()
        return self.connection.execute(
            """
            SELECT * FROM raw_daily_prices
            WHERE symbol IN (SELECT unnest(?))
              AND session_date_ny BETWEEN ? AND ?
              AND available_at_utc <= ?
            ORDER BY session_date_ny, symbol, fetched_at_utc, filename
            """,
            [list(symbols), start_date, end_date, cutoff_utc],
        ).fetchdf()

    @staticmethod
    def _utc_cutoff(value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("cutoff_utc must be timezone-aware")
        return value.astimezone(UTC)

    def query_news_articles(
        self,
        symbols: tuple[str, ...],
        *,
        cutoff_utc: datetime,
        lookback_hours: int,
    ) -> pd.DataFrame:
        """Load deduplicated point-in-time news visible at a historical cutoff."""
        if not symbols:
            return pd.DataFrame()
        requested = [symbol.upper() for symbol in symbols]
        return self.connection.execute(
            """
            SELECT *
            FROM news_articles
            WHERE available_at_utc <= ?
              AND published_at_utc >= ? - (? || ' hours')::INTERVAL
              AND list_has_any(matched_symbols, ?::VARCHAR[])
            ORDER BY severity DESC, published_at_utc DESC, article_id
            """,
            [cutoff_utc, cutoff_utc, lookback_hours, requested],
        ).fetchdf()

    def query_company_events(
        self,
        symbols: tuple[str, ...],
        *,
        cutoff_utc: datetime,
        lookback_hours: int,
    ) -> pd.DataFrame:
        """Load deduplicated SEC/company events visible at a historical cutoff."""
        if not symbols:
            return pd.DataFrame()
        requested = [symbol.upper() for symbol in symbols]
        return self.connection.execute(
            """
            SELECT *
            FROM company_events
            WHERE available_at_utc <= ?
              AND accepted_at_utc >= ? - (? || ' hours')::INTERVAL
              AND symbol IN (SELECT unnest(?))
            ORDER BY severity DESC, accepted_at_utc DESC, event_id
            """,
            [cutoff_utc, cutoff_utc, lookback_hours, requested],
        ).fetchdf()

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> DuckDBAnalytics:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def _refresh_daily_price_views(self) -> None:
        parquet_files = list(self.daily_prices_root.rglob("*.parquet"))
        if parquet_files:
            self._create_raw_view_from_parquet("raw_daily_prices", self.daily_prices_root)
        else:
            self.connection.execute(
                """
                CREATE OR REPLACE VIEW raw_daily_prices AS
                SELECT
                    CAST(NULL AS VARCHAR) AS symbol,
                    CAST(NULL AS TIMESTAMPTZ) AS timestamp_utc,
                    CAST(NULL AS DATE) AS session_date_ny,
                    CAST(NULL AS DOUBLE) AS open,
                    CAST(NULL AS DOUBLE) AS high,
                    CAST(NULL AS DOUBLE) AS low,
                    CAST(NULL AS DOUBLE) AS close,
                    CAST(NULL AS BIGINT) AS volume,
                    CAST(NULL AS BOOLEAN) AS adjusted,
                    CAST(NULL AS DOUBLE) AS split_factor,
                    CAST(NULL AS DOUBLE) AS dividend,
                    CAST(NULL AS VARCHAR) AS source,
                    CAST(NULL AS VARCHAR) AS source_version,
                    CAST(NULL AS TIMESTAMPTZ) AS fetched_at_utc,
                    CAST(NULL AS TIMESTAMPTZ) AS available_at_utc,
                    CAST(NULL AS VARCHAR) AS ingestion_run_id,
                    CAST(NULL AS BOOLEAN) AS is_stale,
                    CAST([] AS VARCHAR[]) AS quality_flags,
                    CAST(NULL AS BIGINT) AS year,
                    CAST(NULL AS BIGINT) AS month,
                    CAST(NULL AS VARCHAR) AS filename
                WHERE false
                """
            )

        self.connection.execute(
            """
            CREATE OR REPLACE VIEW daily_prices AS
            SELECT * EXCLUDE (_row_number, filename)
            FROM (
                SELECT
                    *,
                    row_number() OVER (
                        PARTITION BY symbol, session_date_ny
                        ORDER BY fetched_at_utc DESC, filename DESC
                    ) AS _row_number
                FROM raw_daily_prices
            )
            WHERE _row_number = 1
            """
        )

    def _refresh_news_views(self) -> None:
        parquet_files = list(self.news_articles_root.rglob("*.parquet"))
        if parquet_files:
            self._create_raw_view_from_parquet("raw_news_articles", self.news_articles_root)
        else:
            self.connection.execute(
                """
                CREATE OR REPLACE VIEW raw_news_articles AS
                SELECT
                    CAST(NULL AS VARCHAR) AS article_id,
                    CAST(NULL AS TIMESTAMPTZ) AS published_at_utc,
                    CAST(NULL AS VARCHAR) AS title,
                    CAST(NULL AS VARCHAR) AS summary,
                    CAST(NULL AS VARCHAR) AS url,
                    CAST(NULL AS VARCHAR) AS source_domain,
                    CAST(NULL AS VARCHAR) AS canonical_url,
                    CAST(NULL AS VARCHAR) AS dedupe_key,
                    CAST(NULL AS VARCHAR) AS semantic_key,
                    CAST(NULL AS VARCHAR) AS language,
                    CAST([] AS VARCHAR[]) AS raw_tickers,
                    CAST([] AS VARCHAR[]) AS raw_topics,
                    CAST([] AS VARCHAR[]) AS matched_symbols,
                    CAST(NULL AS VARCHAR) AS event_type,
                    CAST(NULL AS VARCHAR) AS severity,
                    CAST(NULL AS VARCHAR) AS sentiment_label,
                    CAST(NULL AS DOUBLE) AS sentiment_score,
                    CAST(NULL AS VARCHAR) AS source,
                    CAST(NULL AS VARCHAR) AS source_version,
                    CAST(NULL AS TIMESTAMPTZ) AS fetched_at_utc,
                    CAST(NULL AS TIMESTAMPTZ) AS available_at_utc,
                    CAST(NULL AS VARCHAR) AS ingestion_run_id,
                    CAST(NULL AS BOOLEAN) AS is_stale,
                    CAST([] AS VARCHAR[]) AS quality_flags,
                    CAST(NULL AS BIGINT) AS year,
                    CAST(NULL AS BIGINT) AS month,
                    CAST(NULL AS VARCHAR) AS filename
                WHERE false
                """
            )

        self.connection.execute(
            """
            CREATE OR REPLACE VIEW news_articles AS
            SELECT * EXCLUDE (_row_number, filename)
            FROM (
                SELECT
                    *,
                    row_number() OVER (
                        PARTITION BY dedupe_key
                        ORDER BY fetched_at_utc DESC, published_at_utc DESC, filename DESC
                    ) AS _row_number
                FROM raw_news_articles
            )
            WHERE _row_number = 1
            """
        )

    def _refresh_company_event_views(self) -> None:
        parquet_files = list(self.company_events_root.rglob("*.parquet"))
        if parquet_files:
            self._create_raw_view_from_parquet(
                "raw_company_events",
                self.company_events_root,
            )
        else:
            self.connection.execute(
                """
                CREATE OR REPLACE VIEW raw_company_events AS
                SELECT
                    CAST(NULL AS VARCHAR) AS event_id,
                    CAST(NULL AS VARCHAR) AS cik,
                    CAST(NULL AS VARCHAR) AS symbol,
                    CAST(NULL AS VARCHAR) AS form_type,
                    CAST(NULL AS VARCHAR) AS accession_number,
                    CAST(NULL AS TIMESTAMPTZ) AS filed_at_utc,
                    CAST(NULL AS TIMESTAMPTZ) AS accepted_at_utc,
                    CAST(NULL AS VARCHAR) AS filing_url,
                    CAST(NULL AS VARCHAR) AS event_type,
                    CAST(NULL AS VARCHAR) AS severity,
                    CAST(NULL AS VARCHAR) AS source,
                    CAST(NULL AS VARCHAR) AS source_version,
                    CAST(NULL AS TIMESTAMPTZ) AS fetched_at_utc,
                    CAST(NULL AS TIMESTAMPTZ) AS available_at_utc,
                    CAST(NULL AS VARCHAR) AS ingestion_run_id,
                    CAST(NULL AS BOOLEAN) AS is_stale,
                    CAST([] AS VARCHAR[]) AS quality_flags,
                    CAST(NULL AS BIGINT) AS year,
                    CAST(NULL AS BIGINT) AS month,
                    CAST(NULL AS VARCHAR) AS filename
                WHERE false
                """
            )

        self.connection.execute(
            """
            CREATE OR REPLACE VIEW company_events AS
            SELECT * EXCLUDE (_row_number, filename)
            FROM (
                SELECT
                    *,
                    row_number() OVER (
                        PARTITION BY event_id
                        ORDER BY fetched_at_utc DESC, accepted_at_utc DESC, filename DESC
                    ) AS _row_number
                FROM raw_company_events
            )
            WHERE _row_number = 1
            """
        )

    def _create_raw_view_from_parquet(self, view_name: str, root: Path) -> None:
        parquet_glob = self._sql_literal(str(root / "**" / "*.parquet"))
        self.connection.execute(
            f"""
            CREATE OR REPLACE VIEW {view_name} AS
            SELECT *
            FROM read_parquet(
                {parquet_glob},
                hive_partitioning = true,
                union_by_name = true,
                filename = true
            )
            """
        )

    @staticmethod
    def _sql_literal(value: str) -> str:
        return "'" + value.replace("'", "''") + "'"
