"""Credential vault for browser sign-in, encrypted at rest.

The model never sees a stored secret. It names a credential and an
origin; the runtime asks the human for an exact approval bound to
that origin and name only; the browser tool then reads the secret
from this vault and types it into the page. The secret itself never
enters an approval key, card, log, event, or tool result.

Storage is one JSON file in the profile home (``<styx_home>/
vault.json``, mode 0600 where the platform supports it). Only the
credential name and origin are plaintext metadata, so ``styx vault
list`` works without unlocking. The username and secret are
encrypted per entry.

Crypto is stdlib only, because the core has no dependencies:
scrypt derives separate encryption and MAC keys from the operator
passphrase, entries are encrypted with an HMAC-SHA256 counter-mode
keystream (unique random nonce per entry) and authenticated
encrypt-then-MAC with HMAC-SHA256, verified in constant time
before any decryption. A wrong passphrase fails the MAC on the
verifier entry, never a partial decrypt.

The passphrase comes from the operator, never from a workspace:
the environment variable named by ``vault_passphrase_env``
(default STYX_VAULT_PASSPHRASE), a passphrase file named by
``vault_passphrase_file`` / STYX_VAULT_PASSPHRASE_FILE (refused on
POSIX when group or other can read it), or the OS keychain where a
lookup command exists (macOS ``security``, Linux ``secret-tool``;
service ``styx-vault``). Untrusted workspace settings cannot set
any of these (see settings.UNTRUSTED_BLOCKED_KEYS). When nothing
is configured the vault says so plainly instead of inventing a key.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import urllib.parse
from contextlib import contextmanager
from datetime import datetime, timezone

from styx_harness.jsonfile import atomic_write_json

VAULT_FILENAME = "vault.json"
DEFAULT_PASSPHRASE_ENV = "STYX_VAULT_PASSPHRASE"
PASSPHRASE_FILE_ENV = "STYX_VAULT_PASSPHRASE_FILE"
KEYCHAIN_SERVICE = "styx-vault"
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_VERIFIER_PLAINTEXT = b"styx-vault-verifier-v1"
# scrypt work factors: ~64 MiB, interactive-login grade. Stored in
# the file so a future bump stays readable.
_SCRYPT_N = 2 ** 15
_SCRYPT_R = 8
_SCRYPT_P = 1


class VaultError(Exception):
    """Structured vault failure. kind is machine-readable.

    Messages never contain a secret or the passphrase.
    """

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message


def normalize_origin(origin: str) -> str:
    """Canonical https origin, or VaultError.

    Credentials bind to one exact origin: no wildcards, no paths,
    no userinfo. Plain http is allowed only for loopback
    development, matching the browser tool's private-host stance.
    """
    raw = str(origin or "").strip()
    if not raw:
        raise VaultError("invalid_origin", "origin must be non-empty")
    if "://" not in raw:
        raw = "https://" + raw
    parsed = urllib.parse.urlparse(raw)
    host = (parsed.hostname or "").lower()
    if not host or parsed.username or parsed.password:
        raise VaultError(
            "invalid_origin",
            "origin must be a plain https origin like "
            "https://example.com (no userinfo): %s" % origin)
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise VaultError(
            "invalid_origin",
            "origin must not carry a path, query, or fragment: %s"
            % origin)
    loopback = host in ("localhost", "127.0.0.1", "::1") \
        or host.endswith(".localhost")
    if parsed.scheme == "http" and not loopback:
        raise VaultError(
            "invalid_origin",
            "credentials bind to https origins only (http is allowed "
            "for loopback development): %s" % origin)
    if parsed.scheme not in ("https", "http"):
        raise VaultError(
            "invalid_origin",
            "origin scheme must be https: %s" % origin)
    display_host = "[%s]" % host if ":" in host else host
    result = "%s://%s" % (parsed.scheme, display_host)
    if parsed.port:
        result += ":%d" % parsed.port
    return result


def validate_name(name: str) -> str:
    name = str(name or "").strip()
    if not _NAME_RE.match(name):
        raise VaultError(
            "invalid_name",
            "credential name must be 1-64 chars of letters, digits, "
            "dot, dash, or underscore, starting alphanumeric")
    return name


# -- passphrase resolution --------------------------------------------

def _keychain_passphrase() -> str:
    """OS keychain lookup where a command exists, else "".

    The value is captured, never printed or logged. A missing tool
    or missing entry is an honest empty result, not an error: the
    caller reports every source it tried.
    """
    try:
        if sys.platform == "darwin" and shutil.which("security"):
            argv = ["security", "find-generic-password",
                    "-s", KEYCHAIN_SERVICE, "-w"]
        elif sys.platform.startswith("linux") \
                and shutil.which("secret-tool"):
            argv = ["secret-tool", "lookup",
                    "service", KEYCHAIN_SERVICE]
        else:
            return ""
        result = subprocess.run(argv, capture_output=True, text=True,
                                timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if result.returncode != 0:
        return ""
    return (result.stdout or "").strip("\n").rstrip("\r")


def resolve_passphrase(passphrase_env: str = "",
                       passphrase_file: str = "",
                       environ=None) -> str:
    """Operator passphrase from env, file, or OS keychain.

    Raises VaultError("vault_locked") naming every source checked
    when none yields a passphrase.
    """
    env = os.environ if environ is None else environ
    env_name = str(passphrase_env or "").strip() \
        or DEFAULT_PASSPHRASE_ENV
    value = env.get(env_name, "")
    if value:
        return value
    file_path = str(passphrase_file or "").strip() \
        or env.get(PASSPHRASE_FILE_ENV, "").strip()
    if file_path:
        file_path = os.path.abspath(os.path.expanduser(file_path))
        try:
            mode = stat.S_IMODE(os.stat(file_path).st_mode)
        except OSError as exc:
            raise VaultError(
                "vault_locked",
                "vault passphrase file is not readable: %s (%s)"
                % (file_path, exc.strerror or exc))
        if os.name != "nt" and mode & 0o077:
            raise VaultError(
                "vault_locked",
                "vault passphrase file %s is readable by group or "
                "other (mode %03o); chmod 600 it first"
                % (file_path, mode))
        try:
            with open(file_path, "r", encoding="utf-8") as handle:
                value = handle.read().strip("\n").rstrip("\r")
        except OSError as exc:
            raise VaultError(
                "vault_locked",
                "vault passphrase file is not readable: %s (%s)"
                % (file_path, exc.strerror or exc))
        if value:
            return value
        raise VaultError(
            "vault_locked",
            "vault passphrase file %s is empty" % file_path)
    value = _keychain_passphrase()
    if value:
        return value
    raise VaultError(
        "vault_locked",
        "vault is locked: set %s, point %s (or "
        "vault_passphrase_file) at a chmod-600 passphrase file, or "
        "store the passphrase in the OS keychain under service %r"
        % (env_name, PASSPHRASE_FILE_ENV, KEYCHAIN_SERVICE))


# -- authenticated encryption (stdlib) ---------------------------------

def _derive_keys(passphrase: str, salt: bytes, n: int, r: int,
                 p: int) -> tuple[bytes, bytes]:
    material = hashlib.scrypt(
        passphrase.encode("utf-8"), salt=salt, n=n, r=r, p=p,
        dklen=64, maxmem=256 * 1024 * 1024)
    return material[:32], material[32:]


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hmac.new(
            enc_key, nonce + counter.to_bytes(8, "big"),
            hashlib.sha256).digest()
        counter += 1
    return bytes(out[:length])


def _encrypt(enc_key: bytes, mac_key: bytes, context: bytes,
             plaintext: bytes) -> dict:
    nonce = os.urandom(16)
    stream = _keystream(enc_key, nonce, len(plaintext))
    ciphertext = bytes(a ^ b for a, b in zip(plaintext, stream))
    tag = hmac.new(mac_key, context + b"\x00" + nonce + ciphertext,
                   hashlib.sha256).digest()
    return {
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
        "tag": base64.b64encode(tag).decode("ascii"),
    }


def _decrypt(enc_key: bytes, mac_key: bytes, context: bytes,
             blob: dict) -> bytes:
    try:
        nonce = base64.b64decode(blob["nonce"], validate=True)
        ciphertext = base64.b64decode(blob["ciphertext"], validate=True)
        tag = base64.b64decode(blob["tag"], validate=True)
    except (KeyError, TypeError, ValueError):
        raise VaultError("vault_corrupt",
                         "vault entry is malformed; refusing to "
                         "decrypt")
    expected = hmac.new(mac_key, context + b"\x00" + nonce + ciphertext,
                        hashlib.sha256).digest()
    if not hmac.compare_digest(expected, tag):
        raise VaultError(
            "vault_locked",
            "vault unlock failed: wrong passphrase or the vault "
            "file was tampered with")
    stream = _keystream(enc_key, nonce, len(ciphertext))
    return bytes(a ^ b for a, b in zip(ciphertext, stream))


def _entry_context(name: str, origin: str) -> bytes:
    # Binding the MAC to name+origin stops an entry being copied
    # under a different name or origin in the file.
    return ("styx-vault-entry\x00%s\x00%s" % (name, origin)).encode()


class Vault:
    """Encrypted credential store in one profile home."""

    def __init__(self, styx_home: str, passphrase: str = "",
                 passphrase_env: str = "", passphrase_file: str = ""):
        if not str(styx_home or "").strip():
            raise VaultError(
                "vault_unconfigured",
                "no profile home configured for the vault")
        self.home = os.path.abspath(os.path.expanduser(str(styx_home)))
        self.path = os.path.join(self.home, VAULT_FILENAME)
        self._passphrase = passphrase
        self._passphrase_env = passphrase_env
        self._passphrase_file = passphrase_file

    # -- file handling ---------------------------------------------------

    def _load(self) -> dict | None:
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise VaultError(
                "vault_corrupt",
                "vault file %s cannot be read as JSON (%s); "
                "refusing to overwrite it" % (self.path, exc))
        if not isinstance(data, dict) \
                or data.get("version") != 1 \
                or not isinstance(data.get("entries"), list):
            raise VaultError(
                "vault_corrupt",
                "vault file %s has an unknown format; refusing to "
                "use or overwrite it" % self.path)
        return data

    # Lock tuning: one add/remove holds the lock for a scrypt
    # unlock plus one atomic write (well under a second at the
    # stored work factors), so a lock older than the stale bound
    # belongs to a dead holder and is stolen; waiters give up
    # shortly after that bound instead of hanging forever.
    _LOCK_STALE_SECONDS = 30.0
    _LOCK_TIMEOUT_SECONDS = 35.0

    @contextmanager
    def _locked(self):
        """Inter-process lock around load-modify-save.

        Reproduced defect: concurrent `vault add` processes each
        loaded, appended their entry, and saved over each other;
        1 of 6 entries survived. A sidecar lockfile created with
        O_EXCL serializes writers across processes (a threading
        lock cannot), and callers reload under it so each writer
        builds on the previous writer's committed file. Stale
        handling is by lockfile age only: pid liveness checks are
        not portable (os.kill semantics differ on Windows).
        """
        os.makedirs(self.home, exist_ok=True)
        lock_path = self.path + ".lock"
        deadline = time.monotonic() + self._LOCK_TIMEOUT_SECONDS
        fd = None
        while fd is None:
            try:
                fd = os.open(lock_path,
                             os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                             0o600)
            except FileExistsError:
                try:
                    age = time.time() - os.stat(lock_path).st_mtime
                except OSError:
                    continue  # holder released it; retry create
                if age > self._LOCK_STALE_SECONDS:
                    try:
                        os.unlink(lock_path)
                    except OSError:
                        pass
                    continue
                if time.monotonic() >= deadline:
                    raise VaultError(
                        "vault_busy",
                        "vault %s is locked by another process "
                        "(%s); retry in a moment"
                        % (self.path, lock_path))
                time.sleep(0.02)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("%d\n" % os.getpid())
            yield
        finally:
            try:
                os.unlink(lock_path)
            except OSError:
                pass

    def _save(self, data: dict) -> None:
        os.makedirs(self.home, exist_ok=True)
        if os.name != "nt":
            try:
                os.chmod(self.home, 0o700)
            except OSError:
                pass
        # Unique mkstemp temp (the old per-pid name let concurrent
        # writers clobber one temp file), fsync, replace, 0600.
        atomic_write_json(self.path, data, mode=0o600)

    def _keys(self, data: dict) -> tuple[bytes, bytes]:
        passphrase = self._passphrase or resolve_passphrase(
            self._passphrase_env, self._passphrase_file)
        kdf = data.get("kdf") or {}
        try:
            salt = base64.b64decode(kdf["salt"], validate=True)
            n, r, p = int(kdf["n"]), int(kdf["r"]), int(kdf["p"])
        except (KeyError, TypeError, ValueError):
            raise VaultError("vault_corrupt",
                             "vault KDF parameters are malformed")
        if n < 2 ** 12 or n > 2 ** 20 or r < 1 or r > 32 \
                or p < 1 or p > 16:
            raise VaultError("vault_corrupt",
                             "vault KDF parameters are out of range")
        return _derive_keys(passphrase, salt, n, r, p)

    def _unlock(self, data: dict) -> tuple[bytes, bytes]:
        enc_key, mac_key = self._keys(data)
        verifier = data.get("verifier") or {}
        plaintext = _decrypt(enc_key, mac_key, b"styx-vault-verifier",
                             verifier)
        if not hmac.compare_digest(plaintext, _VERIFIER_PLAINTEXT):
            raise VaultError(
                "vault_locked",
                "vault unlock failed: wrong passphrase or the "
                "vault file was tampered with")
        return enc_key, mac_key

    def _new_data(self) -> tuple[dict, bytes, bytes]:
        passphrase = self._passphrase or resolve_passphrase(
            self._passphrase_env, self._passphrase_file)
        salt = os.urandom(16)
        enc_key, mac_key = _derive_keys(
            passphrase, salt, _SCRYPT_N, _SCRYPT_R, _SCRYPT_P)
        data = {
            "version": 1,
            "kdf": {"name": "scrypt",
                    "salt": base64.b64encode(salt).decode("ascii"),
                    "n": _SCRYPT_N, "r": _SCRYPT_R, "p": _SCRYPT_P},
            "verifier": _encrypt(enc_key, mac_key,
                                 b"styx-vault-verifier",
                                 _VERIFIER_PLAINTEXT),
            "entries": [],
        }
        return data, enc_key, mac_key

    # -- public API --------------------------------------------------------

    def exists(self) -> bool:
        return os.path.isfile(self.path)

    def list_entries(self) -> list[dict]:
        """Name and origin only; never needs the passphrase."""
        data = self._load()
        if data is None:
            return []
        out = []
        for entry in data["entries"]:
            if isinstance(entry, dict) and entry.get("name"):
                out.append({
                    "name": str(entry["name"]),
                    "origin": str(entry.get("origin", "")),
                    "updated_at": str(entry.get("updated_at", "")),
                })
        out.sort(key=lambda item: item["name"])
        return out

    def add(self, name: str, origin: str, secret: str,
            username: str = "") -> dict:
        name = validate_name(name)
        origin = normalize_origin(origin)
        if not secret:
            raise VaultError("invalid_secret",
                             "secret must be non-empty")
        # Reload under the inter-process lock: loading before it
        # is the lost-update race (see _locked).
        with self._locked():
            data = self._load()
            if data is None:
                data, enc_key, mac_key = self._new_data()
            else:
                enc_key, mac_key = self._unlock(data)
            payload = json.dumps(
                {"username": str(username or ""),
                 "secret": str(secret)},
                sort_keys=True).encode("utf-8")
            record = {
                "name": name,
                "origin": origin,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "blob": _encrypt(enc_key, mac_key,
                                 _entry_context(name, origin), payload),
            }
            entries = [e for e in data["entries"]
                       if not (isinstance(e, dict)
                               and e.get("name") == name)]
            entries.append(record)
            data["entries"] = entries
            self._save(data)
        return {"name": name, "origin": origin}

    def remove(self, name: str) -> bool:
        name = validate_name(name)
        with self._locked():
            data = self._load()
            if data is None:
                return False
            # Unlock first: removing entries is a write to the
            # vault and must not happen under a wrong passphrase.
            self._unlock(data)
            entries = [e for e in data["entries"]
                       if not (isinstance(e, dict)
                               and e.get("name") == name)]
            if len(entries) == len(data["entries"]):
                return False
            data["entries"] = entries
            self._save(data)
            return True

    def get(self, name: str, origin: str) -> dict:
        """Decrypted {username, secret} for one exact name+origin.

        Callers must keep the result out of logs, events, approval
        cards, and tool results. The browser fill path is the only
        intended consumer inside the harness.
        """
        name = validate_name(name)
        origin = normalize_origin(origin)
        data = self._load()
        if data is None:
            raise VaultError(
                "credential_not_found",
                "no credential %r in the vault; add one with "
                "`styx vault add %s --origin %s`"
                % (name, name, origin))
        record = None
        for entry in data["entries"]:
            if isinstance(entry, dict) and entry.get("name") == name:
                record = entry
                break
        if record is None:
            raise VaultError(
                "credential_not_found",
                "no credential %r in the vault; add one with "
                "`styx vault add %s --origin %s`"
                % (name, name, origin))
        if str(record.get("origin", "")) != origin:
            raise VaultError(
                "origin_mismatch",
                "credential %r is bound to %s, not %s; refusing "
                "to fill" % (name, record.get("origin", ""), origin))
        enc_key, mac_key = self._unlock(data)
        plaintext = _decrypt(enc_key, mac_key,
                             _entry_context(name, origin),
                             record.get("blob") or {})
        try:
            payload = json.loads(plaintext.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise VaultError("vault_corrupt",
                             "vault entry %r did not decrypt to "
                             "valid data" % name)
        return {"username": str(payload.get("username", "")),
                "secret": str(payload.get("secret", ""))}
