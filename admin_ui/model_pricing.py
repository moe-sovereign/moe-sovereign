"""Prices and free-model detection from the model lists of API providers.

Everything here works on data the providers already return from ``GET /models``: no chat call, no token, no cost.
A model counts as free only on evidence:

* ``high``   the listing carries the prices and every one of them is 0 (free) or one of them is above 0 (not free);
* ``medium`` no prices in the listing, but the model id ends with ``:free`` / ``-free`` or the user tagged it;
* nothing    otherwise: the model stays *unknown*, it is never guessed.

A token price of 0 alone is not enough: a model priced per request, per second of audio or per image can have a token
price of 0 and still cost money (``request: 0.1`` at OpenRouter, ``input_seconds`` at DeepInfra).
"""
from __future__ import annotations

from typing import Any, Optional

PER_MILLION = 1_000_000.0
FREE_ID_SUFFIXES = (":free", "-free")
_IGNORED_KEYS = {"overrides"}


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _other_nonzero(prices: dict, token_keys: tuple) -> bool:
    """True when a price other than the two token prices is above 0 (per request, second, image, cache ...)."""
    for key, value in prices.items():
        if key in token_keys or key in _IGNORED_KEYS:
            continue
        number = _num(value)
        if number is not None and number > 0:
            return True
    return False


def _price(inp: Optional[float], out: Optional[float], other: bool, basis: str, **extra) -> Optional[dict]:
    if inp is None and out is None and not other:
        return None
    result = {"input": inp, "output": out, "other_nonzero": other, "unit": "usd_per_1m_tokens", "basis": basis}
    result.update(extra)
    return result


def extract_pricing(raw: Any) -> Optional[dict]:
    """Normalised prices (USD per 1M tokens) from one entry of a provider's model list, or None without prices."""
    if not isinstance(raw, dict):
        return None
    # OpenRouter style: pricing.prompt / completion as strings, USD per token.
    pricing = raw.get("pricing")
    if isinstance(pricing, dict) and ("prompt" in pricing or "completion" in pricing):
        inp, out = _num(pricing.get("prompt")), _num(pricing.get("completion"))
        return _price(None if inp is None else inp * PER_MILLION, None if out is None else out * PER_MILLION,
                      _other_nonzero(pricing, ("prompt", "completion")), "listing:openrouter")
    # DeepInfra style: metadata.pricing.input_tokens / output_tokens, already USD per 1M tokens.
    meta = raw.get("metadata")
    meta_pricing = meta.get("pricing") if isinstance(meta, dict) else None
    if isinstance(meta_pricing, dict):
        return _price(_num(meta_pricing.get("input_tokens")), _num(meta_pricing.get("output_tokens")),
                      _other_nonzero(meta_pricing, ("input_tokens", "output_tokens")), "listing:metadata")
    # Hugging Face router style: providers[].pricing.input / output (USD per 1M) and is_free; cheapest live provider.
    providers = raw.get("providers")
    if isinstance(providers, list):
        best = None
        for provider in providers:
            if not isinstance(provider, dict) or provider.get("status") not in (None, "live"):
                continue
            prices = provider.get("pricing")
            if not isinstance(prices, dict):
                continue
            inp, out = _num(prices.get("input")), _num(prices.get("output"))
            if inp is None or out is None:
                continue
            if provider.get("is_free") is True:
                inp = out = 0.0
            candidate = (inp + out, inp, out, _other_nonzero(prices, ("input", "output")), provider.get("provider"))
            if best is None or candidate[0] < best[0]:
                best = candidate
        if best:
            return _price(best[1], best[2], best[3], "listing:providers", provider=best[4])
    return None


PAYMENT_CLASS = "payment_required"
BILLING_MODES = ("unknown", "free_account", "prepaid", "postpaid")


def conclusive_probe(probe) -> bool:
    """A probe tells something about cost only if it succeeded or was refused for payment."""
    return isinstance(probe, dict) and (probe.get("ok") is True or probe.get("error_class") == PAYMENT_CLASS)


def classify_free(model_id: str, pricing: Optional[dict], tags=(), probe: Optional[dict] = None,
                  free_account: bool = False) -> dict:
    """{value: True | False | None, confidence: high | medium | None, source, conflict?}; ``None`` means unknown.

    A successful chat probe counts only on an account declared as ``free_account`` (no credit, so the call cannot have
    cost anything) and means free. A refusal for payment proves "paid" on any account, since a refused call costs
    nothing. The probe beats the price list because a free tier does not appear there.
    """
    if conclusive_probe(probe) and (free_account or probe.get("ok") is not True):
        if probe.get("ok") is True:
            info = {"value": True, "confidence": "high", "source": "probe"}
            listed = classify_free(model_id, pricing, ())
            if listed.get("value") is False and listed.get("source") == "listing_price":
                info["note"] = "usable on a free account although the list shows a price"
            return info
        return {"value": False, "confidence": "high", "source": "probe"}
    base = (model_id or "").rsplit("@", 1)[0].lower()
    name_hint = base.endswith(FREE_ID_SUFFIXES)
    tag_hint = "free" in {str(t).lower() for t in tags or []}
    if pricing:
        if pricing.get("other_nonzero"):
            verdict: Optional[bool] = False
        elif pricing.get("input") is not None and pricing.get("output") is not None:
            verdict = pricing["input"] == 0 and pricing["output"] == 0
        else:
            verdict = None
        if verdict is not None:
            info = {"value": verdict, "confidence": "high", "source": "listing_price"}
            if verdict is False and (name_hint or tag_hint):
                info["conflict"] = ("id" if name_hint else "tag") + " says free, listing price says paid"
            return info
    if name_hint:
        return {"value": True, "confidence": "medium", "source": "model_id"}
    if tag_hint:
        return {"value": True, "confidence": "medium", "source": "tag"}
    return {"value": None, "confidence": None, "source": "none"}


def apply_free_tag(tags: list, info: dict, locked: bool = False, auto_added: bool = False,
                   manual: bool = False) -> tuple:
    """(tags, auto_added) after the automatic verdict.

    ``free`` is added on a high-confidence "free" verdict and withdrawn on a high-confidence "paid" verdict only if
    this code added it earlier (``auto_added``): a tag the user set stays and is reported as a conflict instead.
    A manual choice against the verdict (``locked``) is never touched, nor is any tag the user set (``manual``).
    A verdict from a probe also withdraws a tag that came from model metadata or the id, because the provider's own
    answer beats a guess.
    """
    result = list(dict.fromkeys(tags or []))
    has = "free" in result
    if locked or manual or info.get("confidence") != "high" or info.get("value") is None:
        return result, auto_added and has
    if info["value"] and not has:
        result.append("free")
        return result, True
    if not info["value"] and has and (auto_added or info.get("source") == "probe"):
        result.remove("free")
        return result, False
    return result, auto_added and has


def user_disagrees(tags: list, info: Optional[dict]) -> bool:
    """True when the tags set by a user contradict a high-confidence automatic verdict (the choice is then kept)."""
    if not info or info.get("confidence") != "high" or info.get("value") is None:
        return False
    return ("free" in (tags or [])) != bool(info["value"])


def apply_probe(entry: dict, result: dict, now: str, free_account: bool = True) -> None:
    """Store one chat-probe result in a models_cache entry and update verdict and tag.

    ``free_account=False`` (a probe forced on an account with credit) stores the result, but a success proves nothing
    about the price there: only a refusal for payment changes the verdict."""
    last = {"ok": bool(result.get("ok")), "status_code": result.get("status_code"),
            "error_class": result.get("error_class"), "checked_at": now}
    entry["probe_last"] = last
    if conclusive_probe(last):          # a timeout or a 429 must not wipe an earlier conclusive result
        entry["probe"] = last
    info = classify_free(entry.get("id", ""), entry.get("pricing"), entry.get("tags") or [],
                         entry.get("probe"), free_account)
    info["checked_at"] = now
    entry["free_info"] = info
    entry["tags"], entry["free_auto"] = apply_free_tag(entry.get("tags") or [], info,
                                                      bool(entry.get("free_locked")), bool(entry.get("free_auto")),
                                                      bool(entry.get("free_manual")))


def probe_is_forced(gate_allowed: bool, body) -> bool:
    """Did the owner force a chat probe the billing gate refused? Only a literal ``true`` in ``acknowledge_cost`` counts."""
    return (not gate_allowed) and isinstance(body, dict) and body.get("acknowledge_cost") is True


def without_listed_paid(cache: list) -> tuple:
    """(models, skipped): a forced probe must not knowingly buy tokens, so models the price list proves paid stay out."""
    def listed_paid(m) -> bool:
        info = (m.get("free_info") or {}) if isinstance(m, dict) else {}
        return info.get("source") == "listing_price" and info.get("value") is False
    kept = [m for m in cache if not listed_paid(m)]
    return kept, len(cache) - len(kept)


CHOICES = ("free", "not_free", "auto")


def apply_choice(entry: dict, action: str) -> None:
    """The user's decision for one model: ``free``, ``not_free`` or ``auto`` (follow the evidence again)."""
    if action not in CHOICES:
        raise ValueError(f"unknown action {action!r}")
    tags = [t for t in (entry.get("tags") or []) if t != "free"]
    info = entry.get("free_info") or {}
    entry["free_manual"] = action != "auto"
    if action == "free":
        tags.append("free")
        entry["free_auto"] = False
        entry["free_locked"] = user_disagrees(tags, info)
    elif action == "not_free":
        entry["free_auto"] = False
        entry["free_locked"] = user_disagrees(tags, info)
    else:
        entry["free_locked"] = False
        entry["free_auto"] = info.get("value") is True
        if info.get("value") is True:
            tags.append("free")
    entry["tags"] = tags


def row_view(entry: dict) -> dict:
    """One model of a connection as the free-model screens show it."""
    info = entry.get("free_info") if isinstance(entry.get("free_info"), dict) else {}
    price = entry.get("pricing") if isinstance(entry.get("pricing"), dict) else {}
    probe = entry.get("probe_last") or entry.get("probe")
    note = info.get("conflict") or info.get("note")
    if not note and "free" in (entry.get("tags") or []) and isinstance(probe, dict) and probe.get("error_class") == "not_found":
        note = "flagged free, but the chat probe found no such model on this account"
    return {
        "id": entry.get("id", ""),
        "free": "free" in (entry.get("tags") or []),
        "tags": list(entry.get("tags") or []),
        "verdict": info.get("value"),
        "confidence": info.get("confidence"),
        "source": info.get("source"),
        "conflict": note,
        "checked_at": info.get("checked_at"),
        "price_input": price.get("input"),
        "price_output": price.get("output"),
        "locked": bool(entry.get("free_locked")),
        "auto": bool(entry.get("free_auto")),
        "probe": ({"ok": probe.get("ok"), "error_class": probe.get("error_class"),
                   "checked_at": probe.get("checked_at")} if isinstance(probe, dict) else None),
        "context_window": entry.get("context_window"),
    }
