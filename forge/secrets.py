"""Where an API key is kept, and why it is not kept in the configuration.

forge's INI file is the file worth committing, and the history database is the
file worth keeping forever.  An API key belongs in neither, so it goes to the
operating system's credential store when there is one and to an encrypted file
when there is not - never to plaintext, and never to a column of a database
that ``forge history`` prints.

Two backends, chosen in this order:

``keyring``
    The desktop credential store (Secret Service, kwallet, macOS Keychain).
    Imported lazily and only used once a round trip through it has been proved
    to work: a headless box often *has* the module and no daemon behind it, and
    a store that accepts a write and returns nothing on read is worse than no
    store at all.

An encrypted file
    For a headless Linux box, which is what forge actually runs on.  The
    ciphertext and the key live in two different directories, both created
    ``0700`` with the files inside them ``0600``, so a backup of one directory
    cannot carry both halves.

The cipher is built from :mod:`hashlib` alone, because forge installs from
distribution packages with nothing extra and a credential store is not a good
enough reason to add a build-time dependency on a C extension.  It is
encrypt-then-MAC over an HMAC-SHA256 keystream - the construction is
conservative and the threat it answers is a plaintext key sitting in a file
somebody later copies, not a cryptanalyst.

What this is *not*: protection against someone running as the user that owns
the key.  Nothing a single-user tool can do would be.  It is protection against
the key being readable by another account, surviving in a config backup, or
turning up in a log.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import secrets as _secrets
from pathlib import Path

from .errors import ForgeError

LOGGER = logging.getLogger(__name__)

#: The keyring service name.  Shared by every forge install for one user.
KEYRING_SERVICE = "forge"

#: Written at the top of an encrypted credential file so a future format change
#: can be told from a corrupt one.
FILE_FORMAT = "forge-secret-v1"

KEYRING = "keyring"
FILE = "encrypted file"

_KEY_BYTES = 32
_NONCE_BYTES = 16


class CredentialError(ForgeError):
    """A credential could not be stored or read back.

    Deliberately fatal rather than a :class:`~forge.errors.BookError`: silently
    carrying on without a credential means either talking to an endpoint
    unauthenticated or writing a key somewhere it should not be, and both are
    worse than stopping.
    """


# --------------------------------------------------------------------------- #
# The keyring backend
# --------------------------------------------------------------------------- #


def _keyring_module():
    """The ``keyring`` module, or None when it is not installed."""

    try:
        import keyring  # type: ignore[import-not-found]
    except Exception:
        # ImportError, but also anything keyring's own import-time backend
        # discovery raises on a box with a half-installed Secret Service.
        LOGGER.debug("keyring is not available", exc_info=True)
        return None
    return keyring


def keyring_works(name: str = "__forge_probe__") -> bool:
    """True when a value can be written to the keyring and read back.

    A probe rather than a capability check: ``keyring`` on a headless machine
    reports a backend and then fails, or quietly uses its "fail" backend, and
    the only honest way to find out is to try.
    """

    keyring = _keyring_module()
    if keyring is None:
        return False
    token = _secrets.token_hex(8)
    try:
        keyring.set_password(KEYRING_SERVICE, name, token)
        read_back = keyring.get_password(KEYRING_SERVICE, name)
    except Exception:
        LOGGER.debug("the keyring is installed but not usable", exc_info=True)
        return False
    finally:
        try:
            keyring.delete_password(KEYRING_SERVICE, name)
        except Exception:
            LOGGER.debug("could not remove the keyring probe entry", exc_info=True)
    return read_back == token


# --------------------------------------------------------------------------- #
# The encrypted-file backend
# --------------------------------------------------------------------------- #


def _derive(master: bytes, label: bytes) -> bytes:
    """One purpose-specific key from the master key.

    Separate keys for the keystream and for the tag, so that neither is ever
    used for two things.
    """

    return hmac.new(master, label, hashlib.sha256).digest()


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    """HMAC-SHA256 in counter mode, as many bytes as asked for."""

    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        counter += 1
    return bytes(out[:length])


def encrypt(master: bytes, plaintext: str) -> str:
    """Encrypt *plaintext* into the single line that is written to disk."""

    nonce = os.urandom(_NONCE_BYTES)
    data = plaintext.encode("utf-8")
    cipher = bytes(
        a ^ b for a, b in zip(data, _keystream(_derive(master, b"enc"), nonce, len(data)))
    )
    tag = hmac.new(_derive(master, b"mac"), nonce + cipher, hashlib.sha256).digest()
    return " ".join(
        (
            FILE_FORMAT,
            base64.b64encode(nonce).decode("ascii"),
            base64.b64encode(cipher).decode("ascii"),
            base64.b64encode(tag).decode("ascii"),
        )
    )


def decrypt(master: bytes, line: str) -> str:
    """Reverse :func:`encrypt`, refusing anything that does not verify."""

    parts = line.strip().split()
    if len(parts) != 4 or parts[0] != FILE_FORMAT:
        raise CredentialError("the stored credential is not in a format forge recognises")
    try:
        nonce = base64.b64decode(parts[1], validate=True)
        cipher = base64.b64decode(parts[2], validate=True)
        tag = base64.b64decode(parts[3], validate=True)
    except Exception as exc:
        raise CredentialError(f"the stored credential is corrupt: {exc}") from exc

    expected = hmac.new(_derive(master, b"mac"), nonce + cipher, hashlib.sha256).digest()
    # compare_digest, not ==: the comparison is on a value an attacker could
    # influence, and this one costs nothing.
    if not hmac.compare_digest(expected, tag):
        raise CredentialError(
            "the stored credential did not verify: the key file and the credential "
            "file do not belong together. Enter the API key again."
        )
    return bytes(
        a ^ b for a, b in zip(cipher, _keystream(_derive(master, b"enc"), nonce, len(cipher)))
    ).decode("utf-8", errors="strict")


def _restrict(path: Path, mode: int) -> None:
    """Set *path*'s permissions, complaining loudly if that cannot be done.

    A credential written with the umask the user happened to have is not
    protected, and the point at which to find out is now.
    """

    try:
        path.chmod(mode)
    except OSError as exc:
        raise CredentialError(
            f"could not restrict permissions on {path}: {exc}. forge will not "
            f"leave a credential readable by other accounts."
        ) from exc


class FileVault:
    """Credentials in an encrypted file, with the key in another directory.

    *key_path* and *directory* are deliberately two separate settings rather
    than two names in one folder: whoever copies ``~/.local/share/forge`` for a
    backup should not get both halves by accident, and keeping them apart is
    what makes that a choice rather than an oversight.
    """

    def __init__(self, directory: Path | str, key_path: Path | str) -> None:
        self.directory = Path(directory)
        self.key_path = Path(key_path)

    # ------------------------------------------------------------- the key #

    def _master(self, *, create: bool) -> bytes | None:
        if self.key_path.is_file():
            try:
                raw = self.key_path.read_text(encoding="ascii").strip()
            except OSError as exc:
                raise CredentialError(f"could not read {self.key_path}: {exc}") from exc
            try:
                key = base64.b64decode(raw, validate=True)
            except Exception as exc:
                raise CredentialError(f"{self.key_path} is not a forge key file: {exc}") from exc
            if len(key) != _KEY_BYTES:
                raise CredentialError(f"{self.key_path} is not a forge key file")
            return key

        if not create:
            return None

        key = os.urandom(_KEY_BYTES)
        try:
            self.key_path.parent.mkdir(parents=True, exist_ok=True)
            _restrict(self.key_path.parent, 0o700)
            # Exclusive create, then restrict, then write: the file must never
            # exist with default permissions while it holds the key.
            handle = os.open(str(self.key_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            # Another process got there first; read what it wrote.
            return self._master(create=False)
        except OSError as exc:
            raise CredentialError(f"could not create {self.key_path}: {exc}") from exc
        with os.fdopen(handle, "w", encoding="ascii") as stream:
            stream.write(base64.b64encode(key).decode("ascii") + "\n")
        _restrict(self.key_path, 0o600)
        LOGGER.info("created a new credential key at %s", self.key_path)
        return key

    def _path_for(self, name: str) -> Path:
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in name)
        if not safe:
            raise CredentialError("a credential needs a name")
        return self.directory / f"{safe}.enc"

    # ------------------------------------------------------------ the data #

    def set(self, name: str, value: str) -> None:
        master = self._master(create=True)
        assert master is not None
        path = self._path_for(name)
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            _restrict(self.directory, 0o700)
            temp = path.with_name(f".{path.name}.tmp")
            handle = os.open(str(temp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(handle, "w", encoding="ascii") as stream:
                stream.write(encrypt(master, value) + "\n")
            _restrict(temp, 0o600)
            os.replace(temp, path)
        except CredentialError:
            raise
        except OSError as exc:
            raise CredentialError(f"could not write {path}: {exc}") from exc

    def get(self, name: str) -> str | None:
        path = self._path_for(name)
        if not path.is_file():
            return None
        master = self._master(create=False)
        if master is None:
            raise CredentialError(
                f"{path} holds a credential but its key file {self.key_path} is "
                f"gone. Enter the API key again."
            )
        try:
            line = path.read_text(encoding="ascii")
        except OSError as exc:
            raise CredentialError(f"could not read {path}: {exc}") from exc
        return decrypt(master, line)

    def delete(self, name: str) -> bool:
        path = self._path_for(name)
        try:
            existed = path.is_file()
            path.unlink(missing_ok=True)
        except OSError as exc:
            raise CredentialError(f"could not remove {path}: {exc}") from exc
        return existed


# --------------------------------------------------------------------------- #
# The store the rest of forge talks to
# --------------------------------------------------------------------------- #


class CredentialStore:
    """One credential store, whichever backend is actually available.

    The backend is decided once per store and remembered, because the keyring
    probe is a round trip through a desktop daemon and the settings screen asks
    which backend is in use every time it repaints.
    """

    def __init__(
        self,
        directory: Path | str,
        key_path: Path | str,
        *,
        prefer_keyring: bool = True,
    ) -> None:
        self.vault = FileVault(directory, key_path)
        self._prefer_keyring = prefer_keyring
        self._backend: str | None = None

    @property
    def backend(self) -> str:
        if self._backend is None:
            self._backend = KEYRING if self._prefer_keyring and keyring_works() else FILE
            LOGGER.debug("credential backend: %s", self._backend)
        return self._backend

    def describe(self) -> str:
        """One line for the settings screen, naming where a key would go."""

        if self.backend == KEYRING:
            return "the desktop credential store (keyring)"
        return f"an encrypted file in {self.vault.directory} (key in {self.vault.key_path})"

    def set(self, name: str, value: str) -> None:
        if not value:
            raise CredentialError("refusing to store an empty credential")
        if self.backend == KEYRING:
            keyring = _keyring_module()
            assert keyring is not None
            try:
                keyring.set_password(KEYRING_SERVICE, name, value)
                return
            except Exception as exc:
                # No silent fall-through to the file: which store holds the key
                # decides who can read it, and that is not a detail to decide
                # behind the user's back.
                raise CredentialError(f"the credential store refused the key: {exc}") from exc
        self.vault.set(name, value)

    def get(self, name: str) -> str | None:
        if self.backend == KEYRING:
            keyring = _keyring_module()
            assert keyring is not None
            try:
                return keyring.get_password(KEYRING_SERVICE, name) or None
            except Exception as exc:
                raise CredentialError(f"could not read the key from the credential store: {exc}") from exc
        return self.vault.get(name)

    def delete(self, name: str) -> bool:
        if self.backend == KEYRING:
            keyring = _keyring_module()
            assert keyring is not None
            try:
                keyring.delete_password(KEYRING_SERVICE, name)
                return True
            except Exception:
                LOGGER.debug("no keyring entry for %s to delete", name, exc_info=True)
                return False
        return self.vault.delete(name)

    def has(self, name: str) -> bool:
        """True when a credential is stored, without decrypting it.

        Used by the settings screen, which shows whether a key is set and never
        shows the key.
        """

        try:
            return bool(self.get(name))
        except CredentialError:
            # A credential that cannot be read is still one that is there, and
            # saying so is what makes "replace it" the obvious next step.
            return True
