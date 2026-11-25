"""Regression contracts for configuration round trips and credential isolation."""

from copy import deepcopy
import json

import pytest

from utils.webui_config_core import ConfigValidationError, prepare_config, validate_candidate

ENV = {"GLOBAL_KEY": "global-fixture-key", "ALPHA_KEY": "alpha-fixture-key", "BRAVO_KEY": "bravo-fixture-key"}


def source_config():
    return {
        "plugins": {
            "llm": {
                "api_key": "${{ env.GLOBAL_KEY }}",
                "base_url": "https://gateway.example/v1",
                "models": [
                    {
                        "name": "alpha",
                        "alias": "a",
                        "api_key": "${{ env.ALPHA_KEY }}",
                        "base_url": "https://alpha.example/v1",
                    },
                    {"name": "bravo", "alias": "b", "api_key": "${{ env.BRAVO_KEY }}"},
                ],
            },
        },
    }


def persisted_config(candidate, source):
    return json.loads(json.dumps(prepare_config(candidate, source, ENV)))


def test_deleted_overrides_remain_absent_across_repeated_reordered_saves():
    source = source_config()
    candidate = deepcopy(source)
    models = candidate["plugins"]["llm"]["models"]
    models[0].pop("api_key")
    models[0].pop("base_url")
    models[1]["api_key"] = ENV["BRAVO_KEY"]
    models.reverse()
    first = persisted_config(candidate, source)
    assert first["plugins"]["llm"]["models"] == [
        {"name": "bravo", "alias": "b", "api_key": "${{ env.BRAVO_KEY }}"},
        {"name": "alpha", "alias": "a"},
    ]
    second_input = deepcopy(first)
    second_input["plugins"]["llm"]["api_key"] = ENV["GLOBAL_KEY"]
    second_input["plugins"]["llm"]["models"][0]["api_key"] = ENV["BRAVO_KEY"]
    second = persisted_config(second_input, first)
    assert second == first
    assert second_input["plugins"]["llm"]["api_key"] == ENV["GLOBAL_KEY"]
    assert source == source_config()


def test_model_rename_keeps_unchanged_credentials_without_positional_records():
    source = source_config()
    candidate = deepcopy(source)
    candidate["plugins"]["llm"]["models"] = [
        {"name": "new-name", "alias": "new-alias", "api_key": ENV["BRAVO_KEY"]},
    ]
    saved = persisted_config(candidate, source)
    assert saved["plugins"]["llm"]["models"] == [
        {"name": "new-name", "alias": "new-alias", "api_key": "${{ env.BRAVO_KEY }}"},
    ]


def test_empty_old_template_does_not_splice_itself_into_new_text():
    source = source_config()
    source["plugins"]["llm"]["prompt"] = "${{ env.OPTIONAL:- }}"
    candidate = deepcopy(source)
    candidate["plugins"]["llm"]["prompt"] = "A new instruction"
    saved = persisted_config(candidate, source)
    assert saved["plugins"]["llm"]["prompt"] == "A new instruction"


def test_scoped_form_placeholders_inherit_without_erasing_explicit_openai_endpoint():
    source = source_config()
    candidate = deepcopy(source)
    candidate["plugins"]["llm"]["models"] = [
        {"name": "inherited", "api_key": None, "base_url": "https://api.openai.com/v1"},
        {"name": "explicit", "base_url": "https://api.openai.com/v1/"},
    ]
    saved = persisted_config(candidate, source)
    assert saved["plugins"]["llm"]["models"] == [
        {"name": "inherited"},
        {"name": "explicit", "base_url": "https://api.openai.com/v1/"},
    ]


def test_literal_credential_rejection_never_contains_the_credential():
    candidate = source_config()
    candidate["plugins"]["llm"]["models"][0]["api_key"] = "must-not-appear-in-error"
    with pytest.raises(ConfigValidationError) as caught:
        validate_candidate(json.dumps(candidate).encode(), ENV)
    assert caught.value.code == "literal_secret"
    assert "must-not-appear-in-error" not in str(caught.value)


def test_alias_name_collision_is_rejected_before_model_resolution():
    candidate = source_config()
    candidate["plugins"]["llm"]["models"][1]["alias"] = "alpha"
    with pytest.raises(ConfigValidationError) as caught:
        validate_candidate(json.dumps(candidate).encode(), ENV)
    assert caught.value.code == "duplicate_model"


def test_missing_secret_and_empty_model_catalog_cannot_be_applied():
    candidate = source_config()
    with pytest.raises(ConfigValidationError) as missing:
        validate_candidate(json.dumps(candidate).encode(), {})
    assert missing.value.code == "missing_environment"
    candidate["plugins"]["llm"]["models"] = []
    with pytest.raises(ConfigValidationError):
        validate_candidate(json.dumps(candidate).encode(), ENV)


def test_non_sensitive_template_defaults_remain_supported():
    candidate = source_config()
    candidate["plugins"]["llm"]["prompt"] = "${{ env.OPTIONAL:-Ready }}"
    assert validate_candidate(json.dumps(candidate).encode(), ENV) == candidate


def test_optional_get_references_survive_form_round_trips():
    source = source_config()
    source["plugins"]["llm"]["api_key"] = "${{ env.get('GLOBAL_KEY', '') }}"
    source["plugins"]["llm_chat"] = {'web': {'exa': {'api_key': "${{ env.get('OPTIONAL', '') }}"}}}
    candidate = deepcopy(source)
    candidate["plugins"]["llm"]["api_key"] = ENV["GLOBAL_KEY"]
    assert persisted_config(candidate, source) == source


def test_get_default_does_not_override_an_existing_empty_environment_value():
    source = source_config()
    source["plugins"]["llm"]["prompt"] = "${{ env.get('OPTIONAL', 'fallback') }}"
    candidate = deepcopy(source)
    candidate["plugins"]["llm"]["prompt"] = "fallback"
    result = json.loads(json.dumps(prepare_config(candidate, source, {**ENV, "OPTIONAL": ""})))
    assert result["plugins"]["llm"]["prompt"] == "fallback"


def test_optional_lookup_cannot_hide_a_literal_credential_default():
    candidate = source_config()
    candidate["plugins"]["llm_chat"] = {'web': {'exa': {'api_key': "${{ env.get('OPTIONAL', 'hidden-credential') }}"}}}
    with pytest.raises(ConfigValidationError) as caught:
        validate_candidate(json.dumps(candidate).encode(), ENV)
    assert caught.value.code == "literal_secret"
    assert "hidden-credential" not in str(caught.value)


@pytest.mark.parametrize("plugin_key", ["llm_chat", "plugins.llm_chat", "?llm_chat"])
def test_reactive_policy_preserves_operator_values_through_prepare_and_reload(plugin_key):
    source = source_config()
    candidate = deepcopy(source)
    candidate["plugins"][plugin_key] = {
        "participation": {"default_mode": "directed"},
        "chat": {"questions": {"expiry_hours": 720}},
        "context": {"channel": {"messages": 100}},
    }
    saved = persisted_config(candidate, source)
    restored = validate_candidate(json.dumps(saved).encode(), ENV)
    assert restored["plugins"][plugin_key] == candidate["plugins"][plugin_key]


def test_numeric_configuration_is_not_replaced_by_policy_defaults():
    candidate = {"plugins": {"llm_chat": {
        "chat": {"questions": {"expiry_hours": -1}},
        "memory": {"min_importance": 0},
        "context": {"channel": {"messages": 0}},
    }}}
    saved = prepare_config(candidate, {}, {})
    assert validate_candidate(json.dumps(saved).encode(), {}) == candidate


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("channel", "messages"), True),
        (("channel", "messages"), "96"),
        (("handoff", "timeout"), float("inf")),
    ],
)
def test_invalid_context_limits_are_rejected_before_config_is_prepared(path, value):
    source = source_config()
    candidate = deepcopy(source)
    chat = candidate["plugins"]["llm_chat"] = {"context": {}}
    target = chat["context"]
    for key in path[:-1]:
        target = target.setdefault(key, {})
    target[path[-1]] = value
    with pytest.raises(ConfigValidationError) as caught:
        prepare_config(candidate, source, ENV)
    assert caught.value.path == "config.plugins.llm_chat.context." + ".".join(path)
    assert source == source_config()


def test_channel_context_limits_accept_yaml_numeric_wrappers_without_boolean_coercion():
    from ruamel.yaml import YAML

    candidate = YAML().load("plugins:\n  llm_chat:\n    context:\n      channel:\n        messages: 096\n")
    prepared = prepare_config(candidate, {}, {})
    assert prepared["plugins"]["llm_chat"]["context"]["channel"]["messages"] == 96
    candidate["plugins"]["llm_chat"]["context"]["channel"]["messages"] = True
    with pytest.raises(ConfigValidationError):
        prepare_config(candidate, {}, {})


@pytest.mark.parametrize("retired", [
    {"proactive_contact": {"review": {"model": "no-longer-selected"}}},
    {"participation": {"decision_api_key": "retired-secret-fixture"}},
    {"participation": {"decision_api_key": "${{ env.MISSING_DECISIONS_KEY }}"}},
    {"participation": {"default_mode": "ambient"}},
    {"participation": {"default_mode": "${{ env.LEGACY_MODE }}"}},
])
def test_retired_chat_settings_report_migration_before_checking_credentials(retired):
    candidate = {"plugins": {"llm_chat": retired}}
    with pytest.raises(ConfigValidationError) as caught:
        validate_candidate(json.dumps(candidate).encode(), {"LEGACY_MODE": "ambient"})
    assert caught.value.code == "legacy_llm_chat_config"
    assert "scripts/migrate_llm_chat_config.py" in str(caught.value)
    assert "retired-secret-fixture" not in str(caught.value)


def test_unknown_participation_field_is_not_silently_ignored():
    candidate = {"plugins": {"llm_chat": {"participation": {"unknown": True}}}}
    with pytest.raises(ConfigValidationError) as caught:
        validate_candidate(json.dumps(candidate).encode(), {})
    assert caught.value.path == "config.plugins.llm_chat.participation.unknown"


def test_chat_validation_uses_interpolated_values_without_rewriting_templates():
    candidate = {"plugins": {"llm_chat": {"persona": {
        "default_persona": "custom",
        "personas": {"custom": {
            "name": "${{ env.get('ROLE_NAME', '') }}",
            "prompt": "An independent character",
        }},
    }}}}
    original = deepcopy(candidate)
    with pytest.raises(ConfigValidationError):
        prepare_config(candidate, {}, {})
    assert prepare_config(candidate, {}, {"ROLE_NAME": "Custom"}) == original
    assert candidate == original
