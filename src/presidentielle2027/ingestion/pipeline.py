from __future__ import annotations

import importlib.util
import logging
import os
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import cast

import pandas as pd
from sqlalchemy.orm import Session, sessionmaker

from presidentielle2027.analytics.polling_average import (
    compute_weighted_polling_averages,
    load_results_dataframe,
)
from presidentielle2027.config import Settings
from presidentielle2027.db.init_db import init_database
from presidentielle2027.db.session import get_engine
from presidentielle2027.extraction.coverage import build_coverage_report_from_csv
from presidentielle2027.extraction.excel_parser import (
    drop_rows_superseded_by_raw,
    raw_wikipedia_2027_tables_to_normalized_dataframe,
    workbook_to_normalized_dataframe,
)
from presidentielle2027.extraction.migration import (
    NORMALIZATION_VERSION,
    build_migration_report,
    build_percentage_correction_report,
    canonicalize_normalized_frame,
)
from presidentielle2027.extraction.normalizer import normalize_csv_file, normalize_to_database
from presidentielle2027.ingestion.refresh_state import (
    RefreshInProgressError,
    file_sha256,
    lock_path,
    read_refresh_status,
    refresh_lock,
    seconds_since,
    status_path,
    utc_now_iso,
    write_refresh_status,
)
from presidentielle2027.ingestion.wikipedia_scraper import ingest_wikipedia_sources

logger = logging.getLogger(__name__)

GenerateWikiDatasetsCallable = Callable[[Path, Path], None]


def _load_generate_wiki_datasets() -> GenerateWikiDatasetsCallable:
    try:
        from make_wiki_datasets import generate_wiki_datasets as imported_generate_wiki_datasets

        return imported_generate_wiki_datasets
    except ModuleNotFoundError:
        module_path = Path(__file__).resolve().parents[3] / "make_wiki_datasets.py"
        spec = importlib.util.spec_from_file_location("make_wiki_datasets", module_path)
        if spec is None or spec.loader is None:
            raise ModuleNotFoundError(
                f"Unable to load make_wiki_datasets from {module_path}"
            ) from None
        module = importlib.util.module_from_spec(spec)
        loader = spec.loader
        assert isinstance(module, ModuleType)
        loader.exec_module(module)
        generate_wiki_datasets = getattr(module, "generate_wiki_datasets", None)
        if not callable(generate_wiki_datasets):
            raise AttributeError(
                f"generate_wiki_datasets not found in {module_path}"
            ) from None
        return cast(GenerateWikiDatasetsCallable, generate_wiki_datasets)


generate_wiki_datasets = _load_generate_wiki_datasets()


@dataclass(frozen=True)
class PipelineRunSummary:
    normalized_input: Path
    normalized_output: Path
    coverage_output: Path
    averages_output: Path
    persisted_rows: int


def _run_refresh_locked(
    *,
    settings: Settings,
    session_factory: sessionmaker[Session],
) -> PipelineRunSummary:
    init_database(settings.database_url)

    session = session_factory()
    try:
        ingest_wikipedia_sources(
            session=session,
            raw_dir=settings.raw_dir,
            wikipedia_cache_dir=settings.raw_dir / "wikipedia_html",
        )
    finally:
        session.close()

    try:
        generate_wiki_datasets(Path("."), settings.raw_dir / "wikipedia_html")
    except SystemExit as exc:
        # make_wiki_datasets is also a CLI script and exits on network errors; inside a
        # long-running refresh loop that must be a retryable failure, not process exit.
        raise RuntimeError(f"Wikipedia dataset generation failed (exit code {exc.code}).") from exc

    normalized_input, normalized_output = _refresh_normalized_dataset(settings)

    session = session_factory()
    try:
        records = normalize_csv_file(normalized_output)
        persisted_rows = normalize_to_database(
            records,
            session=session,
            replace_all_polls=True,
        )
    finally:
        session.close()

    coverage_output = settings.exports_dir / "coverage_report.csv"
    coverage_output.parent.mkdir(parents=True, exist_ok=True)
    coverage_report = build_coverage_report_from_csv(normalized_output)
    coverage_report.to_csv(coverage_output, index=False)

    averages_output = settings.exports_dir / "weighted_averages.csv"
    averages_output.parent.mkdir(parents=True, exist_ok=True)
    frame = load_results_dataframe(get_engine(settings.database_url))
    averages = compute_weighted_polling_averages(frame, lambda_=settings.recency_lambda)
    averages.to_csv(averages_output, index=False)

    return PipelineRunSummary(
        normalized_input=normalized_input,
        normalized_output=normalized_output,
        coverage_output=coverage_output,
        averages_output=averages_output,
        persisted_rows=persisted_rows,
    )


def run_refresh_pipeline(
    *,
    settings: Settings,
    session_factory: sessionmaker[Session],
) -> PipelineRunSummary:
    """Scrape, normalize and persist the polls, recording progress for the dashboard.

    Raises ``RefreshInProgressError`` when another process is already refreshing.
    """
    state_dir = settings.interim_dir
    status_file = status_path(state_dir)
    with refresh_lock(lock_path(state_dir)):
        write_refresh_status(status_file, state="running", started_at=utc_now_iso(), error=None)
        try:
            summary = _run_refresh_locked(settings=settings, session_factory=session_factory)
        except Exception as exc:
            write_refresh_status(
                status_file,
                state="error",
                finished_at=utc_now_iso(),
                error=f"{type(exc).__name__}: {exc}"[:240],
            )
            raise
        finished_at = utc_now_iso()
        write_refresh_status(
            status_file,
            state="ok",
            finished_at=finished_at,
            last_success_at=finished_at,
            persisted_rows=summary.persisted_rows,
            dataset_sha256=file_sha256(summary.normalized_output),
            error=None,
        )
        return summary


def _seconds_until_data_is_stale(settings: Settings, min_age_minutes: int) -> float:
    status = read_refresh_status(status_path(settings.interim_dir))
    age = seconds_since(status.last_success_at) if status is not None else None
    if age is None:
        return 0.0
    return max(0.0, min_age_minutes * 60 - age)


def run_periodic_refresh_pipeline(
    *,
    settings: Settings,
    session_factory: sessionmaker[Session],
    interval_minutes: int,
    max_runs: int | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    min_age_minutes: int = 0,
    retry_minutes: int = 5,
) -> int:
    """Refresh now, then every ``interval_minutes``.

    ``min_age_minutes`` delays the first run when the last successful refresh is more
    recent than that, so relaunching the app does not hammer Wikipedia. A failed run is
    retried after ``min(interval_minutes, retry_minutes)``, so starting offline recovers
    as soon as the network is back instead of waiting a full interval.
    """
    if interval_minutes <= 0:
        raise ValueError("interval_minutes must be strictly positive")
    if max_runs is not None and max_runs <= 0:
        raise ValueError("max_runs must be positive when provided")

    if min_age_minutes > 0:
        wait_seconds = _seconds_until_data_is_stale(settings, min_age_minutes)
        if wait_seconds > 0:
            logger.info(
                "[auto-refresh] data refreshed recently, first refresh in %d s", int(wait_seconds)
            )
            sleep_fn(wait_seconds)

    normal_delay = interval_minutes * 60
    retry_delay = min(interval_minutes, retry_minutes) * 60
    executed_runs = 0
    while max_runs is None or executed_runs < max_runs:
        delay = normal_delay
        try:
            summary = run_refresh_pipeline(settings=settings, session_factory=session_factory)
        except RefreshInProgressError:
            logger.info("[auto-refresh] another refresh is already running, skipping this run")
        except Exception:
            logger.error("[auto-refresh] failed, retrying in %d s", retry_delay, exc_info=True)
            delay = retry_delay
        else:
            logger.info(
                "[auto-refresh] completed: normalized_input=%s, normalized_output=%s, "
                "persisted_rows=%s, coverage_output=%s, averages_output=%s",
                summary.normalized_input,
                summary.normalized_output,
                summary.persisted_rows,
                summary.coverage_output,
                summary.averages_output,
            )
        executed_runs += 1
        if max_runs is not None and executed_runs >= max_runs:
            break
        sleep_fn(delay)
    return executed_runs


def _refresh_normalized_dataset(settings: Settings) -> tuple[Path, Path]:
    processed_dir = settings.processed_dir
    processed_dir.mkdir(parents=True, exist_ok=True)

    v2_xlsx = settings.raw_dir / "presidentielle_2027_sondages_wikipedia_extraction_v2.xlsx"
    v1_xlsx = settings.raw_dir / "presidentielle_2027_sondages_wikipedia_extraction.xlsx"
    normalized_v2_csv = processed_dir / "wikipedia_2027_polls_normalized_v2.csv"
    normalized_csv = processed_dir / "wikipedia_2027_polls_normalized.csv"

    if normalized_v2_csv.exists() and (not v2_xlsx.exists() or normalized_v2_csv.stat().st_mtime >= v2_xlsx.stat().st_mtime):
        frame = pd.read_csv(normalized_v2_csv)
        frame = _merge_with_latest_raw_wikipedia_tables(frame, settings.raw_dir)
        _write_processed_frame(frame, normalized_v2_csv)
        return normalized_v2_csv, normalized_v2_csv
    if v2_xlsx.exists():
        frame = workbook_to_normalized_dataframe(v2_xlsx)
        frame = _merge_with_latest_raw_wikipedia_tables(frame, settings.raw_dir)
        _write_processed_frame(frame, normalized_v2_csv)
        return v2_xlsx, normalized_v2_csv
    if normalized_csv.exists() and (not v1_xlsx.exists() or normalized_csv.stat().st_mtime >= v1_xlsx.stat().st_mtime):
        frame = pd.read_csv(normalized_csv)
        frame = _merge_with_latest_raw_wikipedia_tables(frame, settings.raw_dir)
        _write_processed_frame(frame, normalized_csv)
        return normalized_csv, normalized_csv
    if v1_xlsx.exists():
        frame = workbook_to_normalized_dataframe(v1_xlsx)
        frame = _merge_with_latest_raw_wikipedia_tables(frame, settings.raw_dir)
        _write_processed_frame(frame, normalized_csv)
        return v1_xlsx, normalized_csv

    raise FileNotFoundError(
        "No normalization source available. Expected one of: "
        "data/raw/presidentielle_2027_sondages_wikipedia_extraction_v2.xlsx, "
        "data/raw/presidentielle_2027_sondages_wikipedia_extraction.xlsx, "
        "data/processed/wikipedia_2027_polls_normalized_v2.csv, "
        "data/processed/wikipedia_2027_polls_normalized.csv."
    )


class InvalidNormalizedDatasetError(ValueError):
    """The freshly parsed dataset is not safe to publish; the previous one is kept."""


def validate_normalized_frame(frame: pd.DataFrame) -> None:
    """Refuse to publish a dataset whose parsing visibly went wrong.

    A change in the Wikipedia table layout once turned every candidate into
    ``Unnamed: N_level_1`` and corrupted the decimals. Publishing such a dataset
    replaces good data with wrong data, so the refresh fails instead.
    """
    if frame.empty:
        raise InvalidNormalizedDatasetError("normalized dataset is empty")
    candidate = frame.get("candidate_name", pd.Series(dtype=str)).fillna("").astype(str)
    unnamed = int(candidate.str.startswith("Unnamed:").sum())
    if unnamed:
        raise InvalidNormalizedDatasetError(f"{unnamed} rows have an unresolved table header as candidate name")
    estimate = pd.to_numeric(frame.get("estimate_percent", pd.Series(dtype=float)), errors="coerce")
    out_of_range = int(((estimate < 0) | (estimate > 100)).sum())
    if out_of_range:
        raise InvalidNormalizedDatasetError(f"{out_of_range} percentages fall outside 0-100")


def _atomic_to_csv(frame: pd.DataFrame, path: Path) -> None:
    """Write ``path`` through a temporary file so readers never see a partial CSV."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    frame.to_csv(temporary, index=False)
    os.replace(temporary, path)


def _write_processed_frame(frame: pd.DataFrame, output_path: Path) -> None:
    before = frame.copy()
    migrated = canonicalize_normalized_frame(before)
    validate_normalized_frame(migrated)
    if output_path.exists():
        existing = pd.read_csv(output_path, nrows=1)
        old_version = pd.to_numeric(
            existing.get("normalization_version", pd.Series([0])),
            errors="coerce",
        ).fillna(0)
        backup_path = output_path.with_suffix(f"{output_path.suffix}.v1.bak")
        if int(old_version.max()) < NORMALIZATION_VERSION and not backup_path.exists():
            shutil.copy2(output_path, backup_path)
    _atomic_to_csv(migrated, output_path)
    _atomic_to_csv(
        build_migration_report(before, migrated),
        output_path.parent / f"{output_path.stem}_migration_report.csv",
    )
    _atomic_to_csv(
        build_percentage_correction_report(migrated),
        output_path.parent / "poll_percentage_correction_report.csv",
    )

    # Keep the historical filename as a compatibility mirror.  Several documented
    # commands and external CSV consumers still open it directly; leaving it untouched
    # made a successful V2 refresh look stale even though the database and dashboard
    # had received the recent polls.
    if output_path.name == "wikipedia_2027_polls_normalized_v2.csv":
        legacy_path = output_path.with_name("wikipedia_2027_polls_normalized.csv")
        _atomic_to_csv(migrated, legacy_path)
        _atomic_to_csv(
            build_migration_report(before, migrated),
            legacy_path.parent / f"{legacy_path.stem}_migration_report.csv",
        )


def _merge_with_latest_raw_wikipedia_tables(frame: pd.DataFrame, raw_dir: Path) -> pd.DataFrame:
    raw_frame = raw_wikipedia_2027_tables_to_normalized_dataframe(raw_dir)
    if frame.empty:
        return raw_frame
    if raw_frame.empty:
        return frame

    cleaned_frame = drop_rows_superseded_by_raw(frame, raw_frame)

    merged = pd.concat([cleaned_frame, raw_frame], ignore_index=True, sort=False)
    merged = merged.drop_duplicates(
        subset=[
            "poll_id",
            "round",
            "polling_company",
            "fieldwork_start_date",
            "fieldwork_end_date",
            "scenario_name",
            "candidate_name",
            "estimate_percent",
        ],
        keep="last",
    )
    return merged
