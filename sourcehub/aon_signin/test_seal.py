"""The seal cases of spec 2.1 and the key file. Skipped only where `cryptography` is not installed: an app that
uses the optional part has it in its requirements."""

from __future__ import annotations

import os
import threading

import pytest

pytest.importorskip("cryptography")

from .seal import KEY_BYTES, Sealer, key_path  # noqa: E402
from .test_conformance import CASES, _ids  # noqa: E402


@pytest.mark.parametrize("c", CASES["seal"], ids=_ids("seal"))
def test_seal_cases(c):
    s = Sealer(key=bytes.fromhex(c["key"]))
    assert s.open(c["sealed"], c["account"]) == (c["text"] if c["ok"] else None)
    if "nonce" in c:
        assert s._seal(bytes.fromhex(c["nonce"]), c["text"], c["account"]) == c["sealed"]


def test_key_path(tmp_path):
    assert key_path("", tmp_path) == tmp_path / "signin.key" == key_path(None, tmp_path, "")
    assert key_path(None, tmp_path, "totp.key") == tmp_path / "totp.key"
    assert key_path(f" {tmp_path / 'k'} ", tmp_path) == tmp_path / "k"


def test_key_file(tmp_path):
    path = tmp_path / "sub" / "totp.key"
    s = Sealer(path)
    assert s.open("AAAA" * 10, "user:1") is None and not path.exists()  # opening never makes a key
    assert s.ensure() and s.created and path.stat().st_size == KEY_BYTES
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
    a, b = s.seal("secret", "user:1"), s.seal("secret", "user:1")
    assert a != b, "the nonce must be random"
    with pytest.raises(ValueError):
        s.seal("secret", "")
    again = Sealer(path)
    assert not again.ensure() and again.open(a, "user:1") == "secret"
    assert s.open(None, "user:1") is None


@pytest.mark.parametrize("size", [0, 31, 33])
def test_damaged_key_file_is_refused_and_kept(tmp_path, size):
    path = tmp_path / "signin.key"
    path.write_bytes(bytes(size))
    with pytest.raises(ValueError):
        Sealer(path).ensure()
    assert path.stat().st_size == size


def test_bad_arguments():
    for kw in ({}, {"key": bytes(16)}, {"path": "x", "key": bytes(32)}):
        with pytest.raises(ValueError):
            Sealer(**kw)


def test_two_starts_share_one_key(tmp_path):
    path = tmp_path / "signin.key"
    sealers = [Sealer(path) for _ in range(20)]
    start = threading.Barrier(20)

    def go(s):
        start.wait()
        s.ensure()

    threads = [threading.Thread(target=go, args=(s,)) for s in sealers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(s.created for s in sealers) == 1
    sealed = sealers[0].seal("x", "user:1")
    assert all(s.open(sealed, "user:1") == "x" for s in sealers)
