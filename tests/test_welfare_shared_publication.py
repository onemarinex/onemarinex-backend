"""Static common-universe privacy checks; historical release safety is separate."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.services.welfare_disclosure import shared_publication_rows


@pytest.fixture(autouse=True)
def minimum_respondents(monkeypatch):
    monkeypatch.setattr(settings, "WELFARE_MIN_RESPONDENTS", 5)


def cohort(people, *, port=1, first_id=1, instant=None, answer="YES"):
    return [SimpleNamespace(id=first_id + index, user_id=person, port_id=port, vessel_id=1,
                            experience_at=instant or datetime(2026, 9, 1, tzinfo=timezone.utc),
                            answers={"went_ashore": answer}, message="")
            for index, person in enumerate(people)]


def ids(rows):
    return {row.id for row in rows}


def test_partial_company_cell_is_withheld_from_six_person_common_cell():
    universe = cohort(range(1, 7))
    assert shared_publication_rows(universe, ids(universe[:5])) == []
    assert shared_publication_rows(universe, ids(universe)) == universe
    assert shared_publication_rows(universe, set()) == []


def test_whole_cell_unions_remain_composable_without_partial_complements():
    first = cohort(range(1, 6))
    second = cohort(range(6, 11), port=2, first_id=6)
    third = cohort(range(11, 17), port=3, first_id=11)
    universe = first + second + third
    first_release = shared_publication_rows(universe, ids(first))
    second_release = shared_publication_rows(universe, ids(second))
    authorized = ids(first + second + third[:5])
    assert shared_publication_rows(universe, authorized) == first_release + second_release
    assert first_release == first
    assert second_release == second


def test_repeated_person_membership_patterns_use_unauthorized_cells_too():
    first = cohort(range(1, 6))
    second = cohort(range(1, 7), port=2, first_id=6)
    # The sixth person has a unique membership pattern; both port populations
    # individually meet k, but releasing the second would expose a complement.
    assert shared_publication_rows(first + second, ids(first)) == first
    assert shared_publication_rows(first + second, ids(second)) == []


def test_repeated_rows_do_not_turn_one_person_into_five_respondents():
    universe = cohort([1] * 5)
    assert shared_publication_rows(universe, ids(universe)) == []


def test_all_source_rows_must_be_authorized_even_for_one_repeated_person():
    first = cohort(range(1, 6))
    repeated = cohort([1], first_id=6)
    assert shared_publication_rows(first + repeated, ids(first)) == []
    assert shared_publication_rows(first + repeated, ids(first + repeated)) == first + repeated


@pytest.mark.parametrize("instant", [
    datetime.fromisoformat("2026-10-01T00:30:00+02:00"),
    datetime(2026, 9, 30, 22, 30),
])
def test_canonical_month_uses_utc_and_treats_naive_storage_as_utc(instant):
    september = cohort(range(1, 6))
    boundary = cohort([6], first_id=6, instant=instant)
    assert shared_publication_rows(september + boundary, ids(september)) == []
    assert shared_publication_rows(september + boundary, ids(september + boundary)) == september + boundary


def test_utc_month_boundary_does_not_merge_distinct_months():
    september = cohort(range(1, 6))
    october = cohort([6], first_id=6, instant=datetime.fromisoformat("2026-09-30T23:30:00-02:00"))
    assert shared_publication_rows(september + october, ids(september + october)) == september


def test_custom_person_cell_and_variant_are_screened_in_common_universe():
    universe = cohort(range(1, 7))
    for row in universe:
        row.crew_id = row.user_id
    universe[-1].answers = {"went_ashore": "NO"}
    options = {"person": lambda row: row.crew_id, "cell": lambda row: row.port_id}
    assert shared_publication_rows(universe, ids(universe), **options) == []
    assert shared_publication_rows(universe, ids(universe), variant=lambda _: "respondent", **options) == universe
