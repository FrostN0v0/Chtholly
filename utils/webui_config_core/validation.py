"""Framework-free preflight checks shared with the privileged apply helper."""

from __future__ import annotations

from copy import deepcopy
import json
from collections.abc import Mapping

from pydantic import ValidationError

from utils.llm_chat_config_migration import legacy_config_diagnostic

from .templates import TEMPLATE, environment_reference, expand_environment_template, restore_environment_templates, interpolate_config_values

_SENSITIVE_FIELDS = frozenset(
    {
        "api_key",
        "token",
        "password",
        "access_token",
        "cookie",
        "cred",
        "role_token",
        "app_secret",
        "secret",
        "authorization",
        "client_secret",
        "refresh_token",
        "private_key",
    }
)
_OPENAI_BASE_URL = "https://api.openai.com/v1"


class ConfigValidationError(ValueError):
    """A value-free error suitable for an authenticated response or status file."""

    def __init__(self, message: str, *, code: str = "invalid_config", path: str = "config") -> None:
        self.code = code
        self.path = path
        super().__init__(f"{message} ({path})")


def _path(parent: str, key: object) -> str:
    # Keys are locations, not configuration values; hide unusual/free-text keys.
    text = str(key)
    safe = text if len(text) <= 80 and all(char.isalnum() or char in "_.$?:~-" for char in text) else "<field>"
    return f"{parent}.{safe}"


def _body(config: Mapping[str, object]) -> Mapping[str, object]:
    body = config.get("entari", config)
    if not isinstance(body, Mapping):
        raise ConfigValidationError("Entari configuration must be an object")
    return body


def _is_llm(key: object) -> bool:
    return isinstance(key, str) and key.lstrip("~?").split(".")[-1] in {"llm", "entari_plugin_llm"}


def _is_llm_chat(key: object) -> bool:
    return isinstance(key, str) and not key.startswith("$") and key.lstrip("~?").split(".")[-1] == "llm_chat"


def normalize_model_defaults(config: Mapping[str, object]) -> dict[str, object]:
    """Remove scoped form placeholders, retaining global inheritance semantics."""
    result = deepcopy(dict(config))
    plugins = _body(result).get("plugins", {})
    if not isinstance(plugins, Mapping):
        return result
    for key, plugin in plugins.items():
        if not _is_llm(key) or not isinstance(plugin, Mapping):
            continue
        models = plugin.get("models")
        if not isinstance(models, list):
            continue
        for model in models:
            if not isinstance(model, dict):
                continue
            if model.get("api_key") in (None, ""):
                model.pop("api_key", None)
            if model.get("base_url") in (None, "", _OPENAI_BASE_URL):
                model.pop("base_url", None)
    return result


def _validate_models(plugin: Mapping[str, object], path: str, env: Mapping[str, str]) -> set[str]:
    if "models" not in plugin:
        return set()
    models = plugin["models"]
    if not isinstance(models, list) or not models:
        raise ConfigValidationError("Models must be a nonempty array", path=f"{path}.models")
    identifiers: dict[str, int] = {}
    for index, model in enumerate(models):
        location = f"{path}.models[{index}]"
        if not isinstance(model, Mapping):
            raise ConfigValidationError("Each model must be an object", path=location)
        name = model.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ConfigValidationError("Model name must be a nonempty string", path=f"{location}.name")
        alias = model.get("alias")
        if alias is not None and not isinstance(alias, str):
            raise ConfigValidationError("Model alias must be a string or null", path=f"{location}.alias")
        for field, value in (("name", name), ("alias", alias)):
            if not value:
                continue
            value = expand_environment_template(value, env) or value
            if field == "name" and not value.strip():
                raise ConfigValidationError("Model name must be a nonempty string", path=f"{location}.name")
            if value in identifiers and identifiers[value] != index:
                raise ConfigValidationError(
                    "Model names and aliases must be unique", code="duplicate_model", path=f"{location}.{field}"
                )
            identifiers[value] = index
        for field in ("api_key", "base_url", "prompt"):
            if field in model and model[field] is not None and not isinstance(model[field], str):
                raise ConfigValidationError("Model field must be a string or null", path=f"{location}.{field}")
        if "extra" in model and not isinstance(model["extra"], Mapping):
            raise ConfigValidationError("Model extra must be an object", path=f"{location}.extra")
    return set(identifiers)


def _reject_legacy_chat_config(plugin: Mapping[str, object], path: str) -> None:
    if diagnostic := legacy_config_diagnostic(plugin):
        raise ConfigValidationError(diagnostic, code="legacy_llm_chat_config", path=path)


def validate_llm_chat_config(
    plugin: Mapping[str, object], path: str = "llm_chat", *, env: Mapping[str, str] | None = None,
) -> None:
    """Validate the same native Pydantic model without starting the bot.

    Native plugin metadata belongs to Entari, not the business model. Never
    include rejected values (notably credentials) in an API/startup diagnostic.
    """
    values = {key: value for key, value in plugin.items() if not isinstance(key, str) or not key.startswith("$")}
    if env is not None:
        values = interpolate_config_values(values, env)
    _reject_legacy_chat_config(values, path)

    from plugins.llm_chat.config import LLMChatConfig

    try:
        LLMChatConfig.model_validate(values)
    except ValidationError as exc:
        error = exc.errors(include_url=False, include_context=False, include_input=False)[0]
        location = path
        for key in error["loc"]:
            location = _path(location, key)
        raise ConfigValidationError("Invalid llm_chat configuration", path=location) from None


def _validate_secret(value: object, path: str) -> None:
    if value in (None, ""):
        return
    if not isinstance(value, str):
        raise ConfigValidationError("Sensitive fields must be strings or null", path=path)
    matches = list(TEMPLATE.finditer(value))
    references = [environment_reference(match.group("expression")) for match in matches]
    if not references or any(reference is None for reference in references):
        raise ConfigValidationError(
            "Literal credentials cannot be saved; set an environment variable and use its reference",
            code="literal_secret",
            path=path,
        )
    # A reference with a literal fallback is itself a credential store.
    if any(reference and (reference.default or reference.fallback) for reference in references):
        raise ConfigValidationError(
            "Sensitive environment references cannot contain literal defaults", code="literal_secret", path=path
        )
    if TEMPLATE.sub("", value).strip() not in ("", "Bearer", "Basic"):
        raise ConfigValidationError(
            "Sensitive values must contain only environment references", code="literal_secret", path=path
        )


def _validate_qq_adapters(adapters: object, env: Mapping[str, str], path: str) -> None:
    if not isinstance(adapters, list) or not adapters:
        return
    from chtholly_qq_config import qq_adapter_mode, qq_config_issues

    def resolve(value: str) -> object:
        return interpolate_config_values(value, env)

    for index, adapter in enumerate(adapters):
        if not isinstance(adapter, Mapping):
            continue
        selector = adapter.get("$path")
        if not isinstance(selector, str) or not (mode := qq_adapter_mode(resolve(selector))):
            continue
        location = f"{path}[{index}]"
        if issue := next(qq_config_issues(adapter, mode, resolve), None):
            field, message = issue
            raise ConfigValidationError(message, path=f"{location}.{field}")
        if mode == "webhook" and isinstance(secrets := adapter.get("secrets"), Mapping):
            for secret in secrets.values():
                _validate_secret(secret, f"{location}.secrets")


def _validate_server_adapters(
    body: Mapping[str, object], plugins: Mapping[str, object], env: Mapping[str, str]
) -> None:
    active = False
    for key, plugin in plugins.items():
        if not isinstance(key, str) or key.lstrip("~?") not in {"server", "entari_plugin_server", "plugins.server"}:
            continue
        if not isinstance(plugin, Mapping) or key.startswith("?") or plugin.get("$optional"):
            continue
        disabled = plugin.get("$disable", False)
        if disabled is True or (key.startswith("~") and isinstance(disabled, bool)):
            continue
        active = True
        _validate_qq_adapters(plugin.get("adapters"), env, f"{_path('config.plugins', key)}.adapters")
    if active:
        _validate_qq_adapters(body.get("adapters"), env, "config.adapters")


def _validate_values(value: object, env: Mapping[str, str], path: str, active: set[int]) -> None:
    container = isinstance(value, (Mapping, list))
    if container:
        if id(value) in active:
            raise ConfigValidationError("Configuration cannot contain recursive aliases", path=path)
        active.add(id(value))
    if isinstance(value, Mapping):
        for key, child in value.items():
            location = _path(path, key)
            if not isinstance(key, str):
                raise ConfigValidationError("Configuration keys must be strings", path=path)
            field = key.lower().replace("-", "_")
            if field in _SENSITIVE_FIELDS or field.endswith("_api_key"):
                _validate_secret(child, location)
            _validate_values(child, env, location, active)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _validate_values(child, env, f"{path}[{index}]", active)
    elif isinstance(value, str):
        for match in TEMPLATE.finditer(value):
            expression = match.group("expression")
            reference = environment_reference(expression)
            if reference is not None and not env.get(reference.name) and not reference.optional:
                raise ConfigValidationError(
                    "Referenced environment variable is missing or empty", code="missing_environment", path=path
                )
            if reference is None and "env" in expression:
                raise ConfigValidationError("Unsupported environment expression", code="invalid_environment", path=path)
        if "${{" in TEMPLATE.sub("", value):
            raise ConfigValidationError("Malformed environment template", code="invalid_environment", path=path)
    if container:
        active.remove(id(value))


def validate_config(config: Mapping[str, object], env: Mapping[str, str]) -> Mapping[str, object]:
    if not isinstance(config, Mapping):
        raise ConfigValidationError("Configuration must be an object")
    body = _body(config)
    if "basic" in body and not isinstance(body["basic"], Mapping):
        raise ConfigValidationError("Basic configuration must be an object", path="config.basic")
    if "adapters" in body and (
        not isinstance(body["adapters"], list) or any(not isinstance(item, Mapping) for item in body["adapters"])
    ):
        raise ConfigValidationError("Adapters must be an array of objects", path="config.adapters")
    plugins = body.get("plugins", {})
    if not isinstance(plugins, Mapping):
        raise ConfigValidationError("Plugins must be an object", path="config.plugins")
    # Retired credentials and their environment references are not prerequisites
    # for migrating an old document. Report the upgrade path before checking values.
    for key, plugin in plugins.items():
        if _is_llm_chat(key) and isinstance(plugin, Mapping):
            _reject_legacy_chat_config(plugin, _path("config.plugins", key))
    _validate_server_adapters(body, plugins, env)
    _validate_values(config, env, "config", set())
    model_names: set[str] = set()
    chat_configs: list[tuple[Mapping[str, object], str]] = []
    for key, plugin in plugins.items():
        location = _path("config.plugins", key)
        if isinstance(key, str) and key.startswith("$"):
            continue
        if not isinstance(plugin, Mapping):
            raise ConfigValidationError("Plugin configuration must be an object", path=location)
        if _is_llm(key):
            model_names.update(_validate_models(plugin, location, env))
        elif _is_llm_chat(key):
            validate_llm_chat_config(plugin, location, env=env)
            chat_configs.append((plugin, location))
    for plugin, location in chat_configs:
        operations = plugin.get("operations")
        if not isinstance(operations, Mapping) or not isinstance(routes := operations.get("routes"), Mapping):
            continue
        from plugins.llm_chat.operations import CURRENT_MODEL

        for task, names in interpolate_config_values(routes, env).items():
            if any(name != CURRENT_MODEL and name not in model_names for name in names):
                raise ConfigValidationError(
                    "Routed model must be registered in the LLM plugin", code="unknown_model",
                    path=f"{location}.operations.routes.{task}",
                )
    return config


def prepare_config(
    candidate: Mapping[str, object], source: Mapping[str, object], env: Mapping[str, str]
) -> dict[str, object]:
    restored = restore_environment_templates(candidate, source, env)
    if not isinstance(restored, dict):
        raise ConfigValidationError("Configuration must be an object")
    normalized = normalize_model_defaults(restored)
    validate_config(normalized, env)
    return normalized


def same_config(left: object, right: object) -> bool:
    """Compare values without equating boolean and numeric configuration."""
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return left.keys() == right.keys() and all(same_config(value, right[key]) for key, value in left.items())
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(same_config(a, b) for a, b in zip(left, right))
    return type(left) is type(right) and left == right


def validate_candidate(data: bytes, env: Mapping[str, str]) -> Mapping[str, object]:
    """Decode YAML/JSON bytes and validate without Entari or plugin imports."""
    try:
        text = data.decode("utf-8-sig")
        try:
            config = json.loads(text)
        except json.JSONDecodeError:
            from ruamel.yaml import YAML

            config = YAML(typ="safe").load(text)
    except Exception:
        # Parser errors routinely contain a source line, possibly a credential.
        raise ConfigValidationError("Configuration is not valid UTF-8 YAML or JSON", code="invalid_document") from None
    return validate_config(config, env)
