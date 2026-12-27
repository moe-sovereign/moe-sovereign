"""Free-model detection from provider price lists: no chat call, evidence only."""
import asyncio

import pytest

from admin_ui import endpoint_monitor, model_pricing as mp

# Shapes recorded from the providers' public model lists (reduced to the relevant keys).
OR_FREE = {"id": "vendor/model:free", "pricing": {"prompt": "0", "completion": "0"}}
OR_PAID = {"id": "vendor/model", "pricing": {"prompt": "0.0000003", "completion": "0.0000012", "input_cache_read": "0.00000006"}}
OR_PER_REQUEST = {"id": "google/lyria", "pricing": {"prompt": "0", "completion": "0", "request": "0.1"}}
OR_ROUTER_FREE = {"id": "openrouter/free", "pricing": {"prompt": "0", "completion": "0"}}
DI_PAID = {"id": "Qwen/Qwen3", "metadata": {"pricing": {"input_tokens": 0.09, "output_tokens": 0.55}}}
DI_SECONDS = {"id": "openai/whisper", "metadata": {"pricing": {"input_seconds": 3.3e-06}}}
DI_IMAGE = {"id": "Bria/fibo", "metadata": {"pricing": {"per_image_unit": 0.04}}}
HF = {"id": "org/model", "providers": [
    {"provider": "a", "status": "live", "is_free": False, "pricing": {"input": 0.3, "output": 1.2}},
    {"provider": "b", "status": "live", "is_free": True, "pricing": {"input": 0.5, "output": 2.0}},
    {"provider": "c", "status": "offline", "is_free": True, "pricing": {"input": 0.0, "output": 0.0}}]}
NONE_LISTING = {"id": "plain-model", "object": "model", "owned_by": "x"}


def free_of(raw, tags=()):
    return mp.classify_free(raw["id"], mp.extract_pricing(raw), tags)


def test_openrouter_prices_are_normalised_per_million_tokens():
    price = mp.extract_pricing(OR_PAID)
    assert price["input"] == pytest.approx(0.3) and price["output"] == pytest.approx(1.2)
    assert price["unit"] == "usd_per_1m_tokens" and price["other_nonzero"] is True   # a cache price above 0 counts as "other price" (conservative)
    assert mp.extract_pricing(OR_FREE)["input"] == 0 and mp.extract_pricing(OR_FREE)["other_nonzero"] is False


def test_zero_token_price_with_another_price_is_not_free():
    info = free_of(OR_PER_REQUEST)
    assert info["value"] is False and info["confidence"] == "high"
    assert free_of(OR_FREE) == {"value": True, "confidence": "high", "source": "listing_price"}
    assert free_of(OR_ROUTER_FREE)["value"] is True


def test_deepinfra_prices_and_non_token_units():
    assert free_of(DI_PAID)["value"] is False
    assert mp.extract_pricing(DI_PAID)["input"] == 0.09
    # priced per second or per image: paid, never "free because the token price is missing"
    assert free_of(DI_SECONDS)["value"] is False and free_of(DI_IMAGE)["value"] is False


def test_huggingface_router_uses_cheapest_live_provider_and_is_free_flag():
    price = mp.extract_pricing(HF)
    assert price["input"] == 0 and price["output"] == 0 and price["provider"] == "b"
    assert free_of(HF)["value"] is True
    paid = {"id": "x", "providers": [{"provider": "a", "status": "live", "pricing": {"input": 1, "output": 2}}]}
    assert free_of(paid)["value"] is False
    assert mp.extract_pricing({"id": "x", "providers": [{"status": "offline", "pricing": {"input": 0, "output": 0}}]}) is None


def test_listing_without_prices_stays_unknown_unless_name_or_tag_says_free():
    assert mp.extract_pricing(NONE_LISTING) is None and mp.extract_pricing("junk") is None
    assert free_of(NONE_LISTING) == {"value": None, "confidence": None, "source": "none"}
    by_name = mp.classify_free("model:free", None)
    assert (by_name["value"], by_name["confidence"], by_name["source"]) == (True, "medium", "model_id")
    assert mp.classify_free("model-free@x", None)["value"] is True
    by_tag = mp.classify_free("model", None, ["Free"])
    assert (by_tag["value"], by_tag["confidence"], by_tag["source"]) == (True, "medium", "tag")


def test_price_beats_name_and_tag_and_reports_the_conflict():
    info = mp.classify_free("m:free", mp.extract_pricing(OR_PER_REQUEST))
    assert info["value"] is False and info["confidence"] == "high" and "id" in info["conflict"]
    assert "tag" in mp.classify_free("m", mp.extract_pricing(OR_PAID), ["free"])["conflict"]


def test_tag_is_added_on_high_confidence_only():
    high_free = {"value": True, "confidence": "high"}
    assert mp.apply_free_tag(["code"], high_free) == (["code", "free"], True)
    assert mp.apply_free_tag(["code"], {"value": True, "confidence": "medium"}) == (["code"], False)
    assert mp.apply_free_tag(["code"], {"value": None, "confidence": None}) == (["code"], False)


def test_auto_added_tag_is_withdrawn_but_a_users_tag_stays():
    paid = {"value": False, "confidence": "high"}
    assert mp.apply_free_tag(["free", "code"], paid, auto_added=True) == (["code"], False)   # became paid
    assert mp.apply_free_tag(["free"], paid, auto_added=False) == (["free"], False)          # user's own tag stays


def test_a_manual_choice_locks_the_verdict():
    free = {"value": True, "confidence": "high"}
    paid = {"value": False, "confidence": "high"}
    assert mp.user_disagrees([], free) is True and mp.user_disagrees(["free"], free) is False
    assert mp.user_disagrees(["free"], paid) is True and mp.user_disagrees([], paid) is False
    assert mp.user_disagrees(["free"], {"value": True, "confidence": "medium"}) is False
    assert mp.user_disagrees(["free"], None) is False
    assert mp.apply_free_tag([], free, locked=True, auto_added=True) == ([], False)          # removed by the user: stays removed
    assert mp.apply_free_tag(["free"], paid, locked=True, auto_added=True) == (["free"], True)


def test_chat_probe_skips_models_the_listing_prices_as_paid():
    paid = {"value": False, "confidence": "high", "source": "listing_price"}
    cache = [
        {"id": "a:free", "tags": ["free"], "free_info": {"value": True, "confidence": "high"}},
        {"id": "b:free", "tags": [], "free_info": paid},                              # only the id says free, price says paid
        {"id": "c", "tags": ["free"], "free_info": paid},                             # the user tagged it: free tier, stays
        {"id": "d", "tags": ["free"]},                                                # no evidence: as before
        {"id": "e", "tags": []},
    ]
    free, skipped = endpoint_monitor.select_free_models(cache)
    assert free == ["a:free", "c", "d"] and skipped == []   # b:free is not probed
