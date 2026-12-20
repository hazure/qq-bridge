"""Plugin: feedback. Registers its tools on the shared registry."""
import features

def register(registry) -> None:
    for defs, handler, plugin, keys, role, group_only in \
            features._tool_handlers():
        if plugin != "feedback":
            continue
        for definition in defs:
            registry.register_definition(
                definition, handler, plugin=plugin,
                config_keys=keys, requires_role=role,
                group_only=group_only)
