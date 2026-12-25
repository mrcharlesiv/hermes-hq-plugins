"""Reads a bot's config.yaml with what this computer's Hermes has (0.9.112).

Hermes reads YAML with ruamel (``hermes_yaml``) and only brings PyYAML along with some optional extras, such as voice.
On an install without those, ``import yaml`` fails, and settings read that way looked unset.
"""
from __future__ import annotations


def _hermes(text: str):
    import hermes_yaml
    return hermes_yaml.safe_load(text)


def _pyyaml(text: str):
    import yaml
    return yaml.safe_load(text)


def _ruamel(text: str):
    from ruamel.yaml import YAML
    reader = YAML(typ="safe", pure=True)
    reader.version = (1, 1)     # yes/no/on/off are booleans, as Hermes and PyYAML read them
    return reader.load(text)


def safe_load(text: str):
    """The document as plain dicts and lists, read as Hermes reads it where possible. Raises when nothing can."""
    failed: Exception | None = None
    for read in (_hermes, _pyyaml, _ruamel):
        try:
            return read(text)
        except Exception as error:
            # A document Hermes refuses says more than a reader that isn't installed.
            if failed is None or isinstance(failed, ImportError):
                failed = error
    raise failed
