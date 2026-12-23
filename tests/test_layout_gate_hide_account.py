"""The layout gate's own checks on #47's screens, over real hidden accounts (hidden_bank.py) and a real SimpleFIN duplicate:
Settings' "Accounts in totals", its sheet, the "accounts left out" sheet and the filter drawer's Account list."""

from __future__ import annotations

import shutil
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import audit_layout   # noqa: E402

import hidden_bank as hb
from cdp import Server, find_chrome
from factory import acct
from hermes_finance import db, visibility

STATES = {"settings-hidden", "settings-account", "left-out", "tx-filter-accounts"}


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    folder = tmp_path_factory.mktemp("hidelayout")
    path = folder / "site" / "finance.db"
    path.parent.mkdir()
    shutil.copy(hb.pair_of_databases(folder, date.today())[1], path)
    conn = db.connect(path)
    acct(conn, "simplefin:CON-1:ACT-1", hb.ITEM, "Zqx Operating copy", current=48111.11, mask="9901")
    visibility.save_duplicates(conn, ["simplefin:CON-1:ACT-1"], [{"simplefin": "simplefin:CON-1:ACT-1", "plaid": hb.CHECKING,
        "simplefin_name": "Zqx Operating copy", "plaid_name": "Zqx Operating", "mask": "9901", "picked": "plaid"}])
    visibility.change(conn, hide=[hb.CARD, hb.SHARED, "manual:90"])
    conn.close()
    srv = Server(path)
    yield srv
    srv.close()


def test_the_states_are_planned_at_every_width_in_both_themes():
    plan = {(w, t, n) for w, t, n, *_ in audit_layout.plan("full", audit_layout.WIDTHS, STATES)}
    assert plan == {(w, t, n) for w in audit_layout.WIDTHS for t in audit_layout.THEMES for n in STATES}


@pytest.mark.skipif(find_chrome() is None, reason="Chrome is not installed")
def test_the_screens_pass_every_layout_check(site, tmp_path):
    lines = []
    rep = audit_layout.audit(site.url, tmp_path / "shots", "hidden", audit_layout.WIDTHS, log=lines.append,
                             states=STATES, self_test=False, workers=2)
    assert not [ln for ln in lines if ln.startswith("SKIP")], [ln for ln in lines if ln.startswith("SKIP")]
    assert rep["fail"] == 0, "\n".join(ln for ln in lines if ln.startswith(("FAIL", "  ")))
    runs = sum(len(v) for v in rep["widths"].values())
    assert runs == len(audit_layout.WIDTHS) * len(audit_layout.THEMES) * len(STATES)
