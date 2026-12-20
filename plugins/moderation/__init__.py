"""Plugin: moderation (judge chain registration)."""
from plugins.judges_impl import register_moderation

def register(registry) -> None:
    register_moderation(registry)
