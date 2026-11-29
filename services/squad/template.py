"""Template-level squad configuration: validation and state passthrough.

A template enables squad mode with ``squad_mode`` plus a ``squad_pool`` of
endpoint names. The pool is validated fail closed: every endpoint must be a
configured inference server whose URL is local. If anything is wrong the
squad mode is switched off and the normal pipeline runs unchanged.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Callable, Mapping

logger = logging.getLogger("MOE-SOVEREIGN")

SQUAD_DEFAULT_CTX = 180224  # 176k tokens; 256k does not fit a single 8 GB GPU
SQUAD_STATE_KEYS = (
    "squad_mode",
    "squad_pool",
    "squad_max_workers",
    "squad_kb",
    "squad_ctx",
)


def _env_float(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if value > 0 else default


def squad_keep_alive() -> int | str:
    """``keep_alive`` sent with every squad worker/rework call.

    Squad workers must not be unloaded after use: on legacy GPUs a reload costs far more than a
    request. Default ``-1`` (never unload); ``SQUAD_KEEP_ALIVE`` may hold a duration such as ``24h``.
    Ollama needs a JSON number for ``-1``, a duration string is rejected without a unit.
    """
    raw = os.getenv("SQUAD_KEEP_ALIVE", "-1").strip() or "-1"
    try:
        return int(raw)
    except ValueError:
        return raw


# Legacy GPUs (Tesla M60/M10, K80) are slow: the limits are generous and only bounded by the
# shared request deadline, which every stage also consumes.
def squad_rework_timeout() -> float:
    return _env_float("SQUAD_REWORK_TIMEOUT_S", 7200.0)


def squad_kb_timeout() -> float:
    return _env_float("SQUAD_KB_TIMEOUT_S", 300.0)


def _disabled() -> dict[str, Any]:
    return {
        "squad_mode": False,
        "squad_pool": [],
        "squad_max_workers": 0,
        "squad_kb": False,
        "squad_ctx": SQUAD_DEFAULT_CTX,
    }


def _default_is_local(url: str) -> bool:
    from services.dynamic_router import _is_local_url

    return _is_local_url(url)


def resolve_squad_config(
    tmpl: Mapping[str, Any] | None,
    url_map: Mapping[str, str],
    is_local: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Return the five squad state fields for a template (fail closed)."""
    cfg = _disabled()
    if not tmpl or not bool(tmpl.get("squad_mode", False)):
        return cfg
    raw_pool = tmpl.get("squad_pool") or []
    pool = list(dict.fromkeys(str(e).strip() for e in raw_pool if str(e).strip()))
    template_id = tmpl.get("id", "?")
    if not pool:
        logger.error("squad: template %r has squad_mode but an empty squad_pool; squad disabled", template_id)
        return cfg
    local = is_local or _default_is_local
    for endpoint in pool:
        url = url_map.get(endpoint, "")
        if not url:
            logger.error(
                "squad: template %r pool endpoint %r is not a configured server; squad disabled",
                template_id, endpoint,
            )
            return cfg
        if not local(url):
            logger.error(
                "squad: template %r pool endpoint %r is not local; squad disabled",
                template_id, endpoint,
            )
            return cfg
    try:
        requested = int(tmpl.get("squad_max_workers") or 0)
    except (TypeError, ValueError):
        requested = 0
    try:
        ctx = int(tmpl.get("squad_ctx") or 0)
    except (TypeError, ValueError):
        ctx = 0
    cfg.update(
        squad_mode=True,
        squad_pool=pool,
        squad_max_workers=min(requested, len(pool)) if requested > 0 else len(pool),
        squad_kb=bool(tmpl.get("squad_kb", False)),
        squad_ctx=ctx if ctx > 0 else SQUAD_DEFAULT_CTX,
    )
    return cfg


def squad_state_fields(prompts: Mapping[str, Any] | None) -> dict[str, Any]:
    """Pick the squad fields out of a resolved template-prompt dict."""
    base = _disabled()
    if not prompts:
        return base
    for key in SQUAD_STATE_KEYS:
        if key in prompts:
            base[key] = prompts[key]
    return base
