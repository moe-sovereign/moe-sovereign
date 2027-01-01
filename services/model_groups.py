"""Model groups: named sets of models of the owner's connections that are served as one model id.

A group is offered through the API as ``<slug>@group`` and routed like the Rotor (services/pipeline/rotor.py):
every request goes to the least recently used member that is not cooling down, and a refusal puts that member
on a cooldown and tries the next one.

Two kinds of group exist:

* **auto** groups are derived from the models of the owner's connections, by model family, by capability,
  by size and context window, and by provider. The owner can edit them (rename, switch off, exclude or add
  models, allow paid models); the edit is stored as an override on the derived group, so the group keeps
  following the connection's model list.
* **custom** groups are an explicit list of models the owner picked.

``resolve`` turns the connections (the ``user_connections_json`` shape) and the stored rows into groups. The
portal and the orchestrator call the same function, so what the portal shows is what the API serves.

Only the standard library and ``services.model_identity`` are used: the module is imported by the admin app too.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from services import model_identity

GROUP_NODE = "group"
AUTO_PREFIX = "auto-"
MIN_AUTO_MEMBERS = 2
SUPPORTED_API_TYPES = ("openai", "ollama")
LONG_CONTEXT = 128_000
SIZE_SMALL_B, SIZE_LARGE_B = 10.0, 40.0
CAPABILITIES = ("vision", "reasoning", "code", "agentic")
AUTO_KINDS = ("family", "capability", "size", "provider")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")

# Embedding, moderation, speech, reranking and safety models cannot answer a chat request.
_NON_CHAT_HINTS = ("embed", "moderation", "tts", "transcribe", "whisper", "rerank", "safety", "guard", "reward",
                   "nvclip", "detector", "gliner")
# What a model name says about a capability when the connection's tags do not.
_EDITION_CAPABILITY = {"vl": "vision", "reasoning": "reasoning", "coder": "code"}


def is_chat_model(model_id: str) -> bool:
    lowered = (model_id or "").lower()
    return not any(hint in lowered for hint in _NON_CHAT_HINTS)


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9.]+", "-", (text or "").lower()).strip("-.")


def valid_custom_slug(slug: str) -> bool:
    """A slug the owner may pick: URL-safe and not in the space reserved for auto groups."""
    return bool(SLUG_RE.match(slug or "")) and not slug.startswith(AUTO_PREFIX) and "@" not in slug


def parse_request(model: str) -> Optional[str]:
    """The slug of ``<slug>@group``, else ``None``."""
    base, sep, node = (model or "").rpartition("@")
    return base if sep and node == GROUP_NODE and base else None


@dataclass
class Member:
    conn: str
    model: str                                   # the provider's own id, without an @connection suffix
    entry: dict

    @property
    def ref(self) -> str:
        return f"{self.conn}|{self.model}"

    @property
    def free(self) -> bool:
        return "free" in {str(t).lower() for t in self.entry.get("tags") or []}


@dataclass
class Group:
    slug: str
    name: str
    kind: str                                    # "auto" | "custom"
    auto_key: str = ""                           # "family:qwen3", "capability:vision", ... for auto groups
    description: str = ""
    free_only: bool = True
    enabled: bool = True
    edited: bool = False
    row_id: str = ""
    members: list = field(default_factory=list)  # list[Member]
    missing: list = field(default_factory=list)  # refs of a custom group that no connection offers any more

    def usable(self) -> list:
        """The members a request may be sent to: the free ones only while ``free_only`` is on."""
        return [m for m in self.members if m.free] if self.free_only else list(self.members)

    @property
    def model_id(self) -> str:
        return f"{self.slug}@{GROUP_NODE}"


def chat_members(connections: dict) -> list:
    """Every chat model of the owner's chat-completions connections."""
    out = []
    for conn, cfg in (connections or {}).items():
        cfg = cfg or {}
        if cfg.get("api_type", "openai") not in SUPPORTED_API_TYPES:
            continue
        seen = set()
        for entry in cfg.get("models_cache") or []:
            if not isinstance(entry, dict) or not entry.get("id") or not is_chat_model(entry["id"]):
                continue
            model = entry["id"].rsplit("@", 1)[0]
            if model in seen:
                continue
            seen.add(model)
            out.append(Member(conn, model, entry))
    return out


def _size_b(member: Member, fp: model_identity.Fingerprint) -> Optional[float]:
    if fp.size_b:
        return fp.size_b
    match = re.match(r"\s*(\d+(?:\.\d+)?)\s*([bm])", str(member.entry.get("param_size") or ""), re.I)
    if match:
        value = float(match.group(1))
        return value / 1000 if match.group(2).lower() == "m" else value
    return None


def _capabilities(member: Member, fp: model_identity.Fingerprint) -> set:
    found = {str(t).lower() for t in member.entry.get("tags") or []} & set(CAPABILITIES)
    found |= {cap for word, cap in _EDITION_CAPABILITY.items() if word in fp.edition}
    return found


def derive_auto(members: list) -> dict:
    """``{auto_key: (name, [members])}`` for every derived group with enough members."""
    buckets: dict = {}

    def add(key: str, name: str, member: Member) -> None:
        buckets.setdefault(key, (name, []))[1].append(member)

    for member in members:
        ctx = member.entry.get("context_window")
        fp = model_identity.fingerprint(member.model, context=ctx if isinstance(ctx, int) else None)
        if fp.family:
            add(f"family:{fp.family}{fp.version}", f"{fp.family} {fp.version}".strip(), member)
        for cap in sorted(_capabilities(member, fp)):
            add(f"capability:{cap}", cap, member)
        size = _size_b(member, fp)
        if size:
            bucket = "small" if size < SIZE_SMALL_B else "medium" if size < SIZE_LARGE_B else "large"
            add(f"size:{bucket}", f"{bucket} (<{SIZE_SMALL_B:g}B)" if bucket == "small" else
                f"{bucket} ({SIZE_SMALL_B:g}-{SIZE_LARGE_B:g}B)" if bucket == "medium" else f"{bucket} (>={SIZE_LARGE_B:g}B)",
                member)
        if isinstance(ctx, int) and ctx >= LONG_CONTEXT:
            add("size:long-context", f"long context (>={LONG_CONTEXT // 1000}k)", member)
        add(f"provider:{member.conn}", member.conn, member)
    return {k: v for k, v in buckets.items() if len(v[1]) >= MIN_AUTO_MEMBERS}


def auto_slug(auto_key: str) -> str:
    kind, _, rest = auto_key.partition(":")
    return AUTO_PREFIX + kind + "-" + (slugify(rest) or "x")


def _as_list(value) -> list:
    return [str(v) for v in value] if isinstance(value, list) else []


def resolve(connections: dict, rows: Optional[list] = None) -> list:
    """Every group of the owner: the derived ones (with the owner's edits applied) and the custom ones.

    ``rows`` are the stored rows (dicts with ``id, kind, auto_key, slug, name, description, config``); a row of
    kind ``auto`` overrides the derived group of the same ``auto_key``. The result is ordered auto before
    custom, then by slug; a slug that is already taken is skipped, so ids in the API stay unique.
    """
    members = chat_members(connections)
    by_ref = {m.ref: m for m in members}
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    overrides = {r.get("auto_key"): r for r in rows if r.get("kind") == "auto" and r.get("auto_key")}
    out: list = []
    taken: set = set()

    def claim(group: Group) -> None:
        if group.slug and group.slug not in taken:
            taken.add(group.slug)
            out.append(group)

    derived = derive_auto(members)
    for key in sorted(derived):
        name, base = derived[key]
        row = overrides.get(key)
        cfg = (row or {}).get("config") or {}
        ref_set = {m.ref for m in base}
        ref_set -= set(_as_list(cfg.get("exclude")))
        ref_set |= {r for r in _as_list(cfg.get("include")) if r in by_ref}
        claim(Group(slug=(row or {}).get("slug") or auto_slug(key), name=(row or {}).get("name") or name,
                    kind="auto", auto_key=key, description=cfg.get("description", ""),
                    free_only=cfg.get("free_only", True) is not False, enabled=cfg.get("enabled", True) is not False,
                    edited=row is not None, row_id=(row or {}).get("id", ""),
                    members=[by_ref[r] for r in sorted(ref_set) if r in by_ref]))
    for key, row in overrides.items():          # an edit whose derived group is gone: keep what the owner added
        if key in derived:
            continue
        cfg = row.get("config") or {}
        added = [by_ref[r] for r in _as_list(cfg.get("include")) if r in by_ref]
        if added:
            claim(Group(slug=row.get("slug") or auto_slug(key), name=row.get("name") or key.partition(":")[2],
                        kind="auto", auto_key=key, description=cfg.get("description", ""),
                        free_only=cfg.get("free_only", True) is not False,
                        enabled=cfg.get("enabled", True) is not False, edited=True, row_id=row.get("id", ""),
                        members=added))
    for row in sorted((r for r in rows if r.get("kind") == "custom"), key=lambda r: r.get("slug") or ""):
        cfg = row.get("config") or {}
        refs = _as_list(cfg.get("members"))
        claim(Group(slug=row.get("slug") or "", name=row.get("name") or row.get("slug") or "", kind="custom",
                    description=cfg.get("description", ""), free_only=cfg.get("free_only", True) is not False,
                    enabled=cfg.get("enabled", True) is not False, edited=True, row_id=row.get("id", ""),
                    members=[by_ref[r] for r in refs if r in by_ref], missing=[r for r in refs if r not in by_ref]))
    return out


def find(groups: list, slug: str) -> Optional[Group]:
    return next((g for g in groups if g.slug == slug), None)


def validate_config(body: dict) -> dict:
    """The stored ``config`` of a row from a request body; raises ``ValueError`` with a message for the client."""
    cfg = {"description": str(body.get("description") or "")[:500],
           "free_only": body.get("free_only", True) is not False,
           "enabled": body.get("enabled", True) is not False}
    for key in ("members", "include", "exclude"):
        if key in body:
            refs = body[key]
            if not isinstance(refs, list) or len(refs) > 2000 or not all(isinstance(r, str) and "|" in r for r in refs):
                raise ValueError(f"{key} must be a list of 'connection|model' strings")
            cfg[key] = sorted(set(refs))
    return cfg
