"""Regression tests for issue #9: raw Wikipedia tables, decimals, series and refresh.

The fixtures copy the layout that ``pd.read_html`` produces for the December 2026
French Wikipedia page: a multi-row header where the candidate names sit on the
first row (first round) or on the second row (second round), the other rows being
``Unnamed: N_level_M``. No network access is needed.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pandas as pd
import pytest

from presidentielle2027.config import Settings
from presidentielle2027.db.session import get_session_factory
from presidentielle2027.extraction.excel_parser import (
    _correct_poll_units_by_scenario,
    _parse_first_round_raw_wikipedia_table,
    _parse_raw_poll_percent,
    _parse_second_round_raw_wikipedia_table,
    drop_rows_superseded_by_raw,
    raw_wikipedia_2027_tables_to_normalized_dataframe,
)
from presidentielle2027.ingestion import pipeline
from presidentielle2027.ingestion.refresh_state import read_refresh_status, status_path

SNAPSHOT = "wikipedia-fr-2027-polls-20261211T072559Z"
META = ["Sondeur", "Date", "Échantillon"]
FIRST_ROUND_CANDIDATES = [
    "Arthaud (LO)",
    "Mélenchon (LFI)",
    "Roussel (PCF)",
    "Tondelier (LE)",
    "Glucksmann[c] (PP)[c]",
    "Attal (RE)",
    "Philippe (HOR)",
    "Villepin (LFH)",
    "Retailleau (LR)",
    "Le Pen (RN)",
    "Zemmour (REC)",
    "Autres",
]


def _unnamed(level: int, count: int, start: int = 3) -> list[str]:
    return [f"Unnamed: {index}_level_{level}" for index in range(start, start + count)]


def _write(path: Path, rows: list[list[str]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_csv(path, index=False, header=False)
    return path


def _first_round_table(raw_dir: Path, polls: list[list[str]], index: str = "01") -> Path:
    width = len(FIRST_ROUND_CANDIDATES)
    rows = [
        [*META, *FIRST_ROUND_CANDIDATES],
        [*META, *_unnamed(1, width)],
        [""] * (len(META) + width),
        *polls,
    ]
    return _write(raw_dir / f"{SNAPSHOT}-table-{index}.csv", rows)


def _second_round_table(raw_dir: Path, polls: list[list[str]], pair: tuple[str, str], index: str = "13") -> Path:
    rows = [
        ["Sondeur", "Dates", "Échantillon", *_unnamed(0, 2)],
        ["Sondeur", "Dates", "Échantillon", *pair],
        ["Sondeur", "Dates", "Échantillon", *_unnamed(2, 2)],
        [""] * 5,
        *polls,
    ]
    return _write(raw_dir / f"{SNAPSHOT}-table-{index}.csv", rows)


OPINIONWAY = [
    "OpinionWay pour Les Échos",
    "8-9 décembre",
    "945",
    "1", "18", "1", "1", "12", "2", "7", "1", "3", "34", "3", "<1 Riner",
]
IFOP = [
    "Ifop pour LCI et Sud Radio",
    "7-9 décembre",
    "1 884",
    "0", "18", "2", "1.5", "10", "3", "7", "1.5", "2", "31", "3", "1 Polony1,5 Riner",
]


# --- percentages -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [("12,5", 12.5), ("12.5", 12.5), ("12,5\xa0%", 12.5), ("\xa012,5 %", 12.5), ("12", 12.0), ("0", 0.0)],
)
def test_published_percentages_keep_their_decimals(text: str, expected: float) -> None:
    assert _parse_raw_poll_percent(text) == pytest.approx(expected)


@pytest.mark.parametrize("text", ["", "—", "-", "<1", "nan"])
def test_missing_or_bounded_cells_are_not_turned_into_numbers(text: str) -> None:
    assert _parse_raw_poll_percent(text) is None


def _scenario(values: list[float], raw: list[str]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "poll_id": ["poll"] * len(values),
            "round": ["first_round"] * len(values),
            "scenario_name": ["scenario"] * len(values),
            "candidate_name": [f"Candidat {index}" for index in range(len(values))],
            "candidate_party": [None] * len(values),
            "raw_text_context": raw,
            "estimate_percent": values,
        }
    )


def test_raw_wikipedia_values_are_never_rescaled_even_when_the_total_is_off() -> None:
    # Before the fix, 12 became 1.2 to bring an implausible total closer to 100.
    frame = _scenario([12.0, 30.0, 40.0, 30.0], ["12", "30", "40", "30"])

    corrected = _correct_poll_units_by_scenario(frame, allow_decimal_reconstruction=False)

    assert corrected["estimate_percent"].tolist() == [12.0, 30.0, 40.0, 30.0]
    assert not corrected["percentage_correction_applied"].any()
    assert corrected["percentage_correction_reason"].eq("scenario_total_aberrant_unchanged").all()


def test_impossible_raw_value_is_quarantined_with_its_source_text() -> None:
    frame = _scenario([125.0, 30.0, 40.0], ["125", "30", "40"])

    corrected = _correct_poll_units_by_scenario(frame, allow_decimal_reconstruction=False)

    first = corrected.iloc[0]
    assert pd.isna(first["estimate_percent"])
    assert first["parse_status"] == "quarantined"
    assert first["raw_text_context"] == "125"
    assert first["estimate_percent_original"] == 125.0
    assert corrected["estimate_percent"].iloc[1:].tolist() == [30.0, 40.0]
    assert len(corrected) == len(frame)


# --- table headers -----------------------------------------------------------------------


def test_first_round_candidates_are_read_from_the_named_header_row(tmp_path: Path) -> None:
    table = _first_round_table(tmp_path, [OPINIONWAY, IFOP])

    parsed = _parse_first_round_raw_wikipedia_table(table, fallback_year=2026)

    names = parsed["candidate_name"].astype(str)
    assert not names.str.startswith("Unnamed").any()
    assert {"Jean-Luc Mélenchon", "Marine Le Pen", "Dominique de Villepin", "Polony", "Teddy Riner"} <= set(names)
    ifop = parsed.loc[parsed["polling_company"].str.startswith("Ifop")].set_index("candidate_name")
    assert ifop.loc["Marine Tondelier", "estimate_percent"] == pytest.approx(1.5)
    assert ifop.loc["Marine Tondelier", "candidate_party"] == "EELV"
    assert ifop.loc["Teddy Riner", "estimate_percent"] == pytest.approx(1.5)
    assert ifop.loc["Arlette Arthaud", "estimate_percent"] == 0.0
    assert ifop.loc["Marine Le Pen", "candidate_party"] == "RN"
    # Row identifiers do not depend on the header layout, so they stay stable.
    assert parsed["poll_id"].unique().tolist() == [
        "RAW-FR-OPINIONWAY-POUR-LES-ÉCHOS-01-003",
        "RAW-FR-IFOP-POUR-LCI-ET-SUD-RADIO-01-004",
    ]


def test_lisnard_column_reaches_the_frame_as_a_right_wing_candidate(tmp_path: Path) -> None:
    """Wikipedia's 'Lisnard (NE)' column must not stay as a bare surname without family."""
    candidates = [*FIRST_ROUND_CANDIDATES[:9], "Lisnard (NE)", *FIRST_ROUND_CANDIDATES[9:]]
    width = len(candidates)
    poll = ["Ifop pour LCI et Sud Radio", "7-9 décembre", "1 884", "0", "18", "2", "1,5", "10", "3", "7", "1,5", "2", "17", "31", "3", "—"]
    rows = [[*META, *candidates], [*META, *_unnamed(1, width)], [""] * (len(META) + width), poll]
    table = _write(tmp_path / f"{SNAPSHOT}-table-01.csv", rows)

    parsed = _parse_first_round_raw_wikipedia_table(table, fallback_year=2026)

    names = parsed["candidate_name"].astype(str)
    assert "Lisnard" not in set(names)
    lisnard = parsed.loc[names == "David Lisnard"].iloc[0]
    assert (lisnard["candidate_party"], lisnard["political_family"]) == ("NE", "droite")
    assert lisnard["estimate_percent"] == pytest.approx(17.0)
    retailleau = parsed.loc[names == "Bruno Retailleau"].iloc[0]
    assert retailleau["estimate_percent"] == pytest.approx(2.0)


def test_second_round_duels_are_parsed_with_canonical_names(tmp_path: Path) -> None:
    table = _second_round_table(
        tmp_path,
        [["Ifop", "7-9 décembre 2026", "1 884", "33", "67"], ["OpinonWay", "1-2 décembre 2026", "1 000", "35,5", "64,5"]],
        ("Mélenchon (LFI)", "Le Pen (RN)"),
    )

    parsed = _parse_second_round_raw_wikipedia_table(table, fallback_year=2026)

    assert parsed["round"].eq("second_round").all()
    assert parsed["scenario_name"].eq("Jean-Luc Mélenchon / Marine Le Pen").all()
    assert parsed["candidate_name"].tolist() == ["Jean-Luc Mélenchon", "Marine Le Pen"] * 2
    assert parsed["candidate_party"].tolist() == ["LFI", "RN"] * 2
    assert parsed["estimate_percent"].tolist() == [33.0, 67.0, 35.5, 64.5]
    assert parsed["fieldwork_end_date"].tolist() == ["2026-12-09"] * 2 + ["2026-12-02"] * 2


def test_snapshot_yields_both_rounds_and_no_rewritten_value(tmp_path: Path) -> None:
    _first_round_table(tmp_path, [OPINIONWAY, IFOP])
    _second_round_table(tmp_path, [["Ifop", "7-9 décembre 2026", "1 884", "33", "67"]], ("Mélenchon (LFI)", "Le Pen (RN)"))

    frame = raw_wikipedia_2027_tables_to_normalized_dataframe(tmp_path)

    assert set(frame["round"]) == {"first_round", "second_round"}
    assert not frame["percentage_correction_applied"].astype(bool).any()
    assert not frame["candidate_name"].astype(str).str.startswith("Unnamed").any()


# --- merge with stored rows --------------------------------------------------------------


def _row(poll_id: str, round_: str, company: str, end: str, candidate: str, value: float, source: str) -> dict:
    return {
        "poll_id": poll_id,
        "round": round_,
        "polling_company": company,
        "fieldwork_end_date": end,
        "candidate_name": candidate,
        "estimate_percent": value,
        "source_name": source,
    }


def test_raw_snapshot_replaces_matching_legacy_duels_but_keeps_older_ones() -> None:
    base = pd.DataFrame(
        [
            _row("V2-SR-IFOP-001", "second_round", "Ifop", "2026-05-21", "Marine Le Pen", 64, "wikipedia_excel_v2"),
            _row("V2-SR-IFOP-099", "second_round", "Ifop", "2022-10-26", "Marine Le Pen", 47, "wikipedia_excel_v2"),
            _row("V2-FR-IFOP-001", "first_round", "Ifop", "2026-05-21", "Marine Le Pen", 33, "wikipedia_excel_v2"),
            _row("RAW-SR-IFOP-13-004", "second_round", "Ifop", "2026-11-30", "Marine Le Pen", 60, "wikipedia_fr_raw_tables"),
        ]
    )
    raw = pd.DataFrame(
        [
            _row("RAW-SR-IFOP-13-004", "second_round", "Ifop", "2026-05-21", "Marine Le Pen", 64, "wikipedia_fr_raw_tables"),
            _row("RAW-FR-IFOP-01-004", "first_round", "Ifop", "2026-12-09", "Marine Le Pen", 31, "wikipedia_fr_raw_tables"),
        ]
    )

    kept = drop_rows_superseded_by_raw(base, raw)

    assert kept["poll_id"].tolist() == ["V2-SR-IFOP-099"]


def test_base_frame_without_fieldwork_dates_keeps_legacy_duels() -> None:
    """The database frame once lacked fieldwork dates; that must not crash the merge."""
    base = pd.DataFrame(
        [_row("V2-SR-IFOP-001", "second_round", "Ifop", "2026-05-21", "Marine Le Pen", 64, "wikipedia_excel_v2")]
    ).drop(columns=["fieldwork_end_date"])
    raw = pd.DataFrame(
        [_row("RAW-SR-IFOP-13-004", "second_round", "Ifop", "2026-05-21", "Marine Le Pen", 64, "wikipedia_fr_raw_tables")]
    )

    kept = drop_rows_superseded_by_raw(base, raw)

    assert kept["poll_id"].tolist() == ["V2-SR-IFOP-001"]


# --- publication -------------------------------------------------------------------------


def test_unresolved_headers_are_refused_before_publication() -> None:
    frame = pd.DataFrame({"candidate_name": ["Unnamed: 3_level_1"], "estimate_percent": [12.0]})
    with pytest.raises(pipeline.InvalidNormalizedDatasetError, match="table header"):
        pipeline.validate_normalized_frame(frame)


def test_out_of_range_percentages_are_refused_before_publication() -> None:
    frame = pd.DataFrame({"candidate_name": ["Marine Le Pen"], "estimate_percent": [125.0]})
    with pytest.raises(pipeline.InvalidNormalizedDatasetError, match="outside 0-100"):
        pipeline.validate_normalized_frame(frame)


def _refresh_settings(tmp_path: Path) -> Settings:
    settings = Settings(DATABASE_URL=f"sqlite:///{tmp_path / 'test.sqlite3'}")
    settings.raw_dir = tmp_path / "raw"
    settings.processed_dir = tmp_path / "processed"
    settings.exports_dir = tmp_path / "exports"
    settings.interim_dir = tmp_path / "interim"
    return settings


def _seed_legacy_dataset(settings: Settings) -> Path:
    """Store one older duel that the current Wikipedia page no longer lists."""
    legacy = pd.DataFrame(
        [
            _row("V2-SR-IFOP-099", "second_round", "Ifop", "2022-10-26", "Marine Le Pen", 47, "wikipedia_excel_v2")
            | {
                "scenario_name": "Macron / Le Pen rerun",
                "fieldwork_start_date": "2022-10-24",
                "publication_date": "2022-10-26",
                "sample_size": 1000,
                "source_url": "https://fr.wikipedia.org/",
            }
        ]
    )
    settings.processed_dir.mkdir(parents=True)
    output = settings.processed_dir / "wikipedia_2027_polls_normalized_v2.csv"
    legacy.to_csv(output, index=False)
    return output


def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pipeline, "ingest_wikipedia_sources", lambda **kwargs: [])
    monkeypatch.setattr(pipeline, "generate_wiki_datasets", lambda *args, **kwargs: None)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_two_refreshes_of_the_same_snapshot_are_idempotent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings = _refresh_settings(tmp_path)
    _first_round_table(settings.raw_dir, [OPINIONWAY, IFOP])
    _second_round_table(
        settings.raw_dir, [["Ifop", "7-9 décembre 2026", "1 884", "33", "67"]], ("Mélenchon (LFI)", "Le Pen (RN)")
    )
    output = _seed_legacy_dataset(settings)
    _offline(monkeypatch)
    factory = get_session_factory(settings.database_url)

    first = pipeline.run_refresh_pipeline(settings=settings, session_factory=factory)
    first_hash = _sha(output)
    second = pipeline.run_refresh_pipeline(settings=settings, session_factory=factory)

    assert _sha(output) == first_hash
    assert second.persisted_rows == first.persisted_rows
    status = read_refresh_status(status_path(settings.interim_dir))
    assert status is not None and status.state == "ok" and status.dataset_sha256 == first_hash
    published = pd.read_csv(output)
    assert published["poll_id"].is_unique is False  # one row per candidate
    assert not published.duplicated(["poll_id", "scenario_name", "candidate_name"]).any()
    assert "V2-SR-IFOP-099" in set(published["poll_id"])  # older duel kept
    assert set(published["round"]) == {"first_round", "second_round"}
    assert not list(settings.processed_dir.glob(".*.tmp"))


def test_a_broken_table_layout_keeps_the_previous_dataset(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings = _refresh_settings(tmp_path)
    _first_round_table(settings.raw_dir, [OPINIONWAY, IFOP])
    output = _seed_legacy_dataset(settings)
    _offline(monkeypatch)
    factory = get_session_factory(settings.database_url)
    pipeline.run_refresh_pipeline(settings=settings, session_factory=factory)
    good_hash = _sha(output)

    # Simulate the December 2026 regression: a parser that loses the header row.
    broken_frame = raw_wikipedia_2027_tables_to_normalized_dataframe(settings.raw_dir)
    broken_frame["candidate_name"] = "Unnamed: 3_level_1"
    monkeypatch.setattr(pipeline, "raw_wikipedia_2027_tables_to_normalized_dataframe", lambda raw_dir: broken_frame)
    with pytest.raises(pipeline.InvalidNormalizedDatasetError):
        pipeline.run_refresh_pipeline(settings=settings, session_factory=factory)

    assert _sha(output) == good_hash
    status = read_refresh_status(status_path(settings.interim_dir))
    assert status is not None and status.state == "error"
    assert status.last_success_at is not None
