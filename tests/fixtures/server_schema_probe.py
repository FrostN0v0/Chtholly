"""Exercise real adapter construction and WebUI/full-file schema validation offline."""

from __future__ import annotations

import sys
import copy
import json
import asyncio
from pathlib import Path

import httpx
from creart import it
from launart import Launart
import jsonschema
from arclet.entari import Entari, AiohttpClientService
from arclet.entari.plugin import find_plugin
from arclet.letoderea.scope import Scope, _scopes
from arclet.letoderea.utils import set_event_loop
from arclet.entari.plugin.service import plugin_service


def validate_schemas(schema: dict, value: dict, server_key: str, *, full: bool) -> None:
    validator = jsonschema.Draft202012Validator(schema)
    validator.check_schema(schema)
    document = {"basic": {}, "plugins": {server_key: value}} if full else value
    validator.validate(document)
    for index, changes in (
        (0, {"intent": {"c2c_group_at_messages": "not-a-boolean"}}),
        (0, {"is_sandbox": True}),
        (1, {"access": {"isolated-app": "not-a-list"}}),
        (1, {"access": [{"app_id": "isolated-app"}]}),
        (1, {"access": [{"app_id": "isolated-app", "app_secret": 42}]}),
        (1, {"secrets": {"isolated-app": 42}}),
        (1, {"certfile": 42}),
        (2, {"path": 42}),
        (0, {"$path": "@unknown.adapter"}),
    ):
        invalid = copy.deepcopy(document)
        target = invalid["plugins"][server_key] if full else invalid
        target["adapters"][index].update(changes)
        try:
            validator.validate(invalid)
        except jsonschema.ValidationError:
            pass
        else:
            raise AssertionError(f"Invalid adapter accepted: {index}, {changes}")


async def main() -> None:
    set_event_loop(asyncio.get_running_loop())
    root_scope = Scope.root()
    manager = it(Launart)
    server_key = sys.argv[1]
    mode = sys.argv[2] if len(sys.argv) > 2 else "schemas"
    try:
        app = Entari.load("entari.json")
        manager.add_component(AiohttpClientService())
        manager.add_component(app)
        server = find_plugin("entari_plugin_server")
        if mode == "rejected":
            if server is not None:
                assert not getattr(server.module, "adapters", ()), "Invalid QQ config constructed a live adapter"
                assert not server._services, "Invalid QQ config scheduled server services"
                if component := getattr(server.module, "server", None):
                    assert not component.providers, "Invalid QQ config mounted an adapter"
                    assert component.id not in manager.components, "Invalid QQ config registered the server"
                    assert component.asgi_service.id not in manager.components, "Invalid QQ config registered ASGI"
            return
        assert server is not None
        websocket, webhook, *_ = server.module.adapters
        assert websocket.intent.c2c_group_at_messages is True
        assert str(websocket.api_base) == "http://127.0.0.1:18/qq-api"
        assert str(websocket.auth_base) == "http://127.0.0.1:19/qq-auth"
        if mode == "legacy-online":
            assert len(server.module.adapters) == 2
            assert webhook.accesses == {"isolated-app": "old-secret"}
            return
        assert webhook.accesses == {"isolated-app": "new-secret", "other-app": "unchanged-secret"}
        webhook.bot_id_mapping["test-self"] = "isolated-app"
        assert webhook._get_network("test-self", False).secret == "new-secret"
        assert len(server.module.adapters) == 3
        transport = httpx.ASGITransport(app=server.module.get_asgi())
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            response = await client.get(f"/api/config/plugins:{server_key}/schema")
            assert response.status_code == 200, response.text
            standalone = response.json()["schema"]
        configuration = json.loads(Path("entari.json").read_text(encoding="utf-8"))
        value = configuration["plugins"][server_key]
        value["adapters"] += configuration["adapters"]
        validate_schemas(standalone, value, server_key, full=False)
        from arclet.entari.config import EntariConfig

        EntariConfig.instance.generate_schema([server])
        full_schema = json.loads(Path("entari.schema.json").read_text(encoding="utf-8"))
        validate_schemas(full_schema, value, server_key, full=True)
        sys.stdout.write(
            json.dumps({"server_key": server_key, "standalone_validated": True, "full_file_validated": True}) + "\n"
        )
    finally:
        roots = [key for key in plugin_service.plugins if key not in plugin_service._subplugined]
        for key in reversed(roots):
            if (plug := plugin_service.plugins.get(key)) and (tasks := plug.dispose(is_cleanup=True)):
                await asyncio.gather(*tasks)
        if _scopes.get("$global") is root_scope:
            await root_scope.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
