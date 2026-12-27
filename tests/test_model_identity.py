import pytest

from services import model_identity as mi

fp = mi.fingerprint


def same(x, y, ctx_x=None, ctx_y=None):
    return mi.same_model(fp(x, context=ctx_x), fp(y, context=ctx_y))


@pytest.mark.parametrize("a,b", [
    ("meta-llama/Llama-3.3-70B-Instruct", "llama-3.3-70b-instruct"),
    ("meta-llama/Llama-3.3-70B-Instruct", "llama3.3:70b"),
    ("meta/llama-3.3-70b-instruct@nvidia", "meta-llama/Llama-3.3-70B-Instruct-Turbo@deepinfra"),
    ("gpt-oss-120b", "gpt-oss:120b"),
    ("openai/gpt-oss-120b:free", "gpt-oss-120b@cerebras"),
    ("Qwen/Qwen3-30B-A3B-Instruct-2507", "qwen3-30b-a3b-instruct-2507"),
    ("google/gemma-3-12b-it", "gemma3:12b"),
    ("nvidia/nemotron-3.5-lightning-30b-a3b", "nemotron-3.5-lightning-30b-a3b:free"),
    ("deepseek-ai/DeepSeek-V3.1", "deepseek-v3.1"),
    ("qwen/qwen3-32b", "Qwen/Qwen3-32B-FP8"),
])
def test_same_model_across_spellings(a, b):
    assert same(a, b), (fp(a), fp(b))


@pytest.mark.parametrize("a,b,why", [
    ("llama-3.3-70b-instruct", "llama-3.1-70b-instruct", "version"),
    ("llama-3.3-70b-instruct", "llama-3.3-8b-instruct", "size"),
    ("qwen3-30b-a3b", "qwen3-30b", "moe active parameters"),
    ("qwen3-30b-a3b", "qwen3-32b", "size"),
    ("qwen3-30b-a3b", "qwen3-30b-a3b-vl", "edition"),
    ("qwen3-coder-30b-a3b", "qwen3-30b-a3b", "edition"),
    ("llama-3.3-70b-base", "llama-3.3-70b-instruct", "base vs instruct"),
    ("Qwen3-235B-A22B", "Qwen3-235B-A22B-Instruct-2507", "different release"),
    ("qwen3-235b-a22b-instruct-2507", "qwen3-235b-a22b-instruct-2411", "revision"),
    ("nemotron-3.5-lightning-30b-a3b", "nemotron-3.5-super-30b-a3b", "edition"),
    ("gemma-3-12b-it", "llama-3.3-12b-instruct", "family"),
    ("glm-5.3-flash", "glm-5.3", "edition"),
])
def test_different_models_stay_apart(a, b, why):
    assert not same(a, b), why


def test_architecture_and_size_are_parsed():
    f = fp("nvidia/nemotron-3.5-lightning-30b-a3b")
    assert (f.family, f.version, f.size_b, f.active_b) == ("nemotron", "3.5", 30.0, 3.0)
    assert f.edition == frozenset({"lightning"})
    g = fp("Qwen/Qwen3-235B-A22B-Instruct-2507")
    assert (g.family, g.version, g.size_b, g.active_b, g.instruct, g.revision) == ("qwen", "3", 235.0, 22.0, True, "2507")
    assert fp("gpt-oss:120b").size_b == 120.0 and fp("gpt-oss:120b").family == "gpt-oss"


def test_metadata_fills_gaps_but_name_wins():
    meta = {"family": "llama", "parameter_size_b": 70}
    f = fp("mystery-chat", meta=meta)
    assert f.family == "llama" and f.size_b == 70
    assert fp("llama-3.3-8b", meta={"family": "qwen", "parameter_size_b": 70}).size_b == 8.0


def test_unknown_size_never_matches():
    assert not same("llama-3.3-instruct", "llama-3.3-70b-instruct")


def test_context_window_ranks_but_does_not_decide():
    a = mi.match(fp("llama-3.3-70b-instruct", context=131072), fp("llama3.3:70b", context=131072))
    b = mi.match(fp("llama-3.3-70b-instruct", context=131072), fp("llama3.3:70b", context=8192))
    assert a and b and a["score"] > b["score"]          # a provider's smaller window is still the same model
    assert not same("llama-3.3-70b-instruct", "llama-3.3-8b-instruct", ctx_x=131072, ctx_y=131072)


def test_group_key_groups_spellings():
    assert mi.group_key(fp("meta-llama/Llama-3.3-70B-Instruct")) == mi.group_key(fp("llama3.3:70b"))
    assert mi.group_key(fp("llama-3.3-70b")) != mi.group_key(fp("llama-3.3-8b"))


def test_size_unknown_on_both_sides_still_needs_a_name_match():
    assert same("deepseek-ai/DeepSeek-V3.1", "deepseek-v3.1")
    assert not same("deepseek-v3.1", "deepseek-v3.2")
    assert not same("deepseek-v3.1", "deepseek-v3.1-70b")          # one side states a size, the other not


def test_version_after_edition_word_and_mmdd_revision():
    assert same("anthropic/claude-opus-4.5", "claude-opus-4-5")
    assert not same("anthropic/claude-opus-4.5", "anthropic/claude-opus-4.1")
    assert not same("deepseek-ai/DeepSeek-V4.1-Flash-1017", "deepseek-ai/DeepSeek-V4.1-Flash-1214")
    assert same("deepseek-ai/DeepSeek-V4.1-Flash-1017@a", "deepseek-v4.1-flash-1017@b")
