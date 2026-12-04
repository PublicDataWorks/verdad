"""One explicit Gemini cache of Stage 3's tools, system instruction and fixed prompt, shared by every run (VER-493)."""

import hashlib
import json
import time

from google import genai
from google.genai.types import Content, CreateCachedContentConfig, Part, Tool, UpdateCachedContentConfig

from processing_pipeline.model_config import ModelName

TTL_S = 3600
RENEW_AFTER_S = 1800
# display name -> (cache name, or None after a failure; monotonic time of the next look-up)
_CACHES: dict[str, tuple[str | None, float]] = {}


def shared_cache(
    gemini_client: genai.Client, model_name: ModelName, system_instruction: str, fixed_prompt: str, tools: list[Tool]
) -> str | None:
    """Name of the live cache for this model, prompt and tool set, or None to run uncached."""
    declared = [tool.model_dump(mode="json", exclude_none=True) for tool in tools]
    key = json.dumps([model_name, system_instruction, fixed_prompt, declared], sort_keys=True)
    display_name = f"stage3-prompt-{hashlib.sha256(key.encode()).hexdigest()[:16]}"
    name, look_up_at = _CACHES.get(display_name, (None, 0.0))
    if time.monotonic() < look_up_at:
        return name
    ttl = f"{TTL_S}s"
    try:
        # Runs are separate processes: they find each other's cache by display name, lowest name wins.
        live = sorted(cache.name for cache in gemini_client.caches.list() if cache.display_name == display_name)
        if live:
            name = live[0]
            gemini_client.caches.update(name=name, config=UpdateCachedContentConfig(ttl=ttl))
        else:
            name = gemini_client.caches.create(
                model=model_name,
                config=CreateCachedContentConfig(
                    display_name=display_name,
                    system_instruction=system_instruction,
                    contents=[Content(role="user", parts=[Part.from_text(text=fixed_prompt)])],
                    tools=tools,
                    ttl=ttl,
                ),
            ).name
            print(f"Stage 3 prompt cache created: {name}")
    except Exception as e:
        name = None
        print(f"Stage 3 prompt cache unavailable ({type(e).__name__}: {e}); running uncached")
    _CACHES[display_name] = (name, time.monotonic() + RENEW_AFTER_S)
    return name


def forget(name: str) -> None:
    """Uncached until the next look-up, so a refused cache is not sent on every analysis."""
    for display_name, (cached_name, look_up_at) in _CACHES.items():
        if cached_name == name:
            _CACHES[display_name] = (None, look_up_at)
