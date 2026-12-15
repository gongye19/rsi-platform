"""Select an author strategy and attach the sandbox and reflection model."""

from importlib import import_module

from rsi_platform.infrastructure.optimizer.reflection import ReflectionModel
from rsi_platform.infrastructure.optimizer.sandbox import run_guest
from rsi_platform.integrations.optimizers.host import AuthorSearch, SearchConfig


def configured_author(config: SearchConfig) -> AuthorSearch:
    strategy = import_module(f"{config.optimizer.package}.host").STRATEGY
    reflection = ReflectionModel(config.worker, config.config_dir, config.max_proposals)
    return strategy(config, reflection, run_guest)
