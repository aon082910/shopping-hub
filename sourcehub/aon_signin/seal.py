"""Optional part (2.1): authenticator secrets at rest (S-2FA-2, S-2FA-9). Port of go/signin/seal.go.

Not imported by the package itself: an app with a second step writes `from .aon_signin.seal import Sealer`
and adds `cryptography` to its requirements. Nothing else in the module needs that package.
"""

from __future__ import annotations

import base64
import binascii
import os
import secrets
import threading
import time
from pathlib import Path

# The key file's name in a new app. An app that already has a key file under another name keeps that name: a
# renamed or new key cannot open the secrets sealed with the old one.
KEY_FILE_NAME = "signin.key"
KEY_BYTES = 32  # AES-256; also the size of the key file
_NONCE, _TAG = 12, 16


def key_path(setting: str | os.PathLike | None, data_dir: str | os.PathLike, name: str = KEY_FILE_NAME) -> Path:
    """Where the key file is: setting (the app's own setting for another path) if it is not empty, else name
    in data_dir. An app with an older key file passes that file's name."""
    s = str(setting or "").strip()
    return Path(s) if s else Path(data_dir) / (name or KEY_FILE_NAME)


class Sealer:
    """AES-256-GCM with a key in its own file, or with a 32-byte key the app already holds (Sealer(key=...)).
    Thread-safe. Without the `cryptography` package the constructor raises ImportError, so an app finds out
    at start, not at the first secret."""

    def __init__(self, path: str | os.PathLike | None = None, *, key: bytes | None = None) -> None:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        self._aesgcm, self._invalid = AESGCM, InvalidTag
        if (path is None) == (key is None):
            raise ValueError("Sealer needs a key file path or a key")
        if key is not None and len(key) != KEY_BYTES:
            raise ValueError(f"the key must be {KEY_BYTES} bytes, not {len(key)}")
        self.path = Path(path) if path is not None else None
        self.created = False  # True after ensure() made a new key file
        self._key = bytes(key) if key is not None else None
        self._lock = threading.Lock()

    def ensure(self) -> bool:
        """Read the key file, or make it with a random key (exclusive create, mode 0600) if it does not
        exist. Returns True when it was made: log that ("back it up with the data"); if the app already has
        sealed secrets, the old key file is missing and they cannot be opened. Call it when the server
        starts, never in a command such as reset-password: a command run as root would leave a key file
        the server cannot read. A file that is not 32 bytes raises ValueError and is never replaced."""
        self._get(create=True)
        return self.created

    def _read(self) -> bytes:
        # Another process may have made the file and not written it yet: give it a moment.
        for attempt in range(21):
            data = self.path.read_bytes()
            if len(data) == KEY_BYTES:
                return data
            if len(data) > KEY_BYTES or attempt == 20:
                break
            time.sleep(0.05)
        raise ValueError(f"{self.path} is not a {KEY_BYTES}-byte key file")

    def _make(self) -> bytes:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        except FileExistsError:  # another process made it meanwhile
            return self._read()
        key = secrets.token_bytes(KEY_BYTES)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(key)
                f.flush()
                os.fsync(f.fileno())
        except OSError:
            self.path.unlink(missing_ok=True)
            raise
        self.created = True
        return key

    def _get(self, create: bool) -> bytes | None:
        with self._lock:
            if self._key is None:
                try:
                    self._key = self._read()
                except FileNotFoundError:
                    if not create:
                        return None
                    self._key = self._make()
            return self._key

    def seal(self, text: str, account: str) -> str:
        """Encrypt text for one account: standard base64 of nonce, ciphertext and tag. account is the
        associated data: use "user:" plus the account's id, which never changes (an app that already seals
        with another value keeps it). A sealed text copied to another account does not open."""
        return self._seal(secrets.token_bytes(_NONCE), text, account)

    def _seal(self, nonce: bytes, text: str, account: str) -> str:
        if not account:
            raise ValueError("seal needs an account")
        sealed = self._aesgcm(self._get(create=True)).encrypt(nonce, text.encode("utf-8"), account.encode("utf-8"))
        return base64.b64encode(nonce + sealed).decode("ascii")

    def open(self, sealed: str | None, account: str) -> str | None:
        """The text given to seal, or None: no key file, another key or account, or a changed value. An empty
        account opens texts an app sealed before 2.1 without associated data. Remove an app's own prefix
        ("gcm1:") first."""
        try:
            raw = base64.b64decode(sealed or "", validate=True)
        except (binascii.Error, ValueError):
            return None
        if len(raw) < _NONCE + _TAG:
            return None
        key = self._get(create=False)
        if key is None:
            return None
        try:
            return self._aesgcm(key).decrypt(raw[:_NONCE], raw[_NONCE:], account.encode("utf-8")).decode("utf-8")
        except (self._invalid, UnicodeDecodeError):
            return None
