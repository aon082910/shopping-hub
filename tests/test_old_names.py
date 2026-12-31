"""An install made under the old name (SourceHub) keeps working with no change.

Old setting names, the old database file, the old ``python -m sourcehub...`` commands,
old backups and live sign-ins must all survive the rename to Shopping Hub. Each
check runs in a child process with a clean environment and a temporary folder.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_TMP = Path(tempfile.mkdtemp(prefix="shopping_hub_names_"))

_SHOW = (
    "from shoppinghub.config import get_settings, config_dir;"
    "from shoppinghub.envnames import env;"
    "s = get_settings();"
    "print('db=' + s.db_url);"
    "print('proxy=' + s.shoppinghub_proxy);"
    "print('headless=' + str(s.shoppinghub_headless));"
    "print('media=' + s.shoppinghub_media_dir);"
    "print('config=' + config_dir().as_posix());"
    "print('mode=' + env('MODE'));"
    "print('port=' + env('PORT'))"
)


def _clean_env(extra: dict[str, str]) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("SOURCEHUB_", "SHOPPINGHUB_"))}
    env["TRANSLATE_PROVIDER"] = "none"
    env.update(extra)
    return env


def _run(args: list[str], extra: dict[str, str], cwd: Path = ROOT) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, *args], cwd=str(cwd), env=_clean_env(extra),
                          capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)


def _show(extra: dict[str, str], cwd: Path = ROOT) -> dict[str, str]:
    done = _run(["-c", _SHOW], extra, cwd)
    assert done.returncode == 0, done.stderr
    return dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)


def _folder(name: str) -> Path:
    p = _TMP / name
    p.mkdir(parents=True, exist_ok=True)
    return p


def _image(folder: Path) -> dict[str, str]:
    """The variables the Docker image sets."""
    return {"SHOPPINGHUB_IMAGE_CONFIG_DIR": folder.as_posix(),
            "SHOPPINGHUB_IMAGE_MODE": "serve",
            "SHOPPINGHUB_IMAGE_PORT": "8000",
            "SHOPPINGHUB_IMAGE_HEADLESS": "true"}


def test_old_environment_names_work() -> None:
    got = _show({"SOURCEHUB_PROXY": "http://old.invalid:1", "SOURCEHUB_HEADLESS": "false",
                 "SOURCEHUB_MODE": "web", "SOURCEHUB_DB_URL": "sqlite:///./data/x.db"})
    assert got["proxy"] == "http://old.invalid:1", got
    assert got["headless"] == "False", got
    assert got["mode"] == "web", got
    assert got["db"].endswith("/data/x.db"), got


def test_new_name_wins_and_blank_counts_as_unset() -> None:
    got = _show({"SOURCEHUB_PROXY": "http://old.invalid:1",
                 "SHOPPINGHUB_PROXY": "http://new.invalid:2",
                 "SOURCEHUB_MODE": "web", "SHOPPINGHUB_MODE": "", "SHOPPINGHUB_HEADLESS": ""})
    assert got["proxy"] == "http://new.invalid:2", got
    assert got["mode"] == "web", got
    assert got["headless"] == "True", got


def test_image_defaults_do_not_beat_old_names() -> None:
    folder, other = _folder("image_defaults"), _folder("other_config")
    base = _image(folder)
    got = _show(base)
    assert (got["mode"], got["port"], got["config"]) == ("serve", "8000", folder.as_posix()), got
    assert Path(got["media"]) == folder / "media", got
    got = _show({**base, "SOURCEHUB_MODE": "web", "SOURCEHUB_PORT": "9001",
                 "SOURCEHUB_HEADLESS": "false", "SOURCEHUB_CONFIG_DIR": other.as_posix()})
    assert (got["mode"], got["port"], got["headless"]) == ("web", "9001", "False"), got
    assert got["config"] == other.as_posix(), got


def test_env_file_in_config_folder() -> None:
    folder = _folder("dotenv")
    (folder / ".env").write_text(
        "SOURCEHUB_MODE=web\nSOURCEHUB_PROXY=http://old.invalid:1\n"
        "SOURCEHUB_PORT=9002\nSHOPPINGHUB_PORT=9003\n", encoding="utf-8")
    got = _show(_image(folder))
    assert (got["mode"], got["proxy"], got["port"]) == ("web", "http://old.invalid:1", "9003"), got
    # a real variable beats the file; a blank one (Unraid passes those) does not
    got = _show({**_image(folder), "SOURCEHUB_MODE": "serve", "SOURCEHUB_PROXY": ""})
    assert (got["mode"], got["proxy"]) == ("serve", "http://old.invalid:1"), got


def test_old_name_beats_a_new_name_from_a_weaker_place() -> None:
    folder = _folder("precedence")
    (folder / ".env").write_text("SHOPPINGHUB_MODE=web\n", encoding="utf-8")
    assert _show({**_image(folder), "SOURCEHUB_MODE": "serve"})["mode"] == "serve", "container variable"

    copy = _folder("two_files")
    shutil.copytree(ROOT / "shoppinghub", copy / "shoppinghub",
                    ignore=shutil.ignore_patterns("__pycache__"), dirs_exist_ok=True)
    (copy / ".env").write_text("SHOPPINGHUB_MODE=web\n", encoding="utf-8")
    conf = _folder("two_files_config")
    (conf / ".env").write_text("SOURCEHUB_MODE=serve\n", encoding="utf-8")
    assert _show(_image(conf), copy)["mode"] == "serve", "config folder file"


def test_old_database_is_used_and_new_install_gets_new_name() -> None:
    old = _folder("old_install")
    (old / "db").mkdir(exist_ok=True)
    (old / "db" / "sourcehub.db").write_bytes(b"")
    done = _run(["-m", "sourcehub.cli", "init-db"], _image(old))
    assert done.returncode == 0, done.stderr
    assert (old / "db" / "sourcehub.db").stat().st_size > 0
    assert not (old / "db" / "shopping-hub.db").exists(), "an empty database appeared beside the old one"
    (old / "db" / "shopping-hub.db").write_bytes(b"")
    assert _show(_image(old))["db"].endswith("/db/sourcehub.db"), "the old database must still win"

    new = _folder("new_install")
    assert _show(_image(new))["db"].endswith("/db/shopping-hub.db")


def test_local_checkout_database() -> None:
    copy = _folder("checkout")
    shutil.copytree(ROOT / "shoppinghub", copy / "shoppinghub",
                    ignore=shutil.ignore_patterns("__pycache__"), dirs_exist_ok=True)
    assert _show({}, copy)["db"].endswith("/data/shopping-hub.db")
    (copy / "data").mkdir(exist_ok=True)
    (copy / "data" / "sourcehub.db").write_bytes(b"")
    assert _show({}, copy)["db"].endswith("/data/sourcehub.db")


def test_old_commands_still_work() -> None:
    assert _run(["-m", "sourcehub.cli", "--help"], {}).returncode == 0
    assert _run(["-m", "sourcehub.cli", "no-such-command"], {}).returncode == 2
    done = _run(["-m", "sourcehub.mcp_server"], {"SOURCEHUB_DB_URL": f"sqlite:///{(_TMP / 'm.db').as_posix()}"})
    assert done.returncode == 0, done.stderr


def test_entrypoint_settings() -> None:
    folder = _folder("shell")
    done = _run(["-m", "shoppinghub.envnames"],
                {**_image(folder), "SOURCEHUB_MODE": "web", "SOURCEHUB_CRAWL_ARGS": "--sites a b"})
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == ["MODE=web", "PORT=8000", "CRAWL_ARGS='--sites a b'"], done.stdout


def test_old_backups_are_still_rotated() -> None:
    sys.path.insert(0, str(ROOT))
    from shoppinghub.pipeline import retention

    folder = _folder("backups")
    names = ["sourcehub-1.db", "sourcehub-2.db", "shopping-hub-3.db", "shopping-hub-4.db"]
    for age, name in zip((400, 300, 200, 100), names):
        (folder / name).write_bytes(b"x")
        os.utime(folder / name, (time.time() - age, time.time() - age))
    assert retention.prune_backups(folder, 3) == 1
    assert sorted(p.name for p in folder.iterdir()) == sorted(names[1:])
    assert retention.BACKUP_PREFIX == "shopping-hub-"


def test_sign_in_does_not_depend_on_the_name() -> None:
    sys.path.insert(0, str(ROOT))
    from shoppinghub.api import security

    assert (security.COOKIE, security.STEP_COOKIE, security.OIDC_COOKIE) == (
        "shub_session", "shub_step", "shub_oidc")


def main() -> int:
    failed = 0
    for name, check in list(globals().items()):
        if name.startswith("test_") and callable(check):
            try:
                check()
                print(f"ok    {name}")
            except Exception as e:  # noqa: BLE001
                failed += 1
                print(f"FAIL  {name}: {type(e).__name__}: {str(e)[-400:]}")
    shutil.rmtree(_TMP, ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
