"""A chat probe can be forced past the billing gate, but only on request and without buying knowingly."""
from pathlib import Path

import pytest

from admin_ui import model_pricing as mp

APP = (Path(__file__).resolve().parents[1] / "admin_ui" / "app.py").read_text()


@pytest.mark.parametrize("flag", [False, "true", 1, None, "yes"])
def test_only_a_literal_true_forces(flag):
    assert mp.probe_is_forced(False, {"probe": True, "acknowledge_cost": flag}) is False


def test_forced_needs_a_refused_gate_and_the_acknowledgement():
    assert mp.probe_is_forced(False, {"acknowledge_cost": True}) is True
    assert mp.probe_is_forced(True, {"acknowledge_cost": True}) is False      # nothing to force
    assert mp.probe_is_forced(False, {}) is False
    assert mp.probe_is_forced(False, None) is False
    assert mp.probe_is_forced(False, ["acknowledge_cost"]) is False


def test_models_the_price_list_proves_paid_are_skipped():
    cache = [
        {"id": "a:free", "free_info": {"source": "listing_price", "value": True}},
        {"id": "b", "free_info": {"source": "none", "value": None}},
        {"id": "paid", "free_info": {"source": "listing_price", "value": False}},
        {"id": "no-info"},
    ]
    kept, skipped = mp.without_listed_paid(cache)
    assert [m["id"] for m in kept] == ["a:free", "b", "no-info"] and skipped == 1


def test_success_on_a_credit_account_is_no_proof_of_free():
    entry = {"id": "vendor/b", "tags": [], "pricing": None}
    mp.apply_probe(entry, {"ok": True, "status_code": 200, "error_class": "ok"}, "t", free_account=False)
    assert entry["probe_last"]["ok"] is True
    assert "free" not in entry["tags"] and entry["free_info"]["value"] is not True


def test_success_on_a_free_account_still_means_free():
    entry = {"id": "vendor/b", "tags": [], "pricing": None}
    mp.apply_probe(entry, {"ok": True, "status_code": 200, "error_class": "ok"}, "t")
    assert entry["free_info"]["value"] is True and "free" in entry["tags"]


def test_payment_refusal_still_marks_paid_when_forced():
    entry = {"id": "vendor/x:free", "tags": ["free"], "free_auto": True, "pricing": None}
    mp.apply_probe(entry, {"ok": False, "status_code": 402, "error_class": "payment_required"}, "t", free_account=False)
    assert entry["free_info"]["value"] is False and "free" not in entry["tags"]


def test_scan_wiring_only_in_the_manual_path():
    """The scheduled scan must never honour the acknowledgement; the manual scan passes the forced state to the job."""
    scheduled = APP.split("async def _scheduled_scan_connection")[1].split("async def free_models_scan_all")[0]
    assert "acknowledge_cost" not in scheduled and "_probe_forced" not in scheduled and "probe_is_forced" not in scheduled
    manual = APP.split("async def _fm_scan")[1].split("async def _fm_choice")[0]
    assert "probe_is_forced(gate[\"allowed\"], body)" in manual
    assert 'fresh["_probe_forced"] = True' in manual and "without_listed_paid" in manual
    assert "not gate[\"allowed\"] and not forced" in manual       # still blocked without the acknowledgement
    assert "free_account=not forced" in APP
