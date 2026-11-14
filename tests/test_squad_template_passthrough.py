from services.squad.template import (
    SQUAD_DEFAULT_CTX,
    resolve_squad_config,
    squad_state_fields,
)

URLS = {
    "w1": "http://192.168.155.222:11435/v1",
    "w2": "http://192.168.155.222:11436/v1",
    "cloud": "https://api.openai.com/v1",
}


def test_valid_pool_enables_squad():
    cfg = resolve_squad_config(
        {"squad_mode": True, "squad_pool": ["w1", "w2"], "squad_kb": True}, URLS
    )
    assert cfg["squad_mode"] is True
    assert cfg["squad_pool"] == ["w1", "w2"]
    assert cfg["squad_max_workers"] == 2
    assert cfg["squad_kb"] is True
    assert cfg["squad_ctx"] == SQUAD_DEFAULT_CTX == 180224


def test_unknown_endpoint_disables_squad():
    cfg = resolve_squad_config({"squad_mode": True, "squad_pool": ["w1", "ghost"]}, URLS)
    assert cfg["squad_mode"] is False
    assert cfg["squad_pool"] == []


def test_non_local_endpoint_disables_squad():
    """local_only proof: a cloud endpoint in the pool must never be accepted."""
    cfg = resolve_squad_config({"squad_mode": True, "squad_pool": ["w1", "cloud"]}, URLS)
    assert cfg["squad_mode"] is False


def test_empty_pool_disables_squad():
    assert resolve_squad_config({"squad_mode": True, "squad_pool": []}, URLS)["squad_mode"] is False


def test_missing_or_false_flag_is_disabled():
    assert resolve_squad_config({}, URLS)["squad_mode"] is False
    assert resolve_squad_config(None, URLS)["squad_mode"] is False
    assert resolve_squad_config({"squad_mode": False, "squad_pool": ["w1"]}, URLS)["squad_mode"] is False


def test_max_workers_is_capped_by_pool_and_ctx_override():
    cfg = resolve_squad_config(
        {"squad_mode": True, "squad_pool": ["w1", "w2"], "squad_max_workers": 9, "squad_ctx": 131072},
        URLS,
    )
    assert cfg["squad_max_workers"] == 2
    assert cfg["squad_ctx"] == 131072
    cfg = resolve_squad_config(
        {"squad_mode": True, "squad_pool": ["w1", "w2"], "squad_max_workers": 1, "squad_ctx": -5},
        URLS,
    )
    assert cfg["squad_max_workers"] == 1
    assert cfg["squad_ctx"] == SQUAD_DEFAULT_CTX


def test_state_fields_passthrough_and_defaults():
    assert squad_state_fields(None)["squad_mode"] is False
    fields = squad_state_fields({"squad_mode": True, "squad_pool": ["w1"], "other": 1})
    assert fields["squad_mode"] is True
    assert "other" not in fields
