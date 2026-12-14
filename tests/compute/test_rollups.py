"""Tests for computation rollups."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, cast

import pytest

from counter_risk.compute.rollups import (
    _find_numeric,
    apply_repo_cash_to_totals,
    compute_notional_breakdown,
    compute_risk_proxies,
    compute_totals,
    top_changes,
    top_exposures,
)
from counter_risk.parsers.cprs_fcm import parse_fcm_totals
from counter_risk.pipeline.run import _compute_metrics, _rank_proxy_rows

_FRACTION_TOLERANCE = 1e-9


def _as_records(table: Any) -> list[dict[str, Any]]:
    if hasattr(table, "to_dict"):
        return cast(list[dict[str, Any]], table.to_dict(orient="records"))
    return [dict(row) for row in table]


def _fixture(name: str) -> Path:
    return Path("tests/fixtures") / name


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_find_numeric_rejects_nan(value: float) -> None:
    with pytest.raises(ValueError, match="must be finite"):
        _find_numeric({"Notional": value}, ("Notional",), field="Notional")


@pytest.mark.parametrize("value", [float("inf"), float("-inf")])
def test_find_numeric_rejects_infinity(value: float) -> None:
    with pytest.raises(ValueError, match="must be finite"):
        _find_numeric({"Notional": value}, ("Notional",), field="Notional")


def test_find_numeric_rejects_non_finite_default() -> None:
    with pytest.raises(ValueError, match="Default value.*must be finite"):
        _find_numeric({}, ("Notional",), field="Notional", default=float("nan"))


@pytest.mark.parametrize("missing", [None, "", " \t\n"])
@pytest.mark.parametrize("fallback", [100.0, 0.0, -12.5, "42.5"])
def test_find_numeric_falls_through_empty_aliases(missing: Any, fallback: Any) -> None:
    assert _find_numeric(
        {"notional": missing, "exposure": fallback},
        ("notional", "exposure"),
        field="notional",
        default=999.0,
    ) == float(fallback)


@pytest.mark.parametrize("value", [True, False])
@pytest.mark.parametrize("default", [None, 0.0])
def test_find_numeric_rejects_boolean_before_fallback(value: bool, default: Any) -> None:
    with pytest.raises(ValueError, match="must be numeric"):
        _find_numeric(
            {"notional": value, "exposure": 100.0},
            ("notional", "exposure"),
            field="notional",
            default=default,
        )


def test_find_numeric_preserves_alias_precedence_and_missing_behavior() -> None:
    assert (
        _find_numeric({"notional": 0, "exposure": 100}, ("notional", "exposure"), field="notional")
        == 0.0
    )
    missing = {"notional": None, "exposure": " "}
    assert _find_numeric(missing, ("notional", "exposure"), field="notional", default=0.0) == 0.0
    with pytest.raises(ValueError, match="missing required numeric"):
        _find_numeric(missing, ("notional", "exposure"), field="notional")


def test_compute_totals_uses_current_and_prior_fallback_aliases() -> None:
    records = _as_records(
        compute_totals(
            [
                {
                    "counterparty": "A",
                    "asset_class": "Equity",
                    "notional": None,
                    "exposure": 100.0,
                    "prior_notional": " ",
                    "prior_month_notional": 80.0,
                }
            ]
        )
    )
    assert len(records) == 2
    for row in records:
        assert row["notional"] == 100.0
        assert row["prior_notional"] == 80.0
        assert row["notional_change"] == 20.0


def test_risk_ranking_is_order_independent() -> None:
    records = [
        {"counterparty": "ALPHA BANK", "risk_proxy": 10.0},
        {"counterparty": "BETA BANK", "risk_proxy": -30.0},
        {"counterparty": "GAMMA BANK", "risk_proxy": 20.0},
    ]

    rankings = [
        _rank_proxy_rows(variant="all", records=order, proxy_column="risk_proxy")
        for order in (records, list(reversed(records)), [records[1], records[0], records[2]])
    ]

    assert [[row["counterparty"] for row in ranking] for ranking in rankings] == [
        ["BETA BANK", "GAMMA BANK", "ALPHA BANK"],
        ["BETA BANK", "GAMMA BANK", "ALPHA BANK"],
        ["BETA BANK", "GAMMA BANK", "ALPHA BANK"],
    ]
    with pytest.raises(ValueError, match="Risk proxy 'risk_proxy' must be finite"):
        _rank_proxy_rows(
            variant="all",
            records=[{**records[0], "risk_proxy": float("nan")}, *records[1:]],
            proxy_column="risk_proxy",
        )
    with pytest.raises(ValueError, match="Row value for 'Notional' must be finite"):
        _compute_metrics(
            {
                "all": {
                    "totals": [
                        {"counterparty": "ALPHA BANK", "Notional": float("nan")},
                        {"counterparty": "BETA BANK", "Notional": 30.0},
                        {"counterparty": "GAMMA BANK", "Notional": 20.0},
                    ]
                }
            }
        )


@pytest.fixture
def notional_annualized_volatility_exposures() -> list[dict[str, float | str]]:
    return [
        {
            "counterparty": "A",
            "Notional": 100.0,
            "AnnualizedVolatility": 0.2,
        },
        {
            "counterparty": "B",
            "Notional": 80.0,
            "AnnualizedVolatility": 0.5,
        },
    ]


@pytest.fixture
def position_usd_vol_exposures() -> list[dict[str, float | str]]:
    return [
        {
            "counterparty": "A",
            "PositionUSD": 5_000_000.0,
            "Vol": 0.1,
        },
        {
            "counterparty": "B",
            "PositionUSD": 7_500_000.0,
            "Vol": 0.2,
        },
    ]


@pytest.fixture
def full_proxy_input_exposures() -> list[dict[str, float | str]]:
    return [
        {
            "counterparty": "A",
            "Notional": 100.0,
            "AnnualizedVolatility": 0.2,
            "PositionUSD": 5_000_000.0,
            "Vol": 0.1,
        },
        {
            "counterparty": "B",
            "Notional": 80.0,
            "AnnualizedVolatility": 0.5,
            "PositionUSD": 7_500_000.0,
            "Vol": 0.2,
        },
    ]


def test_compute_notional_breakdown_sums_to_one_multi_asset() -> None:
    exposures = [
        {"counterparty": "A", "asset_class": "Cash", "notional": 100.0},
        {"counterparty": "B", "asset_class": "Equity", "notional": 50.0},
        {"counterparty": "C", "asset_class": "Treasury", "notional": 50.0},
    ]

    breakdown = compute_notional_breakdown(exposures)

    assert breakdown
    assert sum(breakdown.values()) == pytest.approx(1.0, abs=_FRACTION_TOLERANCE)


def test_compute_notional_breakdown_empty_input() -> None:
    assert compute_notional_breakdown([]) == {}


def test_compute_notional_breakdown_single_asset_class() -> None:
    exposures = [
        {"counterparty": "A", "asset_class": "Cash", "notional": 12.5},
        {"counterparty": "B", "asset_class": "Cash", "notional": 7.5},
    ]

    breakdown = compute_notional_breakdown(exposures)

    assert breakdown == {"Cash": 1.0}


def test_compute_totals_aggregates_counterparty_and_asset_class() -> None:
    exposures = [
        {
            "counterparty": "A",
            "asset_class": "Cash",
            "notional": 10.0,
            "prior_notional": 4.0,
        },
        {
            "counterparty": "A",
            "asset_class": "Equity",
            "notional": 5.0,
            "prior_notional": 1.0,
        },
        {
            "counterparty": "B",
            "asset_class": "Cash",
            "notional": 6.0,
            "prior_notional": 3.0,
        },
    ]

    totals = _as_records(compute_totals(exposures))

    assert {
        "group_type",
        "group_name",
        "notional",
        "prior_notional",
        "notional_change",
    } == set(totals[0].keys())

    assert {(row["group_type"], row["group_name"], row["notional"]) for row in totals} == {
        ("counterparty", "A", 15.0),
        ("counterparty", "B", 6.0),
        ("asset_class", "Cash", 16.0),
        ("asset_class", "Equity", 5.0),
    }


def test_apply_repo_cash_to_totals_updates_existing_and_appends_new_counterparty() -> None:
    totals_rows = [
        {
            "counterparty": "CIBC",
            "TIPS": 0.0,
            "Treasury": 0.0,
            "Equity": 10.0,
            "Commodity": 0.0,
            "Currency": 0.0,
            "Notional": 10.0,
            "NotionalChange": 1.0,
        }
    ]

    updated = _as_records(
        apply_repo_cash_to_totals(
            totals_rows,
            {
                "CIBC": 2.5,
                "ASL": 3.0,
            },
        )
    )

    by_counterparty = {row["counterparty"]: row for row in updated}
    assert float(by_counterparty["CIBC"]["Cash"]) == pytest.approx(2.5)
    assert float(by_counterparty["CIBC"]["Notional"]) == pytest.approx(12.5)
    assert float(by_counterparty["ASL"]["Cash"]) == pytest.approx(3.0)
    assert float(by_counterparty["ASL"]["Notional"]) == pytest.approx(3.0)


def test_apply_repo_cash_to_totals_matches_unmapped_counterparty_case_insensitively() -> None:
    totals_rows = [
        {
            "counterparty": "Buckler",
            "TIPS": 10.0,
            "Treasury": 30.0,
            "Equity": 0.0,
            "Commodity": 0.0,
            "Currency": 0.0,
            "Notional": 40.0,
            "NotionalChange": 2.0,
        }
    ]

    updated = _as_records(apply_repo_cash_to_totals(totals_rows, {"BUCKLER": 175_500.0}))

    assert len(updated) == 1
    assert updated[0]["counterparty"] == "Buckler"
    assert float(updated[0]["Cash"]) == pytest.approx(175_500.0)
    assert float(updated[0]["Notional"]) == pytest.approx(175_540.0)
    assert float(updated[0]["NotionalChange"]) == pytest.approx(175_502.0)

    combined = _as_records(
        apply_repo_cash_to_totals(totals_rows, {"Buckler": 100.0, "BUCKLER": 200.0})
    )
    assert len(combined) == 1
    assert combined[0]["counterparty"] == "Buckler"
    assert float(combined[0]["Cash"]) == pytest.approx(300.0)
    assert float(combined[0]["Notional"]) == pytest.approx(340.0)
    assert float(combined[0]["NotionalChange"]) == pytest.approx(302.0)

    appended = _as_records(apply_repo_cash_to_totals([], {"Buckler": 100.0, "BUCKLER": 200.0}))
    assert len(appended) == 1
    assert appended[0]["counterparty"] == "Buckler"
    assert float(appended[0]["Cash"]) == pytest.approx(300.0)
    assert float(appended[0]["Notional"]) == pytest.approx(300.0)


def test_apply_repo_cash_to_totals_rejects_non_numeric_repo_cash() -> None:
    with pytest.raises(ValueError, match="must be numeric"):
        apply_repo_cash_to_totals(
            [{"counterparty": "A", "Notional": 1.0}],
            cast(dict[str, float], {"A": "not-numeric"}),
        )


@pytest.mark.parametrize("existing", [False, True], ids=["appended-row", "existing-row"])
def test_repo_cash_accumulates_aliases_into_one_counterparty(existing: bool) -> None:
    totals_rows = (
        [
            {
                "counterparty": "Citibank",
                "Cash": 4.0,
                "Notional": 20.0,
                "NotionalChange": 3.0,
            }
        ]
        if existing
        else []
    )

    updated = _as_records(
        apply_repo_cash_to_totals(
            totals_rows,
            {" Citibank ": 2.5, "Citigroup": -1.0},
        )
    )

    # Both aliases must find row zero, including a row appended by the first
    # overlay entry. Preserve the signed cash adjustment and update each alias.
    assert len(updated) == 1
    row = updated[0]
    assert row["counterparty"] == "Citibank"
    assert row["Cash"] == pytest.approx(5.5 if existing else 1.5)
    for alias in ("notional", "Notional"):
        assert row[alias] == pytest.approx(21.5 if existing else 1.5)
    for alias in ("notional_change", "NotionalChange"):
        assert row[alias] == pytest.approx(4.5 if existing else 1.5)


def test_apply_repo_cash_to_totals_updates_counterparty_group_rows_from_rollups_schema() -> None:
    totals_rows = [
        {
            "group_type": "counterparty",
            "group_name": "CIBC",
            "notional": 10.0,
            "prior_notional": 8.0,
            "notional_change": 2.0,
        },
        {
            "group_type": "asset_class",
            "group_name": "Cash",
            "notional": 15.0,
            "prior_notional": 14.0,
            "notional_change": 1.0,
        },
    ]

    updated = _as_records(apply_repo_cash_to_totals(totals_rows, {"CIBC": 3.5, "ASL": 1.0}))
    by_key = {(row.get("group_type"), row.get("group_name")): row for row in updated}

    cibc = by_key[("counterparty", "CIBC")]
    assert float(cibc["notional"]) == pytest.approx(13.5)
    assert float(cibc["notional_change"]) == pytest.approx(5.5)

    asl = by_key[("counterparty", "ASL")]
    assert float(asl["notional"]) == pytest.approx(1.0)
    assert float(asl["notional_change"]) == pytest.approx(1.0)
    assert float(asl["Cash"]) == pytest.approx(1.0)


def test_apply_repo_cash_syncs_notional_change_columns() -> None:
    totals_rows = [
        {
            "counterparty": "CIBC",
            "group_type": "counterparty",
            "group_name": "CIBC",
            "Notional": 10.0,
            "NotionalChange": 1.0,
            "notional_change": 2.0,
        },
        {
            "counterparty": "Legacy FCM",
            "Notional": 20.0,
            "NotionalChange": 4.0,
        },
        {
            "counterparty": "Blank Delta",
            "Notional": 30.0,
            "NotionalChange": 7.0,
            "notional_change": "",
        },
    ]

    updated = _as_records(
        apply_repo_cash_to_totals(
            totals_rows,
            {"CIBC": 3.5, "Legacy FCM": 2.0, "Blank Delta": 1.0, "ASL": 250.0},
        )
    )
    by_counterparty = {row["counterparty"]: row for row in updated}
    assert by_counterparty["CIBC"]["notional_change"] == pytest.approx(5.5)
    assert by_counterparty["CIBC"]["NotionalChange"] == pytest.approx(5.5)
    assert by_counterparty["ASL"]["notional_change"] == pytest.approx(250.0)
    assert by_counterparty["ASL"]["NotionalChange"] == pytest.approx(250.0)
    assert by_counterparty["Legacy FCM"]["notional_change"] == pytest.approx(6.0)
    assert by_counterparty["Legacy FCM"]["NotionalChange"] == pytest.approx(6.0)
    assert by_counterparty["Blank Delta"]["notional_change"] == pytest.approx(8.0)
    assert by_counterparty["Blank Delta"]["NotionalChange"] == pytest.approx(8.0)

    _, top_changes = _compute_metrics({"all": {"totals": updated}})
    assert top_changes["all"][0] == {"counterparty": "ASL", "notional_change": 250.0}
    assert top_changes["all"][1:] == [
        {"counterparty": "Blank Delta", "notional_change": 8.0},
        {"counterparty": "Legacy FCM", "notional_change": 6.0},
        {"counterparty": "CIBC", "notional_change": 5.5},
    ]


def test_top_exposures_is_deterministic_for_ties() -> None:
    exposures = [
        {"counterparty": "Bravo", "asset_class": "Equity", "notional": 100.0},
        {"counterparty": "Alpha", "asset_class": "Treasury", "notional": 100.0},
        {"counterparty": "Charlie", "asset_class": "Cash", "notional": 50.0},
    ]

    first = _as_records(top_exposures(exposures, n=3))
    second = _as_records(top_exposures(exposures, n=3))

    assert first == second
    assert [row["counterparty"] for row in first] == ["Alpha", "Bravo", "Charlie"]


def test_top_exposures_is_deterministic_for_fixture_input() -> None:
    pytest.importorskip("pandas")
    totals = parse_fcm_totals(
        _fixture("MOSERS Counterparty Risk Summary 12-31-2025 - All Programs.xlsx")
    )
    totals_rows = _as_records(totals)

    exposures = [
        {
            "counterparty": row["counterparty"],
            "asset_class": asset_class,
            "notional": row[asset_class],
        }
        for row in totals_rows
        for asset_class in ("TIPS", "Treasury", "Equity", "Commodity", "Currency")
    ]

    first = _as_records(top_exposures(exposures, n=10))
    second = _as_records(top_exposures(list(reversed(exposures)), n=10))

    assert first == second


def test_top_changes_sorts_by_absolute_change() -> None:
    totals = [
        {
            "group_type": "counterparty",
            "group_name": "A",
            "notional": 110.0,
            "prior_notional": 100.0,
            "notional_change": 10.0,
        },
        {
            "group_type": "counterparty",
            "group_name": "B",
            "notional": 60.0,
            "prior_notional": 100.0,
            "notional_change": -40.0,
        },
        {
            "group_type": "asset_class",
            "group_name": "Cash",
            "notional": 50.0,
            "prior_notional": 30.0,
            "notional_change": 20.0,
        },
    ]

    top = _as_records(top_changes(totals, n=2))

    assert [row["group_name"] for row in top] == ["B", "Cash"]


@pytest.mark.parametrize("notional_change", [float("nan"), float("inf"), float("-inf")])
def test_top_changes_rejects_non_finite_notional_change(notional_change: float) -> None:
    totals = [
        {
            "group_type": "counterparty",
            "group_name": "A",
            "notional": 100.0,
            "prior_notional": 100.0,
            "notional_change": notional_change,
        }
    ]

    with pytest.raises(ValueError, match="notional_change values must be finite"):
        top_changes(totals)


def test_top_changes_rejects_non_finite_derived_change() -> None:
    totals = [
        {
            "group_type": "counterparty",
            "group_name": "A",
            "notional": sys.float_info.max,
            "prior_notional": -sys.float_info.max,
        }
    ]

    with pytest.raises(ValueError, match="notional_change values must be finite"):
        top_changes(totals)


def test_compute_risk_proxies_calculates_notional_times_annualized_volatility(
    notional_annualized_volatility_exposures: list[dict[str, float | str]],
) -> None:
    records = _as_records(compute_risk_proxies(notional_annualized_volatility_exposures))

    assert [row["risk_proxy_notional_annualized_volatility"] for row in records] == [20.0, 40.0]
    assert all("risk_proxy_position_usd_vol" not in row for row in records)


def test_compute_risk_proxies_calculates_position_usd_times_vol(
    position_usd_vol_exposures: list[dict[str, float | str]],
) -> None:
    records = _as_records(compute_risk_proxies(position_usd_vol_exposures))

    assert [row["risk_proxy_position_usd_vol"] for row in records] == [500000.0, 1500000.0]
    assert all("risk_proxy_notional_annualized_volatility" not in row for row in records)


def test_compute_risk_proxies_calculates_both_proxies_when_all_inputs_exist(
    full_proxy_input_exposures: list[dict[str, float | str]],
) -> None:
    records = _as_records(compute_risk_proxies(full_proxy_input_exposures))

    assert [row["risk_proxy_notional_annualized_volatility"] for row in records] == [20.0, 40.0]
    assert [row["risk_proxy_position_usd_vol"] for row in records] == [500000.0, 1500000.0]


def test_compute_risk_proxies_requires_dataframe_like_or_iterable_of_mappings() -> None:
    with pytest.raises(TypeError, match="exposures_df must be a pandas-like DataFrame"):
        compute_risk_proxies(1.23)


def test_compute_risk_proxies_supports_lowercase_proxy_input_aliases() -> None:
    records = _as_records(
        compute_risk_proxies(
            [
                {
                    "counterparty": "A",
                    "notional": 50.0,
                    "annualized_volatility": 0.2,
                    "position_usd": 2000.0,
                    "vol": 0.1,
                }
            ]
        )
    )

    assert records[0]["risk_proxy_notional_annualized_volatility"] == pytest.approx(10.0)
    assert records[0]["risk_proxy_position_usd_vol"] == pytest.approx(200.0)


def test_compute_totals_rejects_non_mapping_rows() -> None:
    with pytest.raises(TypeError, match="exposures_df row at index 1 must be a mapping"):
        compute_totals([{"counterparty": "A", "asset_class": "Cash", "notional": 1}, 7])


def test_compute_totals_rejects_missing_counterparty() -> None:
    with pytest.raises(ValueError, match="missing required counterparty"):
        compute_totals([{"counterparty": " ", "asset_class": "Cash", "notional": 1}])


def test_compute_totals_rejects_non_numeric_exposure() -> None:
    with pytest.raises(ValueError, match="Row value for 'notional' must be numeric"):
        compute_totals([{"counterparty": "A", "asset_class": "Cash", "notional": "bad"}])


def test_compute_totals_empty_input_keeps_output_schema() -> None:
    result = compute_totals([])
    assert list(result.columns) == [
        "group_type",
        "group_name",
        "notional",
        "prior_notional",
        "notional_change",
    ]
    assert result.empty


def test_compute_totals_without_pandas_preserves_values_and_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "pandas", None)
    result = compute_totals(
        [{"counterparty": "A", "asset_class": "Cash", "notional": 12, "prior_notional": 2}]
    )
    assert result == [
        {
            "group_type": "counterparty",
            "group_name": "A",
            "notional": 12,
            "prior_notional": 2,
            "notional_change": 10,
        },
        {
            "group_type": "asset_class",
            "group_name": "Cash",
            "notional": 12,
            "prior_notional": 2,
            "notional_change": 10,
        },
    ]


def test_repo_cash_empty_overlay_preserves_rows_and_adds_required_columns() -> None:
    original = [{"counterparty": "A", "Notional": 12}]
    result = apply_repo_cash_to_totals(original, {})
    assert result.loc[0, "counterparty"] == "A"
    assert result.loc[0, "Notional"] == 12
    assert result.loc[0, "Cash"] == 0
    assert original == [{"counterparty": "A", "Notional": 12}]


def test_repo_cash_ignores_unidentified_counterparty_group() -> None:
    result = _as_records(
        apply_repo_cash_to_totals(
            [{"group_type": "counterparty", "group_name": " ", "Notional": 5}], {"A": 3}
        )
    )
    assert len(result) == 2
    assert result[0]["Notional"] == 5
    assert result[1]["counterparty"] == "A"
    assert result[1]["Notional"] == 3


def test_repo_cash_rejects_blank_counterparty() -> None:
    with pytest.raises(ValueError, match="empty counterparty key"):
        apply_repo_cash_to_totals([], {" ": 3})


@pytest.mark.parametrize("amount", [float("nan"), float("inf"), float("-inf")])
def test_repo_cash_rejects_non_finite_amount(amount: float) -> None:
    with pytest.raises(ValueError, match="value for 'A' must be finite"):
        apply_repo_cash_to_totals([], {"A": amount})


def test_notional_breakdown_returns_zero_shares_for_zero_total() -> None:
    assert compute_notional_breakdown(
        [
            {"asset_class": "Cash", "notional": 0},
            {"asset_class": "Equity", "notional": 0},
        ]
    ) == {"Cash": 0, "Equity": 0}


@pytest.mark.parametrize("function", [top_exposures, top_changes])
@pytest.mark.parametrize("n", [0, -1])
def test_top_rollups_reject_non_positive_limit(function: Any, n: int) -> None:
    with pytest.raises(ValueError, match="n must be positive"):
        function([], n=n)


@pytest.mark.parametrize("change", [None, "invalid"])
def test_top_changes_rejects_non_numeric_change(change: Any) -> None:
    with pytest.raises(ValueError, match="notional_change values must be numeric"):
        top_changes([{"notional_change": change}])
