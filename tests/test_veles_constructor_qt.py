"""Qt: the Veles DCA and GRID options can be set in the bot constructor.

These tests REQUIRE PySide6.
"""
import os
if os.name != "nt" and not os.environ.get("DISPLAY"):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from bcc.config import condition, group, validate
from bcc.veles_dca import filters, indicator, veles_dca, veles_grid
from bcc.widgets import ConditionRow, GroupEditor, SectionEditor
from bcc.wizard import BotWizard


@pytest.fixture(scope="module")
def app():
    yield QApplication.instance() or QApplication([])


def test_reverse_and_hold_roundtrip_through_the_filter_editor(app):
    spec = filters(indicator("RSI", 30, "cross_up", 5, reverse=True))
    editor = GroupEditor(spec)
    assert editor.hold.isChecked() and editor.rows[0].reverse.isChecked()
    out = editor.value_data()
    assert out["hold"] is True and out["conditions"][0]["reverse"] is True
    editor.hold.setChecked(False)
    editor.rows[0].reverse.setChecked(False)
    out = editor.value_data()
    assert "hold" not in out and "reverse" not in out["conditions"][0]
    assert "reverse" not in ConditionRow(condition()).value_data()


def test_entry_without_conditions_is_a_section_option(app):
    cfg = veles_dca(name="Immediate", pairs="BTC", entry=None)
    section = cfg["sections"][0]
    editor = SectionEditor(section, cfg["settings"], strategy="VELES")
    assert editor.immediate.isChecked()
    editor.immediate.setChecked(False)
    assert editor.value_data()["entry_mode"] == "filters"
    editor.immediate.setChecked(True)
    assert editor.value_data()["entry_mode"] == "immediate"


def test_deal_limits_roundtrip_in_the_wizard(app):
    cfg = veles_dca(name="Multi", pairs=["BTC", "ETH"], stop_after_deals=5,
                    entry=filters(indicator("RSI", 30, "<", 5)))
    wizard = BotWizard(cfg)
    data = wizard.data()
    assert data["deal_limit"] == 5 and data["max_active_deals"] == 1
    enable, number = wizard.deal_limits.controls["deal_limit"][1].controls
    enable.setChecked(False)
    data = wizard.data()
    assert data["deal_limit"] is None
    validate(data)
    wizard.close()


def test_veles_grid_fields_roundtrip_in_the_wizard(app):
    exit_ = filters(indicator("PRICE", 85, "<", 1, period=2))
    cfg = veles_grid(name="Grid", pair="BTC", lower=90, upper=110, orders=4,
                     side="NEUTRAL", exit_signal=exit_, exit_action="continue")
    wizard = BotWizard(cfg)
    g = wizard.data()["grid"]
    assert (g["mode"], g["side"], g["lower"], g["upper"], g["levels"]) == (
        "veles", "NEUTRAL", 90, 110, 4)
    assert g["entry"] is None and g["exit_signal"]["conditions"][0]["value"] == 85
    assert g["exit_action"] == "continue"
    enabled, _ = wizard.grid_filters["entry"]
    enabled.setChecked(True)
    data = wizard.data()
    assert data["grid"]["entry"] == group(condition("RSI", 50, ">", 1))
    validate(data)
    wizard.close()
