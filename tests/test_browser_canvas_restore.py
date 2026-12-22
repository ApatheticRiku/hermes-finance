"""A chart comes back whole after the browser threw its canvas away (its GPU process restarted), in headless Chrome.

Nightly 49440839326 failed the layout gate's doughnut check once ("a notch at 12 o'clock"): its screenshot shows the ring
at half size in the canvas's top left corner and every sampled pixel empty. Killing Chrome's GPU process
(Browser.crashGpuProcess) on the same page gives the same picture. The browser hands such a canvas back empty and with its
drawing state reset, the 2x scale Chart.js set once included, and fires `contextrestored`; Chart.js doesn't listen.

The test makes that state itself (reset() does to a 2d context what the spec has the browser do before the event), so it
doesn't depend on whether a machine draws its canvases on a GPU. Synthetic demo data on a throwaway loopback server.
"""

from __future__ import annotations

import time
from datetime import date

import pytest

import demo_data
from cdp import Chrome, Server, find_chrome
from hermes_finance import db

pytestmark = pytest.mark.skipif(find_chrome() is None, reason="Chrome is not installed")
TODAY = date(2026, 10, 20)

CHARTS = "[...document.querySelectorAll('#page canvas')].filter((c) => Chart.getChart(c) && c.width > 0)"
READ = f"{CHARTS}.map((c) => ({{type: Chart.getChart(c).config.type, scale: c.getContext('2d').getTransform().a, image: c.toDataURL()}}))"
LOSE = f"{CHARTS}.map((c) => {{ c.getContext('2d').reset(); return c.toDataURL(); }})"
RESTORE = f"{CHARTS}.map((c) => c.dispatchEvent(new Event('contextrestored'))).length"


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    path = tmp_path_factory.mktemp("canvasrestore") / "finance.db"
    conn = db.connect(path)
    demo_data.build(conn, today=TODAY)
    demo_data.extras(conn, today=TODAY)
    conn.close()
    srv = Server(path, today=TODAY)
    yield srv
    srv.close()


def test_a_chart_whose_canvas_the_browser_reset_is_drawn_again_as_it_was(site):
    with Chrome() as b:
        b.pin_clock(TODAY)
        b.size(390, 844)
        b.goto(f"{site.url}/?t={time.time():.3f}#/investments")
        b.settled()
        assert b.until(f"{CHARTS}.length > 0 && {CHARTS}.every((c) => !Chart.animator.has(Chart.getChart(c))) && 1") == 1
        before = b.js(READ)
        assert "doughnut" in [c["type"] for c in before] and {c["scale"] for c in before} == {2}, before
        blank = b.js(LOSE)
        assert all(now != c["image"] for now, c in zip(blank, before, strict=True))   # the plant: every canvas is empty
        assert b.js(RESTORE) == len(before)
        after = b.js(READ)
        assert [(c["type"], c["scale"]) for c in after] == [(c["type"], c["scale"]) for c in before]   # was 1: half size
        assert [c["type"] for c, was in zip(after, before, strict=True) if c["image"] != was["image"]] == []
        assert b.problems() == []
