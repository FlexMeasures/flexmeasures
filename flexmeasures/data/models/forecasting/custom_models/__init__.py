"""The models a forecaster can train, by the name its config gives in the ``model`` field.

A model is registered as an import path rather than as a class,
so that looking up one model never imports another one's dependencies (which may be optional and heavy, like torch).
Plugins can add their own with ``register_model``.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from flexmeasures.data.models.forecasting.custom_models.base_model import (
        BaseModel,
    )

DEFAULT_MODEL = "CustomLGBM"

# Model name, as a forecaster config names it, mapped to "module:class".
MODEL_REGISTRY: dict[str, str] = {
    "CustomLGBM": "flexmeasures.data.models.forecasting.custom_models.lgbm_model:CustomLGBM",
}


class UnknownModelError(ValueError):
    """Raised when a forecaster config names a model that is not registered."""


def unknown_model_message(name: str) -> str:
    """Say that a model is not registered, and which ones are."""
    return (
        f"Unknown model '{name}'. Choose one of: {', '.join(sorted(MODEL_REGISTRY))}."
    )


def register_model(name: str, import_path: str) -> None:
    """Make a model selectable by name in a forecaster config.

    :param name:        The name a config gives in its ``model`` field.
    :param import_path: Where to find the model class, as "module:class"; the class must subclass ``BaseModel``.
    """
    if ":" not in import_path:
        raise ValueError(f"Register a model as 'module:class', not as '{import_path}'.")
    MODEL_REGISTRY[name] = import_path


def get_model_class(name: str) -> type[BaseModel]:
    """Import and return the model class registered under this name.

    :raises UnknownModelError: if no model is registered under this name.
    """
    if name not in MODEL_REGISTRY:
        raise UnknownModelError(unknown_model_message(name))
    module_path, class_name = MODEL_REGISTRY[name].split(":")
    return getattr(import_module(module_path), class_name)
