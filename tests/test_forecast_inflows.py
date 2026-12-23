"""Forecast-only inflows are independent of imported history and account selection."""

import sqlite3
from datetime import date, timedelta

import pytest

from hermes_finance import api, db, reports, reports_page
from test_reports_numbers import TODAY, TS, _account, _txn, books  # noqa: F401


def _payroll(books, amounts, *, account="acc_chk", first=TODAY - timedelta(days=59), step=14):
    for i, amount in enumerate(amounts):
        _txn(books, f"pay_new_{i}", (first + timedelta(days=i * step)).isoformat(), -amount,
             "Example Payroll", "wages", account=account)
    return f"{account}|USD|example payroll"


def _events(payload, kind):
    return [(e["date"], e["amount"]) for e in payload["events"] if e["kind"] == kind]


def test_recurring_payroll_survives_bonus_without_forecasting_it(books):
    key = _payroll(books, [1300] * 5)
    date_before_bonus = TODAY - timedelta(days=1)
    before = reports.forecast(books, date_before_bonus, paychecks={key: "add"})
    _txn(books, "bonus", date_before_bonus.isoformat(), -5000, "Example Payroll", "wages")
    pending = reports.forecast(books, date_before_bonus)
    source = next(s for s in pending["paychecks"]["detected"] if s["key"] == key)
    assert source["answer"] is None and source["cadence"] == "biweekly"
    assert _events(pending, "paycheck") == []
    added = reports.forecast(books, date_before_bonus, paychecks={key: "add"})
    assert _events(added, "paycheck") == _events(before, "paycheck") == [("2026-11-26", 1300), ("2026-12-10", 1300)]
    assert books.execute("SELECT category FROM v_transactions WHERE transaction_id='bonus'").fetchone()[0] == "Income"


@pytest.mark.parametrize(("checks", "posted", "forecast_day", "dates", "review", "unfiltered"), [
    (3, "2026-10-08", date(2026, 10, 16), ["2026-10-29", "2026-11-12"], None,
     ["2026-10-22", "2026-10-29", "2026-11-05", "2026-11-12"]),
    (4, "2026-11-11", TODAY, ["2026-11-26", "2026-12-10"], "2026-11-12", ["2026-11-25", "2026-12-09"]),
])
def test_automatic_payroll_prefers_regular_checks_over_a_moderate_outlier(books, checks, posted, forecast_day,
                                                                       dates, review, unfiltered):
    key = _payroll(books, [1300] * checks)
    _txn(books, "moderate_extra", posted, -1820, "Example Payroll", "wages")
    payload = reports.forecast(books, forecast_day, paychecks={key: "add"})
    source = next(s for s in payload["paychecks"]["detected"] if s["key"] == key)
    assert _events(payload, "paycheck") == [(day, 1300) for day in dates]
    assert source.get("payday_needs_review") == review

    api.save_settings(books, {"reports_paycheck_overrides": {key: False}})
    payload = reports.forecast(books, forecast_day)
    assert _events(payload, "paycheck") == [(day, 1300) for day in unfiltered]
    assert "payday_needs_review" not in next(s for s in payload["paychecks"]["detected"] if s["key"] == key)


@pytest.mark.parametrize(("changed", "amount", "total", "review"), [
    ([910], 1300, 2600, None),
    ([910] * 2, 910, 1820, None),
    ([910] * 3, 910, 1820, None),
    ([910] * 4, 910, 1820, None),
    ([1820], 1300, 2600, "2026-11-12"),
    ([1460, 1460, 1820], 1460, 2920, "2026-11-12"),
    ([1820, 1810], 1810, 3620, None),
    ([1690] * 2, 1690, 3380, None),
    ([1690] * 3, 1690, 3380, None),
    ([1690] * 4, 1690, 3380, None),
])
def test_pay_amount_changes_on_payday_keep_the_schedule(books, changed, amount, total, review):
    first = date(2026, 11, 12) - timedelta(weeks=2 * (7 + len(changed)))
    key = _payroll(books, [1300] * 8 + changed, first=first)
    result = reports.forecast(books, TODAY, paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2026-11-26", amount), ("2026-12-10", amount)]
    assert result["expected"]["in"] == total
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    assert (source["cadence"], source["last_date"], source.get("payday_needs_review")) == (
        "biweekly", "2026-11-12", review)
    assert any("check whether" in warning and "Example Payroll" in warning for warning in result["warnings"]) == bool(review)


def test_on_schedule_amount_changes_count_even_with_a_separate_bonus(books):
    key = _payroll(books, [1300] * 8 + [910, 910, 1300], first=date(2026, 6, 25))
    _txn(books, "off_cycle_bonus", "2026-11-14", -5000, "Example Payroll", "wages")
    api.save_settings(books, {"reports_paycheck_overrides": {key: True}})
    result = reports.forecast(books, TODAY)
    assert _events(result, "paycheck") == [("2026-11-26", 910), ("2026-12-10", 910)]
    assert result["expected"]["in"] == 1820


@pytest.mark.parametrize("shift", [-1, 1])
@pytest.mark.parametrize(("changed", "expected"), [
    ([910], 1300), ([910] * 2, 910), ([910] * 4, 910), ([1690] * 2, 1690), ([1690] * 4, 1690),
    ([780] * 2, 780),
])
@pytest.mark.parametrize("shifted_checks", [1, 2])
def test_on_date_pay_change_after_a_shift_fills_the_paid_cycle(books, shift, changed, expected, shifted_checks):
    holiday = date(2026, 11, 26)
    key = _payroll(books, [1300] * 10, first=holiday - timedelta(weeks=20))
    for i in range(shifted_checks):
        posted = holiday + timedelta(days=14 * i + shift)
        _txn(books, f"shifted_pay_{i}", posted.isoformat(), -1300, "Example Payroll", "wages")
    for i, amount in enumerate(changed, shifted_checks):
        due = holiday + timedelta(weeks=2 * i)
        _txn(books, f"changed_pay_{i}", due.isoformat(), -amount, "Example Payroll", "wages")
    result = reports.forecast(books, due + timedelta(days=1), 30, paychecks={key: "add"})
    assert _events(result, "paycheck") == [((due + timedelta(weeks=2 * i)).isoformat(), expected) for i in (1, 2)]
    assert result["expected"]["in"] == 2 * expected
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    assert (source["last_date"], source.get("payday_needs_review")) == (due.isoformat(), None)


@pytest.mark.parametrize(("credits", "paid", "review"), [
    ([(4, 780)], True, None),
    ([(3, 780)], False, None),
    ([(4, 50)], False, None),
    ([(4, 780), (5, 5000)], False, "2026-12-04"),
])
def test_deep_short_check_fills_only_an_uncontested_on_date_payday(books, credits, paid, review):
    key = _payroll(books, [1300] * 11, first=date(2026, 7, 3))
    for i, (day, amount) in enumerate(credits):
        _txn(books, f"credit_{i}", date(2026, 12, day).isoformat(), -amount, "Example Payroll", "wages")
    result = reports.forecast(books, date(2026, 12, 7), 30, paychecks={key: "add"})
    overdue = [("2026-12-07", 1300)] if not (paid or review) else []
    assert _events(result, "paycheck") == overdue + [("2026-12-18", 1300), ("2027-01-01", 1300)]
    assert result["expected"]["in"] == (3900 if overdue else 2600)
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    assert (source["last_date"], source.get("payday_needs_review")) == (
        "2026-12-04" if paid else "2026-11-20", review,
    )


@pytest.mark.parametrize("posted", ["2026-12-03", "2026-12-05", "2026-12-07"])
@pytest.mark.parametrize(("preceding", "amount", "total"), [(1300, 1300, 2600), (910, 910, 1820)])
def test_shifted_pay_amount_counts_without_moving_payday(books, posted, preceding, amount, total):
    key = _payroll(books, [1300] * 10 + [preceding], first=date(2026, 7, 3))
    _txn(books, "shifted_check", posted, -910, "Example Payroll", "wages")
    result = reports.forecast(books, max(date(2026, 12, 5), date.fromisoformat(posted)), paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2026-12-18", amount), ("2027-01-01", amount)]
    assert result["expected"]["in"] == total
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    assert (source["last_date"], source["next_expected"], source.get("payday_needs_review")) == (
        posted, "2026-12-18", None)


@pytest.mark.parametrize(("credits", "last_date", "review"), [
    ([(3, 910), (4, 920)], "2026-12-04", None),
    ([(3, 910), (5, 920)], "2026-11-20", "2026-12-04"),
    ([(4, 910), (4, 920)], "2026-11-20", "2026-12-04"),
    ([(3, 1050), (5, 1070)], "2026-11-20", "2026-12-04"),
    ([(4, 1050), (4, 1070)], "2026-11-20", "2026-12-04"),
    ([(4, 1050), (5, 1070)], "2026-12-04", None),
    ([(4, 910), (5, 1100)], "2026-12-04", None),
    ([(3, 1300), (4, 1050)], "2026-12-03", None),
    ([(4, 1050), (5, 1300)], "2026-12-05", None),
    ([(3, 1300), (5, 1050)], "2026-12-03", None),
    ([(3, 1050), (5, 1300)], "2026-12-05", None),
    ([(4, 1300), (4, 1300)], "2026-11-20", "2026-12-04"),
    ([], "2026-11-20", None),
])
def test_competing_credits_do_not_add_an_overdue_paycheck(books, credits, last_date, review):
    key = _payroll(books, [1300] * 11, first=date(2026, 7, 3))
    for i, (day, amount) in enumerate(credits):
        _txn(books, f"credit_{i}", date(2026, 12, day).isoformat(), -amount, "Example Payroll", "wages")
    result = reports.forecast(books, date(2026, 12, 5), paychecks={key: "add"})
    overdue = [] if credits else [("2026-12-05", 1300)]
    assert _events(result, "paycheck") == overdue + [("2026-12-18", 1300), ("2027-01-01", 1300)]
    assert result["expected"]["in"] == (2600 if credits else 3900)
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    assert (source["last_date"], source.get("payday_needs_review")) == (last_date, review)
    assert source["count"] == (12 if credits and review is None else 11)
    assert any("check whether" in w and "Example Payroll" in w for w in result["warnings"]) == bool(review)


def test_future_disputed_payday_is_skipped_but_earlier_missed_payday_is_not(books):
    key = _payroll(books, [1300] * 10, first=date(2026, 7, 6))
    _txn(books, "friday_credit", "2026-12-04", -910, "Example Payroll", "wages")
    _txn(books, "saturday_credit", "2026-12-05", -920, "Example Payroll", "wages")
    result = reports.forecast(books, date(2026, 12, 5), 32, paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2026-12-05", 1300), ("2026-12-21", 1300), ("2027-01-04", 1300)]
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    assert (source["next_expected"], source["payday_needs_review"]) == ("2026-11-23", "2026-12-07")


@pytest.mark.parametrize("step", [7, 14])
def test_recent_disputed_payday_keeps_later_checks_after_an_expired_miss(books, step):
    due = date(2026, 12, 4)
    key = _payroll(books, [1300] * 10, first=due - timedelta(days=11 * step), step=step)
    _txn(books, "early_credit", "2026-12-03", -1050, "Example Payroll", "wages")
    _txn(books, "late_credit", "2026-12-05", -1070, "Example Payroll", "wages")
    result = reports.forecast(books, date(2026, 12, 5), 2 * step + 1, paychecks={key: "add"})
    assert _events(result, "paycheck") == [((due + timedelta(days=n * step)).isoformat(), 1300) for n in (1, 2)]
    assert result["expected"]["in"] == 2600
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    assert (source["payday_needs_review"], source["count"]) == (due.isoformat(), 10)
    assert any(f"check whether a deposit near {due}" in warning for warning in result["warnings"])

    stale = reports.forecast(books, due + timedelta(days=2 * step + 1), paychecks={key: "add"})
    assert not any(s["key"] == key for s in stale["paychecks"]["detected"])


@pytest.mark.parametrize(("credits", "last_date", "review"), [
    ([(4, 1050), (4, 1070)], "2026-11-19", "2026-12-04"),
    ([(3, 910), (4, 920)], "2026-12-04", None),
])
def test_one_shifted_paycheck_does_not_move_the_next_contested_payday(books, credits, last_date, review):
    key = _payroll(books, [1300] * 10, first=date(2026, 7, 3))
    _txn(books, "early_paycheck", "2026-11-19", -1300, "Example Payroll", "wages")
    for i, (day, amount) in enumerate(credits):
        _txn(books, f"credit_{i}", date(2026, 12, day).isoformat(), -amount, "Example Payroll", "wages")
    result = reports.forecast(books, date(2026, 12, 5), paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2026-12-18", 1300), ("2027-01-01", 1300)]
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    assert (source["last_date"], source.get("payday_needs_review"), source["count"]) == (last_date, review, 11 + (review is None))


@pytest.mark.parametrize(("shift", "outside_window"), [(-1, -2), (3, 4)])
def test_repeated_contested_checks_do_not_adopt_the_posting_weekday(books, shift, outside_window):
    key = _payroll(books, [1300] * 11, first=date(2026, 7, 3))
    for i, offset in enumerate((shift, shift, outside_window)):
        due = date(2026, 12, 4) + timedelta(weeks=2 * i)
        _txn(books, f"on_date_{i}", due.isoformat(), -1050, "Example Payroll", "wages")
        _txn(books, f"shifted_{i}", (due + timedelta(days=offset)).isoformat(), -1300, "Example Payroll", "wages")
    result = reports.forecast(books, date(2027, 1, 5), paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2027-01-15", 1300), ("2027-01-29", 1300)]
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    assert (source["last_date"], source["count"], source.get("payday_needs_review")) == ("2027-01-01", 14, None)


@pytest.mark.parametrize("posted", ["2026-12-17", "2026-12-21"])
def test_lone_shift_after_resolved_contest_fills_its_payday(books, posted):
    key = _payroll(books, [1300] * 11, first=date(2026, 7, 3))
    _txn(books, "regular_early", "2026-12-03", -1300, "Example Payroll", "wages")
    _txn(books, "extra_on_date", "2026-12-04", -1050, "Example Payroll", "wages")
    _txn(books, "lone_check", posted, -910, "Example Payroll", "wages")
    result = reports.forecast(books, date(2026, 12, 22), paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2027-01-01", 1300), ("2027-01-15", 1300)]
    assert result["expected"]["in"] == 2600
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    assert (source["last_date"], source["count"], source.get("payday_needs_review")) == (posted, 13, None)


@pytest.mark.parametrize(("first", "step", "credits", "later"), [
    (date(2026, 7, 3), 14, ["2026-12-02", "2026-12-16", "2026-12-30"], ["2027-01-13", "2027-01-27"]),
    (date(2026, 10, 2), 7, ["2026-11-30", "2026-12-07", "2026-12-14"], ["2026-12-21", "2026-12-28"]),
])
def test_uncontested_paychecks_can_establish_a_new_weekday(books, first, step, credits, later):
    regular = 11 if step == 14 else 9
    key = _payroll(books, [1300] * regular, first=first, step=step)
    for day, amount in zip(credits, [1300, 1300, 910 if step == 7 else 1300]):
        _txn(books, f"credit_{day}", day, -amount, "Example Payroll", "wages")
    result = reports.forecast(books, date.fromisoformat(credits[-1]), 2 * step + 1, paychecks={key: "add"})
    assert _events(result, "paycheck") == [(day, 1300) for day in later]
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    assert (source["last_date"], source["count"]) == (credits[-1], regular + 3)


@pytest.mark.parametrize(("credits", "last_day", "review"), [
    ([(3, 950), (5, 910)], 5, None),
    ([(4, 950), (5, 910)], 5, None),
    ([(3, 640), (4, 670)], 4, None),
    ([(3, 640), (5, 670)], None, "2026-12-04"),
])
def test_competing_credits_use_the_established_amount_after_a_pay_cut(books, credits, last_day, review):
    key = _payroll(books, [1300] * 8 + [910] * 3, first=date(2026, 7, 3))
    for i, (day, amount) in enumerate(credits):
        _txn(books, f"credit_{i}", date(2026, 12, day).isoformat(), -amount, "Example Payroll", "wages")
    result = reports.forecast(books, date(2026, 12, 5), paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2026-12-18", 910), ("2027-01-01", 910)]
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    last_date = date(2026, 12, last_day).isoformat() if last_day else "2026-11-20"
    assert (source["last_date"], source.get("payday_needs_review"), source["count"]) == (last_date, review, 11 + bool(last_day))


@pytest.mark.parametrize("step", [7, 14])
@pytest.mark.parametrize("extra", [900, 1300])
@pytest.mark.parametrize("last_amount", [1000, 1300])
def test_an_uncontested_check_confirms_repeated_on_date_amounts(books, step, extra, last_amount):
    payday = date(2026, 12, 4)
    key = _payroll(books, [1300] * 9 + [1000, 1000, last_amount], first=payday - timedelta(days=11 * step), step=step)
    for i in (1, 2):
        day = (payday - timedelta(days=i * step)).isoformat()
        _txn(books, f"extra_{i}", day, -extra, "Example Payroll", "wages")
    if extra == 900:
        unresolved = payday - timedelta(days=step)
        before = next(s for s in reports.detected_paychecks(books, unresolved)["sources"] if s["key"] == key)
        assert (before["amount"], before.get("payday_needs_review")) == (1300, unresolved.isoformat())
    result = reports.forecast(books, date(2026, 12, 7), 30, paychecks={key: "add"})
    dates = [(payday + timedelta(days=i * step)).isoformat() for i in range(1, 29 // step + 1)]
    assert _events(result, "paycheck") == [(day, last_amount) for day in dates]
    assert result["expected"]["in"] == len(dates) * last_amount
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    assert (source["last_date"], source.get("payday_needs_review")) == (payday.isoformat(), None)
    following = payday + timedelta(days=step)
    _txn(books, "next_pay", following.isoformat(), -1000, "Example Payroll", "wages")
    _txn(books, "next_extra", following.isoformat(), -1300, "Example Payroll", "wages")
    after = next(s for s in reports.detected_paychecks(books, following)["sources"] if s["key"] == key)
    assert (after["amount"], after["last_date"], after.get("payday_needs_review")) == (
        last_amount, following.isoformat(), None,
    )


@pytest.mark.parametrize("nov", ["2026-11-27", "2026-11-30"])
@pytest.mark.parametrize("day", ["2026-12-30", "2026-12-31"])
def test_competing_month_end_credits_keep_the_calendar_anchor(books, nov, day):
    for i, (posted, amount) in enumerate([
        ("2026-07-31", 1300), ("2026-08-31", 1300), ("2026-09-30", 1300),
        ("2026-10-31", 1300), (nov, 1300), (day, 1050), ("2027-01-01", 1070),
    ]):
        _txn(books, f"month_end_{i}", posted, -amount, "Example Payroll", "wages")
    key = "acc_chk|USD|example payroll"
    result = reports.forecast(books, date(2027, 1, 1), 60, paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2027-01-31", 1300), ("2027-02-28", 1300)]
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    assert source["anchor_day"] == 31
    assert source.get("payday_needs_review") == ("2026-12-31" if day.endswith("30") else None)


def test_a_delayed_regular_paycheck_and_an_extra_do_not_fill_the_same_cycle(books):
    key = _payroll(books, [1300] * 8 + [910, 910], first=date(2026, 7, 24))
    # Nov 13 really was short. The Nov 27 credit is separate from payroll, which arrived Monday instead of Friday.
    _txn(books, "monday_paycheck", "2026-11-30", -1300, "Example Payroll", "wages")
    result = reports.forecast(books, date(2026, 12, 1), paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2026-12-11", 1300), ("2026-12-25", 1300)]
    assert result["expected"]["in"] == 2600
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    assert (source["last_date"], source["count"]) == ("2026-11-30", 10)


@pytest.mark.parametrize(("posted", "today", "events", "total"), [
    # Four days after the credit is too close for a separate weekly paycheck; six days fits the cadence.
    ("2026-12-29", date(2026, 12, 30), [("2027-01-05", 1300), ("2027-01-12", 1300)], 2600),
    ("2026-12-31", date(2027, 1, 1), [("2027-01-08", 910), ("2027-01-15", 910)], 1820),
])
def test_changed_weekly_amounts_must_fit_separate_pay_cycles(books, posted, today, events, total):
    key = _payroll(books, [1300] * 8 + [910, 910], first=date(2026, 10, 23), step=7)
    _txn(books, "regular_paycheck", posted, -1300, "Example Payroll", "wages")
    result = reports.forecast(books, today, 15, paychecks={key: "add"})
    assert _events(result, "paycheck") == events
    assert result["expected"]["in"] == total


@pytest.mark.parametrize("extra_on_payday", [False, True])
def test_a_holiday_shift_does_not_make_the_next_off_cycle_credit_a_paycheck(books, extra_on_payday):
    key = _payroll(books, [1300] * 8, first=date(2026, 10, 2), step=7)
    _txn(books, "early_paycheck", "2026-11-26", -1300, "Example Payroll", "wages")
    if extra_on_payday:
        _txn(books, "holiday_credit", "2026-11-26", -1250, "Example Payroll", "wages")
    _txn(books, "extra_credit", "2026-12-03", -910, "Example Payroll", "wages")
    result = reports.forecast(books, date(2026, 12, 4), 14, paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2026-12-04", 1300), ("2026-12-11", 1300)]
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    assert (source["last_date"], source["count"]) == ("2026-11-26", 9)

    for day, amount in [("2026-12-04", 1300), ("2026-12-11", 1300), ("2026-12-18", 910), ("2026-12-25", 910)]:
        _txn(books, f"pay_{day}", day, -amount, "Example Payroll", "wages")
    if extra_on_payday:
        _txn(books, "friday_credit", "2026-12-11", -1250, "Example Payroll", "wages")
    result = reports.forecast(books, date(2026, 12, 26), 14, paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2027-01-01", 910), ("2027-01-08", 910)]
    assert result["expected"]["in"] == 1820


@pytest.mark.parametrize(("nov", "dec"), [("2026-11-30", "2026-12-31"), ("2026-11-27", "2027-01-01")])
def test_a_raise_on_a_short_months_last_day_preserves_the_month_end_schedule(books, nov, dec):
    for day, amount in [("2026-08-31", 1300), ("2026-09-30", 1300), ("2026-10-31", 1300),
                        (nov, 1690), (dec, 1690)]:
        _txn(books, f"pay_{day}", day, -amount, "Example Payroll", "wages")
    key = "acc_chk|USD|example payroll"
    result = reports.forecast(books, date(2027, 1, 1), 60, paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2027-01-31", 1690), ("2027-02-28", 1690)]


def test_a_changed_bimonthly_paycheck_keeps_the_established_month_end_anchor(books):
    for day, amount in [("2025-12-31", 1300), ("2026-02-28", 1300), ("2026-04-30", 1300),
                        ("2026-06-30", 1690)]:
        _txn(books, f"pay_{day}", day, -amount, "Example Payroll", "wages")
    key = "acc_chk|USD|example payroll"
    result = reports.forecast(books, date(2026, 6, 30), 62, paychecks={key: "add"})
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    assert source["last_date"] == "2026-06-30"
    assert (source["anchor_day"], source["next_expected"]) == (31, "2026-08-31")
    assert result["expected"]["in"] == 0


def test_credits_on_one_shifted_monthly_payday_do_not_confirm_a_new_anchor(books):
    for i, day in enumerate(["2026-04-30", "2026-05-31", "2026-06-30", "2026-07-31", "2026-08-31",
                             "2026-09-28", "2026-09-28", "2026-09-28"]):
        _txn(books, f"month_end_{i}", day, -1300, "Example Payroll", "wages")
    _txn(books, "extra_credit", "2026-10-28", -910, "Example Payroll", "wages")
    key = "acc_chk|USD|example payroll"
    result = reports.forecast(books, date(2026, 10, 28), paychecks={key: "add"})
    assert _events(result, "paycheck") == [("2026-10-28", 1300)]
    assert result["expected"]["in"] == 1300


@pytest.mark.parametrize(("posted", "forecast_day", "events"), [
    # A standalone bonus on payday is not proof that pay landed. Call out the ambiguity.
    ("2026-11-12", TODAY, [("2026-11-26", 1300), ("2026-12-10", 1300)]),
    # A combined payment can arrive early; don't add an overdue duplicate to the opening balance.
    ("2026-11-11", TODAY, [("2026-11-26", 1300), ("2026-12-10", 1300)]),
    # A recent ambiguous payday should not make the whole source disappear as stale.
    ("2026-11-12", date(2026, 11, 27), [("2026-11-27", 1300), ("2026-12-10", 1300), ("2026-12-24", 1300)]),
])
def test_large_deposit_near_payday_flags_only_that_cycle(books, posted, forecast_day, events):
    key = _payroll(books, [1300] * 4)
    _txn(books, "large_deposit", posted, -5000, "Example Payroll", "wages")
    payload = reports.forecast(books, forecast_day, paychecks={key: "add"})
    src = next(s for s in payload["paychecks"]["detected"] if s["key"] == key)
    assert src["last_date"] == "2026-10-29"
    assert src["payday_needs_review"] == "2026-11-12"
    assert any("check whether" in w and "Example Payroll" in w for w in payload["warnings"])
    assert _events(payload, "paycheck") == events
    # Once the separate regular check arrives, the schedule doesn't need a warning for that cycle.
    _txn(books, "regular_deposit", "2026-11-12", -1300, "Example Payroll", "wages")
    resolved = reports.forecast(books, TODAY, paychecks={key: "add"})
    assert "payday_needs_review" not in next(s for s in resolved["paychecks"]["detected"] if s["key"] == key)
    assert _events(resolved, "paycheck") == [("2026-11-26", 1300), ("2026-12-10", 1300)]


@pytest.mark.parametrize(("due", "posted"), [
    (date(2026, 12, 4), "2026-12-07"),  # Friday's payday could post the following Monday.
    (date(2026, 12, 7), "2026-12-04"),  # Monday's payday could post the preceding Friday.
    (date(2026, 12, 8), "2026-12-10"),  # Preserve the existing two-calendar-day warning.
])
def test_large_deposit_warns_across_the_payday_window(books, due, posted):
    key = _payroll(books, [1300] * 11, first=due - timedelta(weeks=22))
    _txn(books, "large_deposit", posted, -5000, "Example Payroll", "wages")
    result = reports.forecast(books, max(due, date.fromisoformat(posted)), paychecks={key: "add"})
    assert _events(result, "paycheck") == [((due + timedelta(weeks=w)).isoformat(), 1300) for w in (2, 4)]
    assert result["expected"]["in"] == 2600
    source = next(s for s in result["paychecks"]["detected"] if s["key"] == key)
    assert source["last_date"] == (due - timedelta(weeks=2)).isoformat()
    assert source["payday_needs_review"] == due.isoformat()
    assert any(f"check whether a deposit near {due}" in warning for warning in result["warnings"])


def test_manual_source_can_include_or_ignore_outliers_without_duplicate_events(books):
    key = _payroll(books, [1300, 1300, 1300, 1300, 5000])
    api.save_settings(books, {"reports_paychecks": {key: "add"}, "reports_paycheck_overrides": {key: True}})
    filtered = reports_page.forecast(books, {}, TODAY)
    source = next(s for s in filtered["paychecks"]["sources"] if s["key"] == key)
    assert source == {"key": key, "label": "Example Payroll", "account_id": "acc_chk",
                      "account_name": "Everyday checking", "manual": True, "detected": True, "exclude_outliers": True,
                      "saved_answer": "add"}
    assert _events(filtered, "paycheck") == [("2026-11-26", 1300), ("2026-12-10", 1300)]
    saved = api.save_settings(books, {"reports_paycheck_overrides": {key: False}})
    assert saved["reports_paycheck_overrides"] == {key: False}
    unfiltered = reports.forecast(books, TODAY)
    assert _events(unfiltered, "paycheck") == [("2026-11-26", 1300), ("2026-12-10", 1300)]
    api.save_settings(books, {"reports_paycheck_overrides": {}, "reports_paychecks": {}})
    assert _events(reports.forecast(books, TODAY), "paycheck") == []


def test_manual_source_cannot_invent_an_unknown_cadence(books):
    key = _payroll(books, [1300] * 2)
    before = reports_page.forecast(books, {}, TODAY)
    assert any(s["key"] == key and not s["detected"] for s in before["paychecks"]["sources"])
    api.save_settings(books, {"reports_paycheck_overrides": {key: False}})
    after = reports_page.forecast(books, {}, TODAY)
    assert any(s["key"] == key and s["manual"] and not s["detected"] for s in after["paychecks"]["sources"])
    assert _events(after, "paycheck") == []


def test_planned_inflows_are_one_off_forecast_only_and_respect_account_and_window(books):
    row = {"label": "Expected reimbursement", "date": "2026-11-20", "amount": "42.75", "account_id": "acc_sav"}
    baseline = books.execute("SELECT count(*) FROM transactions").fetchone()[0]
    saved, = api.save_settings(books, {"reports_planned_inflows": [row]})["reports_planned_inflows"]
    assert saved == row | {"id": saved["id"], "amount": 42.75, "currency": "USD"}
    assert _events(reports.forecast(books, TODAY), "planned_inflow") == []  # savings is not ticked
    accounts = ["acc_chk", "acc_sav"]
    assert _events(reports.forecast(books, TODAY, 5, accounts=accounts), "planned_inflow") == []
    included = reports.forecast(books, TODAY, 6, accounts=accounts)
    assert _events(included, "planned_inflow") == [("2026-11-20", 42.75)]
    assert included["expected"]["in"] == 42.75
    assert "planned_inflows" not in included
    assert reports_page.forecast(books, {}, TODAY)["planned_inflows"] == [saved]
    assert _events(reports.forecast(books, date(2026, 11, 21), accounts=accounts), "planned_inflow") == []
    edited, = api.save_settings(books, {"reports_planned_inflows": [saved | {"amount": "21.50"}]})["reports_planned_inflows"]
    assert edited == saved | {"amount": 21.50}
    assert api.save_settings(books, {"reports_planned_inflows": []})["reports_planned_inflows"] == []
    assert books.execute("SELECT count(*) FROM transactions").fetchone()[0] == baseline


def test_forecast_settings_limits_round_trip_in_utf16():
    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA encoding = 'UTF-16'")
        db.init_schema(conn)
        conn.execute("INSERT INTO items (item_id, institution_id, institution_name, access_token, status, created_at) "
                     "VALUES ('item_a', 'ins_1', 'Bank', 'tok', 'active', ?)", (TS,))
        account = "example-checking-" + "x" * 50
        _account(conn, account, "Checking", "depository", "checking", 2000, 2000)
        row = {"label": "x" * 120, "date": "2026-11-20", "amount": 42.75, "account_id": account}
        plans = api.save_settings(conn, {"reports_planned_inflows": [row] * 100})["reports_planned_inflows"]
        assert len(plans) == 100
        assert api.settings(conn)["reports_planned_inflows"] == plans


def test_planned_inflow_can_match_early_different_deposit_and_unmatch(books):
    plan = {"label": "Expected reimbursement", "date": "2026-11-20", "amount": "42.75", "account_id": "acc_chk"}
    row, = api.save_settings(books, {"reports_planned_inflows": [plan]})["reports_planned_inflows"]
    _txn(books, "deposit_early", "2026-11-14", -40, "Example reimbursement", "other_income")
    ledger = [tuple(r) for r in books.execute("SELECT * FROM transactions ORDER BY transaction_id")]
    assert _events(reports.forecast(books, TODAY), "planned_inflow") == [("2026-11-20", 42.75)]

    update = row | {"matched_transaction_id": "deposit_early"}
    saved, = api.save_settings(books, {"reports_planned_inflows": [update]}, today=TODAY)["reports_planned_inflows"]
    assert saved == update
    payload = reports_page.forecast(books, {}, TODAY)
    assert _events(payload, "planned_inflow") == []
    assert payload["expected"]["in"] == 0
    assert payload["planned_inflows"] == [saved | {"match": {
        "transaction_id": "deposit_early", "date": "2026-11-14", "label": "Example reimbursement", "amount": 40}}]
    assert [tuple(r) for r in books.execute("SELECT * FROM transactions ORDER BY transaction_id")] == ledger
    assert "planned_inflows" not in reports.forecast(books, TODAY)

    books.execute("UPDATE transactions SET removed=1 WHERE transaction_id='deposit_early'")
    # An ordinary edit does not drop the link, even when the transaction no longer exists in the feed.
    edited, = api.save_settings(books, {"reports_planned_inflows": [row | {"label": "Revised reimbursement"}]},
                                today=TODAY)["reports_planned_inflows"]
    assert edited["matched_transaction_id"] == "deposit_early"
    unavailable = reports_page.forecast(books, {}, TODAY)
    assert unavailable["planned_inflows"] == [edited | {"match": None}]
    assert _events(unavailable, "planned_inflow") == []
    api.save_settings(books, {"reports_planned_inflows": [edited | {"matched_transaction_id": None}]}, today=TODAY)
    assert _events(reports.forecast(books, TODAY), "planned_inflow") == [("2026-11-20", 42.75)]


def test_planned_inflow_candidates_and_validation(books):
    plan = {"label": "Expected deposit", "date": "2026-11-15", "amount": "42.75", "account_id": "acc_chk"}
    first, second = api.save_settings(books, {"reports_planned_inflows": [plan, plan]})["reports_planned_inflows"]
    _txn(books, "exact", "2026-11-12", -42.75, "Exact", "other_income")
    _txn(books, "close", "2026-11-15", -45, "Close", "other_income")
    _txn(books, "old_exact", "2026-10-01", -42.75, "Old exact", "other_income")
    _txn(books, "pending", "2026-11-15", -42.75, "Pending", "other_income")
    books.execute("UPDATE transactions SET pending=1 WHERE transaction_id='pending'")
    _txn(books, "foreign", "2026-11-15", -42.75, "Foreign", "other_income", currency="EUR")
    _txn(books, "other_account", "2026-11-15", -42.75, "Other account", "other_income", account="acc_sav")
    _txn(books, "outflow", "2026-11-15", 42.75, "Outflow", "groceries")
    _txn(books, "own_transfer", "2026-11-15", -42.75, "Transfer", "transfer_out")
    _txn(books, "future", "2026-11-16", -42.75, "Future", "other_income")
    before = reports_page.forecast_inflow_matches(books, {"id": first["id"]}, TODAY)["candidates"]
    ids = [r["transaction_id"] for r in before]
    assert ids[:2] == ["exact", "close"]
    invalid = {"pending", "foreign", "other_account", "outflow", "own_transfer", "future", "unknown"}
    assert "old_exact" in ids and not invalid.intersection(ids)
    for bad_id in invalid:
        with pytest.raises(api.ApiError, match="posted deposit"):
            api.save_settings(books, {"reports_planned_inflows": [first | {"matched_transaction_id": bad_id}]}, today=TODAY)
    matched, _ = api.save_settings(books, {"reports_planned_inflows": [first | {"matched_transaction_id": "exact"}, second]},
                                   today=TODAY)["reports_planned_inflows"]
    after = reports_page.forecast_inflow_matches(books, {"id": second["id"]}, TODAY)["candidates"]
    assert "exact" not in {r["transaction_id"] for r in after}
    with pytest.raises(api.ApiError, match="already matched"):
        api.save_settings(books, {"reports_planned_inflows": [matched, second | {"matched_transaction_id": "exact"}]}, today=TODAY)
    with pytest.raises(api.ApiError, match="Unmatch"):
        api.save_settings(books, {"reports_planned_inflows": [matched | {"account_id": "acc_sav"}, second]}, today=TODAY)


@pytest.mark.parametrize("invalid", [{"amount": True}, {"amount": "NaN"}, {"amount": "1.111"}, {"amount": -1},
                                    {"amount": "1e99999"}, {"date": "2026-02-30"}, {"account_id": "acc_eur"},
                                    {"label": " "}, {"id": "unknown"}])
def test_bad_planned_inflow_cannot_partially_write_other_settings(books, invalid):
    row = {"label": "Test deposit", "date": "2026-11-20", "amount": "10.00", "account_id": "acc_chk"}
    with pytest.raises(api.ApiError) as exc:
        api.save_settings(books, {"reports_planned_inflows": [row | invalid], "reports_paychecks": {"test": "add"}})
    assert exc.value.field == "reports_planned_inflows"
    assert not reports.paycheck_answers(books)
