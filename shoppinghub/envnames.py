"""Settings under the new name, with the old ones still understood.

The app was called SourceHub. An install made then has ``SOURCEHUB_*`` settings in
its container template or ``.env`` file, and it must keep working unchanged. Every
renamed setting is read through :func:`env`:

1. ``SHOPPINGHUB_<name>``
2. ``SOURCEHUB_<name>``
3. ``SHOPPINGHUB_IMAGE_<name>``, the Docker image's own default. It has a separate
   name so that it never beats an old name the user set.

A blank value counts as unset, because Unraid passes empty variables.

Run as a module, it prints the settings the container entrypoint needs.
Only the standard library and python-dotenv, so anything may import it.
"""

from __future__ import annotations

import os
import shlex
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent


def env(name: str) -> str:
    for key in (f"SHOPPINGHUB_{name}", f"SOURCEHUB_{name}", f"SHOPPINGHUB_IMAGE_{name}"):
        value = os.environ.get(key, "").strip()
        if value:
            return value
    return ""


def _setting(key: str) -> str:
    """``MODE`` for ``SHOPPINGHUB_MODE`` or ``SOURCEHUB_MODE``; "" for anything else."""
    if key.startswith("SHOPPINGHUB_IMAGE_"):
        return ""
    for prefix in ("SHOPPINGHUB_", "SOURCEHUB_"):
        if key.startswith(prefix):
            return key[len(prefix):]
    return ""


def load_env_files() -> None:
    """Put ``.env`` from the config folder, then from beside the code, into the
    environment. A real variable that has a value always wins, also when it uses
    the other spelling (old or new) of the same setting."""
    config_dir = env("CONFIG_DIR")
    folders = [Path(config_dir), ROOT] if config_dir else [ROOT]
    for folder in folders:
        # Taken before this file is read, so both spellings in one file still resolve
        # to the new one.
        taken = {_setting(k) for k, v in os.environ.items() if v.strip()} - {""}
        for key, value in dotenv_values(folder / ".env").items():
            if value and not os.environ.get(key) and _setting(key) not in taken:
                os.environ[key] = value


if __name__ == "__main__":
    load_env_files()
    for _name in ("MODE", "PORT", "CRAWL_ARGS"):
        print(f"{_name}={shlex.quote(env(_name))}" if env(_name) else f"{_name}=")
