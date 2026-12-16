"""Metro map (operator 2026-12-02): plan actions placed in time, with the
transactions each asks for. Pure timing rules + the order summary."""
from __future__ import annotations

from datetime import datetime, timezone

from app.dashboard import metro
from app.services.request_client import build_order_summary, build_plan_summary

T0 = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)


def test_once_is_one_station_at_t0():
    f, l, n, occ = metro.schedule({"timing_type": "once"}, T0)
    assert (f, l, n, occ) == (T0, T0, 1, [T0])


def test_weekly_for_8_times():
    a = {"timing_type": "repeat", "timing_frequency": 1, "timing_period": 1.0,
         "timing_period_unit": "wk", "timing_bounds_mode": "count", "timing_bounds_count": 8}
    f, l, n, occ = metro.schedule(a, T0)
    assert n == 8 and len(occ) == 8 and (l - f).days == 49
    assert metro.timing_text(a) == "1 gång per vecka, 8 gånger"


def test_dense_cgm_is_a_band_with_its_count():
    a = {"timing_type": "repeat", "timing_frequency": 4, "timing_period": 1.0,
         "timing_period_unit": "h", "timing_bounds_mode": "count", "timing_bounds_count": 400}
    f, l, n, occ = metro.schedule(a, T0)
    assert n == 400 and occ is None
    assert l - f == (400 - 1) * (metro.timedelta(minutes=15))


def test_daily_for_two_weeks_by_duration():
    a = {"timing_type": "repeat", "timing_frequency": 1, "timing_period": 1.0,
         "timing_period_unit": "d", "timing_bounds_mode": "duration",
         "timing_bounds_duration_value": 2.0, "timing_bounds_duration_unit": "wk"}
    assert metro.schedule(a, T0)[2] == 15
    assert metro.timing_text(a) == "1 gång per dygn, i 2 veckor"


def test_open_repeat_has_no_end_and_is_drawn_ahead():
    a = {"timing_type": "repeat", "timing_frequency": 1, "timing_period": 1.0,
         "timing_period_unit": "d"}
    f, l, n, occ = metro.schedule(a, T0)
    assert n is None and occ is None and (l - f).days == metro.OPEN_DAYS


SR = {"guid": "sr-1", "status": "active", "period_start": None,
      "created_at": "2026-12-01T08:00:00+00:00",
      "plan_definition_snapshot": {"title": "Hypertoni", "activities": [
          {"guid": "a2", "title": "Veckorapport", "sort_order": 2, "timing_type": "repeat",
           "timing_frequency": 1, "timing_period": 1.0, "timing_period_unit": "wk",
           "timing_bounds_mode": "count", "timing_bounds_count": 8,
           "transactions": [{"guid": "t2", "concept_name": "Mående", "sort_order": 0}]},
          {"guid": "a1", "title": "Blodtryck", "sort_order": 1, "timing_type": "once",
           "transactions": [{"guid": "t1", "concept_name": "Systoliskt", "unit": "mm[Hg]",
                             "range_min": 90, "range_max": 140, "requirement_type": "required"}]},
      ]}}


def test_the_order_summary_carries_placed_actions_and_says_where_t0_came_from():
    pl = build_order_summary(SR)
    assert pl.t0_source == "ordered_at" and pl.t0 == "2026-12-01T08:00:00Z"
    assert [a.title for a in pl.actions] == ["Blodtryck", "Veckorapport"]
    bp = pl.actions[0]
    assert bp.occurrences == ("2026-12-01T08:00:00Z",)
    assert bp.transactions[0].name == "Systoliskt" and bp.transactions[0].range_max == 140
    # the items (states, T+) are unchanged: still no T+ without period_start
    assert pl.period_start is None


def test_period_start_wins_when_present():
    pl = build_order_summary(dict(SR, period_start="2026-12-10T00:00:00+00:00"))
    assert pl.t0_source == "period_start" and pl.actions[0].first_at == "2026-12-10T00:00:00Z"


# #1104: a CarePlan-sourced plan must draw its metro too. Before the fix
# build_plan_summary set no actions/t0, so the metro was EMPTY for any order
# that produced a CarePlan (Elias' "Dagens/veckans mående").
CP = {"guid": "cp-1", "care_plan_guid": "cp-1", "status": "active",
      "title": "Dagens/veckans mående (EQ5D)", "patient_guid": "p1",
      "plan_definition_guid": "pd1", "period_start": None, "period_end": None,
      "created_at": "2026-12-16T11:41:17+00:00",
      "plan_definition_snapshot": {"title": "Dagens/veckans mående (EQ5D)",
          "activities": [
              {"guid": "a1", "title": "Daglig fråga", "sort_order": 1,
               "timing_type": "repeat", "timing_frequency": 1,
               "timing_period": 1.0, "timing_period_unit": "d",
               "timing_bounds_mode": "duration",
               "timing_bounds_duration_value": 21, "timing_bounds_duration_unit": "d",
               "transactions": [{"guid": "t1", "concept_name": "VAS", "sort_order": 0}]},
              {"guid": "a2", "title": "Veckorapport", "sort_order": 2,
               "timing_type": "repeat", "timing_frequency": 1,
               "timing_period": 1.0, "timing_period_unit": "wk",
               "timing_bounds_mode": "count", "timing_bounds_count": 4,
               "transactions": [{"guid": "t2", "concept_name": "Mående", "sort_order": 0}]},
          ]}}


def test_care_plan_summary_draws_its_metro():
    pl = build_plan_summary(CP)
    # the fix: actions are placed, with the plan's creation date as T0
    assert pl.t0_source == "ordered_at" and pl.t0 == "2026-12-16T11:41:17Z"
    assert [a.title for a in pl.actions] == ["Daglig fråga", "Veckorapport"]
    assert pl.actions[0].first_at == "2026-12-16T11:41:17Z"   # not empty
    assert pl.actions[1].count == 4                            # 4 weekly stations
