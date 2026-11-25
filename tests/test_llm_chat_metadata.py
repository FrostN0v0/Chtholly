"""Native grouped schema, configuration semantics, and validation behavior."""

from __future__ import annotations

from uuid import uuid4
import asyncio

import pytest
from jsonschema import ValidationError as SchemaValidationError, Draft202012Validator
import pytest_asyncio
from arclet.entari.config import config_model_validate
from arclet.entari.plugin import niche
from arclet.entari.plugin.model import PluginMetadata

from plugins.llm_chat.config import LLMChatConfig


@pytest_asyncio.fixture
async def schema_owner():
    owner = niche(f"llm-chat-schema-{uuid4().hex}", config={})(lambda _plugin: None)
    owner.exec_apply()
    owner.metadata = PluginMetadata(name="llm_chat", config=LLMChatConfig)
    try:
        yield owner
    finally:
        pending = owner.dispose()
        if pending:
            await asyncio.gather(*pending)


def _field(schema, *path):
    node = schema
    for key in path:
        if "$ref" in node:
            node = schema["$defs"][node["$ref"].rsplit("/", 1)[-1]]
        node = node["properties"][key]
    return node


def test_native_schema_exposes_grouped_chinese_controls(schema_owner):
    schema = schema_owner.config_schema()
    groups = ("persona", "chat", "context", "memory", "participation", "media", "web", "delivery", "tools")
    assert {name for name in schema["properties"] if not name.startswith("$")} == set(groups)
    for name in groups:
        assert any("\u4e00" <= char <= "\u9fff" for char in schema["properties"][name]["title"])
    assert _field(schema, "chat", "model")["x-model-reference"] is True
    assert _field(schema, "memory", "embedding", "model")["x-model-reference"] is False
    assert _field(schema, "media", "images", "generation", "svg_model")["x-model-reference"] is False
    assert _field(schema, "memory", "embedding", "api_key")["format"] == "password"
    assert _field(schema, "memory", "embedding", "api_key")["writeOnly"] is True
    participation = schema["$defs"][_field(schema, "participation")["$ref"].rsplit("/", 1)[-1]]
    assert set(participation["properties"]) == {"default_mode"}
    mode = _field(schema, "participation", "default_mode")
    assert mode["enum"] == ["directed", "followup"] and mode["default"] == "followup"
    assert _field(schema, "media", "images", "understanding", "describe_prompt")["format"] == "textarea"
    persona_map = _field(schema, "persona", "personas")["additionalProperties"]
    definition = schema["$defs"][persona_map["$ref"].rsplit("/", 1)[-1]]
    assert definition["properties"]["prompt"]["format"] == "textarea"


def test_nested_persona_configuration_resolves_the_selected_profile():
    configured = config_model_validate(LLMChatConfig, {"persona": {
        "default_persona": "second",
        "personas": {
            "first": {"name": "First", "prompt": "First personality"},
            "second": {"name": "Second", "prompt": "Second personality", "appearance": "Silver hair"},
        },
    }})
    selected = configured.persona.personas[configured.persona.default_persona]
    assert selected.name == "Second"
    assert selected.appearance == "Silver hair"


@pytest.mark.parametrize("invalid", [{"default_persona": "missing"}, {"personas": {}}])
def test_unresolvable_persona_configuration_is_rejected(invalid):
    with pytest.raises((TypeError, ValueError), match="persona|Persona"):
        config_model_validate(LLMChatConfig, {"persona": invalid})


@pytest.mark.parametrize("mode", ["directed", "followup"])
def test_reactive_participation_modes_are_accepted_by_native_schema_and_runtime(mode, schema_owner):
    values = {"participation": {"default_mode": mode}}
    Draft202012Validator(schema_owner.config_schema()).validate(values)
    assert config_model_validate(LLMChatConfig, values).participation.default_mode == mode
    assert config_model_validate(LLMChatConfig, {}).participation.default_mode == "followup"


@pytest.mark.parametrize("values", [
    {"participation": {"default_mode": "ambient"}},
    {"participation": {"decision_api_key": "retired-secret-fixture"}},
    {"proactive_contact": {"review": {"daily_limit": 3}}},
    {"companion_daily_contacts": 0},
])
def test_retired_grouped_and_flat_settings_require_explicit_migration(values, schema_owner):
    with pytest.raises(SchemaValidationError):
        Draft202012Validator(schema_owner.config_schema()).validate(values)
    with pytest.raises(ValueError, match="scripts/migrate_llm_chat_config.py") as caught:
        LLMChatConfig.model_validate(values)
    assert "retired-secret-fixture" not in str(caught.value)


@pytest.mark.parametrize("limit", [-1, 0, 1, 10, 50, 51, 1000])
def test_integer_channel_context_limits_are_accepted_by_native_schema_and_runtime(limit, schema_owner):
    values = {"context": {"channel": {"messages": limit}}}
    Draft202012Validator(schema_owner.config_schema()).validate(values)
    assert config_model_validate(LLMChatConfig, values).context.channel.messages == limit


@pytest.mark.parametrize("limit", [True, 1.5, "100"])
def test_noninteger_channel_context_limits_are_rejected_by_native_schema_and_runtime(limit, schema_owner):
    values = {"context": {"channel": {"messages": limit}}}
    with pytest.raises(SchemaValidationError):
        Draft202012Validator(schema_owner.config_schema()).validate(values)
    with pytest.raises((TypeError, ValueError)):
        config_model_validate(LLMChatConfig, values)


def test_native_nested_schema_references_validate_in_embedded_consumer(schema_owner):
    embedded = schema_owner.config_schema(ref_root="/properties/llm_chat/")
    schema = {"type": "object", "properties": {"llm_chat": embedded}}
    configured = {"persona": {
        "default_persona": "custom",
        "personas": {"custom": {"name": "Custom", "prompt": "Independent persona", "appearance": "Silver hair"}},
    }}
    Draft202012Validator(schema).validate({"llm_chat": configured})
    assert config_model_validate(LLMChatConfig, configured).persona.personas["custom"].appearance == "Silver hair"


@pytest.mark.parametrize("persona", [
    {"name": "Custom"},
    {"prompt": "Independent persona"},
    {"name": "Custom", "prompt": "Independent persona", "appearance": 7},
    {"name": "Custom", "prompt": "Independent persona", "unknown": True},
])
def test_native_nested_schema_and_runtime_reject_invalid_persona(persona, schema_owner):
    configured = {"persona": {"default_persona": "custom", "personas": {"custom": persona}}}
    with pytest.raises(SchemaValidationError):
        Draft202012Validator(schema_owner.config_schema()).validate(configured)
    with pytest.raises((TypeError, ValueError)):
        config_model_validate(LLMChatConfig, configured)


def test_explicit_zero_null_empty_and_unset_values_remain_distinct():
    configured = LLMChatConfig(
        chat={"model": None},
        participation={"default_mode": "directed"},
        context={"forward": {"max_images": 0}},
        media={"images": {"generation": {"svg_model": None, "output_compression": 0}}},
        tools={"allowed_commands": []},
    )
    saved = configured.model_dump(exclude_unset=True)
    assert saved == {
        "chat": {"model": None},
        "participation": {"default_mode": "directed"},
        "context": {"forward": {"max_images": 0}},
        "media": {"images": {"generation": {"svg_model": None, "output_compression": 0}}},
        "tools": {"allowed_commands": []},
    }
    assert LLMChatConfig().model_dump(exclude_unset=True) == {}
