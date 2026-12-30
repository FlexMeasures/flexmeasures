"""
Utils for registering FlexMeasures plugins
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import sys
from importlib.abc import Loader
from types import ModuleType

import sentry_sdk
from flask import Flask, Blueprint

from flexmeasures.utils.coding_utils import get_classes_module
from flexmeasures.utils.config_utils import parse_bool_env


def is_written_as_path(plugin: str) -> bool:
    """Whether this FLEXMEASURES_PLUGINS entry is spelled out as a file path.

    A bare name like ``my_plugin`` is not: it may well name an installed package.
    """
    separators = [sep for sep in (os.sep, os.altsep) if sep is not None]
    return os.path.isabs(plugin) or any(sep in plugin for sep in separators)


def find_importable_module(pkg_name: str) -> importlib.machinery.ModuleSpec | None:
    """Find the spec of an importable module, if there is one.

    A single-file module counts, just like a package: ``register_plugins`` imports either by name.
    Namespace packages do not.
    A folder without an ``__init__.py`` is importable, but accepting it here would shadow the clearer error that the file path branch of ``register_plugins`` reports for such a folder.
    """
    try:
        spec = importlib.util.find_spec(pkg_name)
    except (ImportError, ValueError):
        # ImportError: a dotted name whose parent package is missing.
        # ValueError: a name that is in sys.modules without a spec.
        return None
    if spec is None or spec.origin is None:
        return None
    return spec


def register_plugins(app: Flask):  # noqa: C901
    """
    Register FlexMeasures plugins as Blueprints.
    This is configured by the config setting FLEXMEASURES_PLUGINS.

    Assumptions:
    - a setting EITHER points to a plugin folder containing an __init__.py file,
      OR it is the name of an installed module, which can be imported.
    - each plugin defines at least one Blueprint object. These will be registered with the Flask app,
      so their functionality (e.g. routes) becomes available.

    If you load a plugin via a file path, we'll refer to the plugin with the name of your plugin folder
    (last part of the path).

    An entry that is not spelled out as a file path is imported by name, so that normal import resolution along ``sys.path`` applies,
    rather than loaded from the folder of that name in the working directory.
    An installed plugin therefore wins from such a folder, unless the working directory itself comes first on ``sys.path``.
    To load a folder on purpose, spell out its path (e.g. ``./my_plugin``).
    """
    plugins = app.config.get("FLEXMEASURES_PLUGINS", [])
    if isinstance(plugins, str):
        plugins = [
            plugin.strip() for plugin in plugins.split(",") if len(plugin.strip()) > 0
        ]
    if not isinstance(plugins, list):
        app.logger.error(
            f"The value of FLEXMEASURES_PLUGINS is not a list: {plugins}. Cannot install plugins ..."
        )
        return
    app.config["LOADED_PLUGINS"] = {}
    for plugin in plugins:
        plugin_name = os.path.basename(os.path.normpath(plugin))
        app.logger.info(f"Importing plugin {plugin_name} ...")
        module = None
        pkg_name = plugin_name  # rule out attempts for relative package imports
        # An entry that is spelled out as a file path always loads the folder it points to.
        # For a bare name, an installed module wins from a folder of the same name in the working directory.
        # Loading such a folder by path would execute its __init__.py a second time, under a new module object,
        # while submodules imported by the first execution keep referring to the old one,
        # so that, for instance, routes end up on a Blueprint that is never registered. See GH issue #2415.
        written_as_path = is_written_as_path(plugin)
        prefer_installed = not written_as_path and (
            find_importable_module(pkg_name) is not None
        )
        folder_exists = os.path.exists(plugin)
        if written_as_path and not folder_exists:
            app.logger.error(
                f"Plugin {plugin_name} is spelled out as a file path, but {plugin} does not exist. Cannot load plugin {plugin_name}."
            )
            continue
        if not folder_exists or prefer_installed:  # assume plugin is a package
            if prefer_installed and folder_exists:
                app.logger.debug(
                    f"Importing plugin {plugin_name} by name, rather than from the folder of the same name in the working directory."
                    f" Spell out its path (e.g. '.{os.sep}{plugin}') to load that folder instead."
                )
            app.logger.debug(f"Attempting to import {pkg_name} by name ...")
            try:
                module = importlib.import_module(pkg_name)
            except ModuleNotFoundError:
                app.logger.error(
                    f'Attempted to import module {pkg_name} (as it is not a valid file path), but it is not installed. Make sure you use a comma-separated list of modules, e.g. "module1,module2".'
                )
                continue
        else:  # assume plugin is a file path
            if not written_as_path:
                app.logger.warning(
                    f"Loading plugin {plugin_name} from the folder of that name in the working directory,"
                    f" as no installed package goes by that name."
                    f" Spell out its path (e.g. '.{os.sep}{plugin}') to make this explicit."
                )
            if not os.path.exists(os.path.join(plugin, "__init__.py")):
                app.logger.error(
                    f"Plugin {plugin_name} is a valid file path, but does not contain an '__init__.py' file. Cannot load plugin {plugin_name}."
                )
                continue
            spec = importlib.util.spec_from_file_location(
                plugin_name, os.path.join(plugin, "__init__.py")
            )
            if spec is None:
                app.logger.error(
                    f"Could not load specs for plugin {plugin_name} at {plugin}."
                )
                continue
            module = importlib.util.module_from_spec(spec)
            sys.modules[plugin_name] = module
            assert isinstance(spec.loader, Loader)
            spec.loader.exec_module(module)

        if module is None:
            app.logger.error(f"Plugin {plugin} could not be loaded.")
            continue

        plugin_version = getattr(module, "__version__", "0.1")
        plugin_settings = getattr(module, "__settings__", {})
        check_config_settings(app, plugin_settings)

        # Look for blueprints in the plugin's main __init__ module and register them
        plugin_blueprints = [
            getattr(module, a)
            for a in dir(module)
            if isinstance(getattr(module, a), Blueprint)
        ]
        if not plugin_blueprints:
            # Not every plugin serves pages.
            # One may exist only to register automation types, data generators or critical-automation-failure hooks,
            # so carry on registering what it does contribute rather than dropping the plugin here.
            app.logger.info(
                f"No blueprints found for plugin {plugin_name} at {plugin}."
                " It registers no routes."
            )
        for plugin_blueprint in plugin_blueprints:
            app.logger.debug(f"Registering {plugin_blueprint} ...")
            app.register_blueprint(plugin_blueprint)

        # Load reporters and schedulers
        from flexmeasures.data.models.forecasting import Forecaster
        from flexmeasures.data.models.reporting import Reporter
        from flexmeasures.data.models.planning import Scheduler

        plugin_forecasters = get_classes_module(module.__name__, Forecaster)
        plugin_reporters = get_classes_module(module.__name__, Reporter)
        plugin_schedulers = get_classes_module(module.__name__, Scheduler)

        # add DataGenerators
        if plugin_forecasters:
            app.data_generators["forecaster"].update(plugin_forecasters)
        if plugin_reporters:
            app.data_generators["reporter"].update(plugin_reporters)
        if plugin_schedulers:
            app.data_generators["scheduler"].update(plugin_schedulers)

        from flexmeasures.data.automations import register_automation_handler

        for handler in getattr(module, "__automation_types__", []):
            register_automation_handler(app, handler)

        from flexmeasures.data.services.automation_failure_hooks import (
            register_automation_failure_hook,
        )

        for hook in getattr(module, "__automation_failure_hooks__", []):
            register_automation_failure_hook(app, hook)

        add_attribute_namespaces(
            app, plugin_name, getattr(module, "__attribute_namespaces__", [])
        )

        app.config["LOADED_PLUGINS"][plugin_name] = plugin_version
    app.logger.info(f"Loaded plugins: {app.config['LOADED_PLUGINS']}")
    sentry_sdk.set_context("plugins", app.config.get("LOADED_PLUGINS", {}))


def add_attribute_namespaces(app: Flask, plugin_name: str, namespaces) -> None:
    """Add the attribute namespaces a plugin writes to the FLEXMEASURES_ATTRIBUTE_NAMESPACES setting, so the UI shows each as a table of its own.

    A plugin lists them in its (optional) ``__attribute_namespaces__``, such as ``["ven_client"]``.
    Namespaces the setting already lists are not added again, and the setting is replaced rather than changed in place,
    so that the list in the config defaults stays as it is.
    """
    if isinstance(namespaces, str) or not all(
        isinstance(namespace, str) for namespace in namespaces
    ):
        app.logger.error(
            f"Plugin {plugin_name} lists its attribute namespaces as {namespaces!r}, but they should be a list of strings, such as ['{plugin_name}']. They are not shown as tables of their own."
        )
        return
    listed = list(app.config.get("FLEXMEASURES_ATTRIBUTE_NAMESPACES") or [])
    listed += [namespace for namespace in namespaces if namespace not in listed]
    app.config["FLEXMEASURES_ATTRIBUTE_NAMESPACES"] = listed


def check_config_settings(app, settings: dict[str, dict]):
    """Make sure expected config settings exist.

    Plugin settings that are not in the app config yet are looked up in the environment,
    so a plugin setting can be set the same way a FlexMeasures setting can.
    Settings that are still missing afterwards are logged,
    and are set to the "default" that the plugin declared for them, if any.
    Whatever a setting ends up holding, a declared default included, is checked against its "parse_as" type.

    For example:

        settings = {
            "MY_PLUGIN_URL": {
                "description": "URL used by my plugin for x.",
                "level": "error",
            },
            "MY_PLUGIN_TOKEN": {
                "description": "Token used by my plugin for y.",
                "level": "warning",
                "message_if_missing": "Without this token, my plugin will not do y.",
                "parse_as": str,
            },
            "MY_PLUGIN_COLOR": {
                "description": "Color used to override the default plugin color.",
                "level": "info",
                "default": "blue",
            },
        }

    """

    # Check config settings are in dict form, after possibly converting them from module variables
    if isinstance(settings, ModuleType):
        settings = {
            setting: settings.__dict__[setting]
            for setting in dir(settings)
            if not setting.startswith("__")
        }
    assert isinstance(settings, dict), f"{type(settings)} should be a dict"
    for setting_name, setting_fields in settings.items():
        assert isinstance(setting_fields, dict), f"{setting_name} should be a dict"

    read_plugin_settings_from_env(app, settings)

    # Report what is missing, and fall back to the declared default where there is one.
    for setting_name, setting_fields in settings.items():
        if app.config.get(setting_name) is not None:
            continue
        log_missing_config_setting(app, setting_name, setting_fields)
        if "default" in setting_fields:
            app.config[setting_name] = setting_fields["default"]

    # Check the type of every setting that has a value by now, defaults included.
    for setting_name, setting_fields in settings.items():
        setting = app.config.get(setting_name)
        if setting is None or "parse_as" not in setting_fields:
            continue
        if not isinstance(setting, setting_fields["parse_as"]):
            log_wrong_type_for_config_setting(
                app, setting_name, setting_fields, type(setting)
            )


def read_plugin_settings_from_env(app: Flask, settings: dict[str, dict]):
    """Fill in plugin-declared settings that are still unset from the environment.

    Plugins are registered after the config file has been read,
    so a setting that already has a value keeps it, and the environment only fills the gaps.
    That is the same precedence that FlexMeasures' own settings get,
    where the environment is read first and the config file may then override it.

    Like FlexMeasures' own settings,
    plugin settings are not read from the environment while testing or while building the documentation,
    which both run on defaults.
    """
    if app.testing or app.config.get("FLEXMEASURES_ENV") == "documentation":
        return
    for setting_name, setting_fields in settings.items():
        if app.config.get(setting_name) is not None:
            continue
        env_value = os.environ.get(setting_name)
        if env_value is None:
            continue
        app.config[setting_name] = parse_setting_from_env(
            app, setting_name, env_value, setting_fields.get("parse_as")
        )


def parse_setting_from_env(
    app: Flask, setting_name: str, value: str, parse_as: type | None
):
    """Interpret an environment variable as the type the plugin declared for it.

    Environment variables are always strings, so a setting that should be, say, an int is converted here.
    Lists and dicts are expected to be JSON-encoded.
    A value we cannot convert is passed on unconverted,
    which lets the type check in check_config_settings report it to the plugin author.
    """
    if parse_as is None or parse_as is str:
        return value
    try:
        if parse_as is bool:
            return parse_bool_env(value)
        if parse_as in (int, float):
            return parse_as(value)
        if parse_as in (list, dict):
            parsed_value = json.loads(value)
            if not isinstance(parsed_value, parse_as):
                raise ValueError(f"{parsed_value} is not a {parse_as}")
            return parsed_value
    except ValueError as e:
        app.logger.warning(
            f"Could not read config setting '{setting_name}' from the environment as a {parse_as}: {e}"
        )
    return value


def log_wrong_type_for_config_setting(
    app, setting_name: str, setting_fields: dict, setting_type: type
):
    """Log a message for this config setting that has the wrong type."""
    app.logger.warning(
        f"Config setting '{setting_name}' is a {setting_type} whereas a {setting_fields['parse_as']} was expected."
    )


def log_missing_config_setting(app, setting_name: str, setting_fields: dict):
    """Log a message for this missing config setting.

    The logging level is taken from the 'level' key. If missing, we default to error.
    If present, we also log the 'description' and the 'message_if_missing' keys.

    We close with whether the setting falls back to the 'default' the plugin declared, or stays unset,
    so that a 'message_if_missing' promising a fallback cannot leave the impression that a setting without one is optional.
    """
    message_if_missing = (
        f" {setting_fields['message_if_missing']}"
        if "message_if_missing" in setting_fields
        else ""
    )
    description = (
        f" ({setting_fields['description']})" if "description" in setting_fields else ""
    )
    if "default" in setting_fields:
        fallback = f" Falling back to the default declared by the plugin: {setting_fields['default']!r}."
    else:
        fallback = " No default is declared for it, so it stays unset."
    level = setting_fields["level"] if "level" in setting_fields else "error"
    if not hasattr(app.logger, level):
        app.logger.warning(
            f"Unrecognized logger level '{level}' for config setting '{setting_name}'."
        )
        level = "error"
    getattr(app.logger, level)(
        f"Missing config setting '{setting_name}'{description}.{message_if_missing}{fallback}",
    )
