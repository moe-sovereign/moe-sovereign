import importlib.util
import pathlib
import sys
import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load(monkeypatch, **env):
    for key in (
        "MOE_BENCHMARK_TEMPLATE_SQUAD_N04RTX",
        "MOE_BENCHMARK_TEMPLATE_SQUAD_N02M60",
        "MOE_BENCHMARK_TEMPLATE_SQUAD_N11M10",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location(
        "run_scientific_benchmark_squad_test", ROOT / "benchmarks" / "run_scientific_benchmark.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_squad_order_has_native_references_around_the_squad_arms(monkeypatch):
    bench = _load(monkeypatch)
    names = [name for name, _ in bench._build_conditions("squad")]
    assert names == ["native_small_baseline", "squad_lead_n04rtx", "native_baseline"]


def test_all_three_leads_are_enabled_by_environment(monkeypatch):
    bench = _load(
        monkeypatch,
        MOE_BENCHMARK_TEMPLATE_SQUAD_N02M60="Squad 9b - Leitung 35b N02-M60-01",
        MOE_BENCHMARK_TEMPLATE_SQUAD_N11M10="Squad 9b - Leitung 35b N11-M10",
    )
    names = [name for name, _ in bench._build_conditions("squad")]
    assert names == [
        "native_small_baseline", "squad_lead_n04rtx", "squad_lead_n02m60",
        "squad_lead_n11m10", "native_baseline",
    ]


def test_native_conditions_carry_their_own_model(monkeypatch):
    bench = _load(monkeypatch)
    conditions = dict(bench._build_conditions("squad"))
    assert conditions["native_small_baseline"] == bench.NATIVE_MODEL_SMALL
    assert conditions["native_baseline"] == bench.NATIVE_MODEL
    assert set(bench.NATIVE_CONDITIONS) == {"native_baseline", "native_small_baseline"}


def test_default_family_order_is_unchanged(monkeypatch):
    bench = _load(monkeypatch)
    names = [name for name, _ in bench._build_conditions("family")]
    assert names[0] == "native_baseline"
    assert "native_small_baseline" not in names
    assert not any(n.startswith("squad_") for n in names)


@pytest.mark.asyncio
async def test_native_query_keeps_an_explicit_node(monkeypatch):
    bench = _load(monkeypatch)
    seen = []

    async def fake(client, model, messages, **kw):
        seen.append(model)
        return {}

    monkeypatch.setattr(bench, "query_moe_orchestrator", fake)
    await bench.query_native_ollama(None, "qwen3.5:9b@N02-M60-02", [])
    await bench.query_native_ollama(None, "qwen3.6:35b", [])
    assert seen == ["qwen3.5:9b@N02-M60-02", f"qwen3.6:35b@{bench.JUDGE_NODE}"]
