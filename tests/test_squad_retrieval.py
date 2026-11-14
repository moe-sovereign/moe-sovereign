import asyncio
import time

import pytest

import state as runtime_state
from services.squad.contracts import SquadTaskSpec
from services.squad.retrieval import fetch_task_context, make_context_fetcher, number_context


def _spec(kb_query: str = "entropy") -> SquadTaskSpec:
    return SquadTaskSpec(id="a", task="explain entropy", kb_query=kb_query, acceptance=["c"])


class FakeManager:
    def __init__(self, text: str = "", delay: float = 0.0, fail: bool = False):
        self.text, self.delay, self.fail = text, delay, fail
        self.calls: list[dict] = []

    async def query_context(self, query, categories=None, max_hops=2, tenant_ids=None):
        self.calls.append({"query": query, "categories": categories, "tenant_ids": tenant_ids})
        if self.fail:
            raise RuntimeError("neo4j down")
        if self.delay:
            await asyncio.sleep(self.delay)
        return self.text


def test_numbering_skips_blank_lines_and_assigns_ids():
    text, ids = number_context("Entity: A\n\n  \nEntity: B", 1000)
    assert text == "[K1] Entity: A\n[K2] Entity: B"
    assert ids == ["K1", "K2"]


def test_numbering_is_cut_at_max_chars():
    raw = "\n".join(f"fact number {i}" for i in range(100))
    text, ids = number_context(raw, 120)
    assert len(text) <= 120
    assert 0 < len(ids) < 100
    assert text.count("[K") == len(ids)


@pytest.mark.asyncio
async def test_tenant_ids_are_passed_exactly_and_never_invented(monkeypatch):
    manager = FakeManager("Entity: Entropy (concept) confidence=0.9")
    monkeypatch.setattr(runtime_state, "graph_manager", manager, raising=False)
    text, ids = await fetch_task_context(_spec(), {"tenant_ids": ["user:42"]}, 1000)
    assert manager.calls[0]["tenant_ids"] == ["user:42"]
    assert manager.calls[0]["query"] == "entropy"
    assert ids == ["K1"]
    assert text.startswith("[K1] Entity: Entropy")

    manager.calls.clear()
    await fetch_task_context(_spec(), {}, 1000)
    assert manager.calls[0]["tenant_ids"] is None


@pytest.mark.asyncio
async def test_no_graph_manager_returns_empty(monkeypatch):
    monkeypatch.setattr(runtime_state, "graph_manager", None, raising=False)
    assert await fetch_task_context(_spec(), {}, 1000) == ("", [])


@pytest.mark.asyncio
async def test_failure_degrades_to_empty(monkeypatch):
    monkeypatch.setattr(runtime_state, "graph_manager", FakeManager(fail=True), raising=False)
    assert await fetch_task_context(_spec(), {}, 1000) == ("", [])


@pytest.mark.asyncio
async def test_deadline_timeout_degrades_to_empty(monkeypatch):
    monkeypatch.setattr(runtime_state, "graph_manager", FakeManager("x", delay=5.0), raising=False)
    state_ = {"request_deadline_monotonic": time.monotonic() + 0.3}
    started = time.monotonic()
    assert await fetch_task_context(_spec(), state_, 1000) == ("", [])
    assert time.monotonic() - started < 2.0


@pytest.mark.asyncio
async def test_fetcher_factory_uses_configured_limit(monkeypatch):
    raw = "\n".join(f"fact number {i}" for i in range(50))
    monkeypatch.setattr(runtime_state, "graph_manager", FakeManager(raw), raising=False)
    fetch = make_context_fetcher(max_chars=100)
    text, ids = await fetch(_spec(), {})
    assert len(text) <= 100
    assert ids


def test_entity_names_are_searched_in_groups_instead_of_the_leading_sentence():
    from services.squad.retrieval import query_variants

    spec = SquadTaskSpec(
        id="a", acceptance=["c"], kb_query="",
        task="Recherchiere die Intervalle für den Kessel-Rotor KR-12, den Dichtring Orsted-D4 und die Lagerschale Brenner-L2.",
    )
    assert query_variants(spec) == ["Kessel-Rotor KR-12 Orsted-D4", "Brenner-L2"]
    assert query_variants(_spec("entropy")) == ["entropy"]


@pytest.mark.asyncio
async def test_each_group_is_queried_and_duplicate_lines_are_merged(monkeypatch):
    manager = FakeManager(text="Entity: A\nEntity: B")
    monkeypatch.setattr(runtime_state, "graph_manager", manager, raising=False)
    spec = SquadTaskSpec(id="a", acceptance=["c"], task="Prüfe Kessel-Rotor, Orsted-D4, Brenner-L2 und Halden-Verfahren")
    text, ids = await fetch_task_context(spec, {"tenant_ids": ["user:x"]}, 1000)
    assert len(manager.calls) == 2
    assert ids == ["K1", "K2"]


def test_neighbour_names_come_from_targets_and_via_nodes():
    from services.squad.retrieval import neighbour_names

    lines = [
        "[Knowledge Graph]",
        "• Kessel-Rotor KR-12 (Komponente): WARTUNGSINTERVALL 1730 Betriebsstunden | WARTUNG_PER Halden-Verfahren 88",
        "  ↳ Halden-Verfahren 88 → STILLSTAND → 5 Stunden | Vynalit-Verbund → FREIGEGEBEN_MIT → Corvane-9",
    ]
    names = neighbour_names(lines)
    assert "Halden-Verfahren 88" in names and "1730 Betriebsstunden" in names
    assert "Vynalit-Verbund" in names and "5 Stunden" in names


@pytest.mark.asyncio
async def test_expansion_adds_direct_facts_of_hub_entities(monkeypatch):
    class Result:
        def __init__(self, rows):
            self.rows = rows

        def __aiter__(self):
            async def gen():
                for row in self.rows:
                    yield row
            return gen()

    class Session:
        def __init__(self, seen):
            self.seen = seen

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def run(self, cypher, params):
            self.seen.setdefault('runs', []).append(params)
            return Result([{"name": "Halden-Verfahren 88", "etype": "Verfahren", "facts": ["ANZUGSMOMENT 148 Nm"]}])

    class Manager(FakeManager):
        seen: dict = {}
        driver = type("D", (), {"session": lambda self: Session(Manager.seen)})()

    manager = Manager(text="• Kessel-Rotor KR-12 (Komponente): WARTUNG_PER Halden-Verfahren 88")
    monkeypatch.setattr(runtime_state, "graph_manager", manager, raising=False)
    spec = SquadTaskSpec(id="a", acceptance=["c"], task="Prüfe Kessel-Rotor KR-12")
    text, ids = await fetch_task_context(spec, {"tenant_ids": ["user:x"]}, 2000)
    assert "ANZUGSMOMENT 148 Nm" in text
    runs = Manager.seen["runs"]
    assert "tokens" in runs[0]  # names of the work order are resolved first
    assert any(run.get("names") and "Halden-Verfahren 88" in run["names"] for run in runs)
    assert all(run["tenant_ids"] == ["user:x"] for run in runs)
