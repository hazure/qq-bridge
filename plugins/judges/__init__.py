"""Plugin: judges (judge chain registration)."""
from plugins.judges_impl import register_judges

def register(registry) -> None:
    register_judges(registry)
