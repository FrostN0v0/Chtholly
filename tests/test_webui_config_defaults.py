"""Authoritative factory defaults are display-only; dictionary entries remain valid on edit."""

from copy import deepcopy

from pydantic import BaseModel, Field

from entari_webui_config_ops import safe_form_defaults, strip_new_defaults


class Persona(BaseModel):
    name: str
    prompt: str
    appearance: str = ""
    reference: str | None = None


class Questions(BaseModel):
    enabled: bool = True
    expiry_hours: int = 24


class Chat(BaseModel):
    model: str | None = None
    timeout: float = 90
    questions: Questions = Field(default_factory=Questions)


class Settings(BaseModel):
    chat: Chat = Field(default_factory=Chat)
    personas: dict[str, Persona] = Field(
        default_factory=lambda: {"default": Persona(name="Default", prompt="Personality", appearance="Factory appearance")}
    )
    quota: int = 0
    enabled: bool = False
    allowed: list[str] = Field(default_factory=list)
    api_key: str | None = Field(default="sensitive-factory-value", json_schema_extra={"writeOnly": True, "format": "password"})
    extra: dict = Field(default_factory=lambda: {"untyped_sensitive_value": "never-project"})


def test_factory_defaults_are_readable_without_mutating_raw_or_exposing_secrets():
    raw = {"chat": {"model": "configured-model"}}
    before = deepcopy(raw)
    effective = Settings.model_validate(raw).model_dump()
    defaults = safe_form_defaults(effective, Settings.model_json_schema())
    assert defaults["chat"]["timeout"] == 90
    assert defaults["chat"]["questions"] == {"enabled": True, "expiry_hours": 24}
    assert defaults["personas"]["default"]["name"] == "Default"
    assert defaults["personas"]["default"]["prompt"] == "Personality"
    assert defaults["quota"] == 0 and defaults["enabled"] is False and defaults["allowed"] == []
    assert "api_key" not in defaults
    assert defaults["extra"] == {}
    assert raw == before
    assert strip_new_defaults(raw, raw, effective, Settings.model_json_schema()) == raw


def test_single_leaf_save_does_not_materialize_other_defaults_and_retains_explicit_values():
    raw = {"chat": {"model": "configured-model"}}
    desired = {"chat": {"model": "configured-model", "timeout": 0, "questions": {"enabled": False}},
               "quota": 0, "enabled": False, "allowed": [], "api_key": None}
    result = strip_new_defaults(raw, desired, Settings.model_validate(raw).model_dump(), Settings.model_json_schema())
    assert result == desired
    assert "personas" not in result
    assert "expiry_hours" not in result["chat"]["questions"]
    Settings.model_validate(result)


def test_editing_factory_persona_keeps_required_attributes_and_factory_overrides():
    raw = {}
    effective = Settings().model_dump()
    desired = {"personas": {"default": {"name": "Edited", "prompt": "Personality", "appearance": "Factory appearance"}}}
    result = strip_new_defaults(raw, desired, effective, Settings.model_json_schema())
    assert result == desired
    model = Settings.model_validate(result)
    assert model.personas["default"].name == "Edited"
    assert model.personas["default"].prompt == "Personality"
    assert model.personas["default"].appearance == "Factory appearance"
    assert "chat" not in result
