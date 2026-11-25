"""The portable launcher: validate, explicitly prepare, or run real Entari."""

from __future__ import annotations

import sys
import asyncio
from pathlib import Path
import argparse
from collections.abc import Sequence

from .validation import python_issues, initialize_directories, validate_configuration
from .configuration import StartupError, load_configuration, prepare_runtime_config, select_config_path


def _failure(issues: Sequence[str]) -> int:
    sys.stderr.write("Startup prerequisites are not satisfied:" + "\n")
    for issue in issues:
        sys.stderr.write(f"- {issue}" + "\n")
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate, prepare resources, or start Chtholly.")
    parser.add_argument("--config", type=Path, help="Use this Entari configuration file")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Check prerequisites without writing or downloading")
    mode.add_argument("--prepare", action="store_true", help="Prepare enabled resources without starting adapters")
    parser.add_argument(
        "--with-browser-deps", action="store_true", help="Also install browser OS dependencies during --prepare"
    )
    args = parser.parse_args(argv)
    if args.with_browser_deps and not args.prepare:
        parser.error("--with-browser-deps requires --prepare")
    if issues := python_issues():
        return _failure(issues)
    # Checks must not create bytecode files when importing the native parser.
    sys.dont_write_bytecode = True
    try:
        from arclet.entari.config.env import load_env_with_environment
        from utils.webui_config_core.file_set import ConfigSetError, capture_config_set, recover_config_set

        environment = load_env_with_environment()
        selected = select_config_path(args.config, Path.cwd(), environment)
        # --check remains read-only and capture refuses any unresolved intent.
        # Real startup must settle an interrupted set before Entari can read it.
        if not args.check:
            recover_config_set(selected, env_vars=environment)
        before_load = capture_config_set(selected, readonly=args.check, env_vars=environment)
        config = load_configuration(args.config)
        loaded = capture_config_set(selected, readonly=args.check, env_vars=config.native.env_vars)
        if (loaded.digest != before_load.digest or any(
            loaded.files[path].metadata != source.metadata for path, source in before_load.files.items()
        )):
            raise ConfigSetError("Configuration changed while native sources were loading", code="source_changed")
        from utils.webui_config_core.native_save import BASELINE_ATTRIBUTE
        from .onebot_identity import migrate_onebot_identities, onebot_selector_issues

        setattr(config.native, BASELINE_ATTRIBUTE, loaded)
        result = validate_configuration(config)
        issues = list(result.issues)
        issues.extend(onebot_selector_issues(config))
        from .resources import resource_issues, prepare_resources, configure_resources

        try:
            configure_resources(config.plugins, config.root)
        except (ValueError, RuntimeError) as error:
            issues.append(str(error))
        if not args.prepare:
            issues.extend(resource_issues(config.plugins, config.root))
        if issues:
            return _failure(issues)
        for note in result.notes:
            sys.stdout.write(note + "\n")
        if args.check:
            sys.stdout.write("Startup prerequisites checked; no files changed or resources downloaded." + "\n")
            return 0
        if args.prepare:
            try:
                prepare_resources(config.plugins, config.root, with_browser_deps=args.with_browser_deps)
            except (ValueError, RuntimeError) as error:
                return _failure([str(error)])
            initialize_directories(result)
            sys.stdout.write("Startup resources prepared; no adapters started." + "\n")
            return 0
        initialize_directories(result)
        prepare_runtime_config(config)
        # Complete the cutover before Entari starts native user listeners or workers.
        asyncio.run(migrate_onebot_identities(config))
        from arclet.entari import Entari

        from utils.webui_config_core.native_save import install_save_guard

        # Entari.run saves after plugin cleanup; this owner must outlive it.
        dispose_save = install_save_guard()
        try:
            Entari.from_config(config.native).run()
        finally:
            dispose_save()
        return 0
    except ConfigSetError:
        return _failure(["Configuration-set recovery or source validation failed; resolve the pending transaction or conflicting source before startup."])
    except StartupError as error:
        return _failure([str(error)])
    except KeyboardInterrupt:
        return 130
    except Exception:
        # Framework/driver errors can include credentials and interpolated YAML.
        return _failure(
            [
                "Startup failed; check configuration, storage permissions and locked dependencies. "
                "Exception values are withheld to protect credentials."
            ]
        )
