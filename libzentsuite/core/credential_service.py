"""CredentialService — encrypted credential storage (spec §12-§14).

Threat model (honest, spec §44):
* DB file stolen/copied       -> attacker sees Fernet CIPHERTEXT only; the
                                 key never lives in the database.
* Running process compromised -> plaintext credentials may exist in
                                 memory; encryption-at-rest does NOT
                                 protect against this.
* Dashboard compromised       -> severe by design (it manages accounts);
                                 credential routes therefore REQUIRE
                                 DASHBOARD_TOKEN auth, and the bind stays
                                 127.0.0.1 by default.

Key management (spec §12): ``LZ_MASTER_KEY`` env (urlsafe base64 Fernet
key) when set; otherwise a generated key file at ``state/credentials.key``
(chmod 0600, outside the DB, gitignored via state/). Losing the key means
re-entering credentials — by design (no recoverable plaintext anywhere).

Crypto: ``cryptography.fernet.MultiFernet``-compatible single Fernet
(AES-128-CBC + HMAC-SHA256, established library — nothing homemade).

Precedence on credential resolution (spec §17):
    DB credential exists        -> use it
    DB absent, .env has token   -> legacy fallback (never overwrites DB)
    neither                     -> MISSING_CREDENTIAL
The .env import command is EXPLICIT and one-shot per account.
"""

from __future__ import annotations

import contextlib
import logging
import os
from pathlib import Path
from typing import Any, TypedDict

from cryptography.fernet import Fernet, InvalidToken

from .errors import CredentialsError

LOG = logging.getLogger("libzent.credentials")

KEY_ENV = "LZ_MASTER_KEY"
DEFAULT_KEY_PATH = Path("state/credentials.key")


class EnvImportReport(TypedDict):
    """Result shape of :meth:`CredentialService.import_from_env`."""

    imported: list[str]
    skipped: list[str]
    failed: dict[str, str]


class CredentialService:
    """Encrypt-at-rest credential storage over the credentials repository."""

    def __init__(self, repository: Any | None = None, key_path: Path | str | None = None) -> None:
        self._repo = repository
        self._key_path = Path(key_path) if key_path is not None else DEFAULT_KEY_PATH
        self._fernet: Fernet | None = None
        self._memory: dict[str, str] = {}  # runtime cache: account -> plaintext (§14)
        self._runtime_sources: dict[str, str] = {}  # account -> "db" | "env"
        self._db_accounts: set[str] = set()  # accounts with a stored credential
        self._delete_generation: int = 0  # PHASE-4 await-race guard (S5-L1)
        # PER-ACCOUNT deletion generations (review finding #4): the single
        # service-wide counter let delete('B') mid-store('A') trigger A's
        # tombstone — deleting A's newly written ciphertext. Keyed by
        # account so only the account that was ACTUALLY deleted
        # invalidates an in-flight store/resolve.
        self._delete_gens: dict[str, int] = {}
        #: True once refresh() read the stored-account list: distinguishes
        #: "no credentials stored" (empty set, KNOWN) from "not looked yet"
        self._db_accounts_known = False

    async def refresh(self) -> None:
        """Re-read the stored-credential account list (boot/status display)."""
        if self._repo is not None:
            self._db_accounts = set(await self._repo.accounts_with_credential())
            self._db_accounts_known = True

    # ------------------------------------------------------------------ key
    def _load_or_create_key(self) -> bytes:
        """Master key: LZ_MASTER_KEY env > key file (created on first run)."""
        env_key = os.environ.get(KEY_ENV, "").strip()
        if env_key:
            try:
                Fernet(env_key.encode())
                return env_key.encode()
            except Exception as exc:
                raise CredentialsError(
                    f"{KEY_ENV} is set but not a valid Fernet key "
                    "(generate one: python -c 'from cryptography.fernet import "
                    "Fernet; print(Fernet.generate_key().decode())')"
                ) from exc
        key = self._read_key_file()
        if key:
            return key
        key = Fernet.generate_key()
        self._key_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            # created 0600 ATOMICALLY (write_text + chmod left a window in
            # which the key was world-readable) and O_EXCL so two processes
            # booting together can never overwrite each other's key
            fd = self._create_key_file()
        except FileExistsError as exc:
            existing = self._read_key_file()
            if existing:
                return existing
            if not self._empty_keyfile_safe_to_heal():
                raise CredentialsError(
                    f"credential key file {self._key_path} exists but is empty"
                ) from exc
            # a crash between the O_EXCL create and the write left an EMPTY
            # file; when nothing was ever encrypted with the lost key it
            # guarded nothing — regenerate it instead of failing every boot
            LOG.warning(
                "credential key file %s is empty and no credentials are "
                "stored; regenerating (a crash likely interrupted key "
                "creation)",
                self._key_path,
            )
            try:
                self._key_path.unlink()
                fd = self._create_key_file()
            except FileExistsError:
                existing = self._read_key_file()  # a racing process won
                if existing:
                    return existing
                raise CredentialsError(
                    f"credential key file {self._key_path} exists but is empty"
                ) from None
            except OSError as exc:
                raise CredentialsError(
                    f"credential key file {self._key_path} exists but is "
                    f"empty and could not be regenerated: {exc}"
                ) from exc
        with os.fdopen(fd, "wb") as fh:
            fh.write(key)
        LOG.info(
            "generated new credential master key at %s "
            "(lose it and stored credentials must be re-entered)",
            self._key_path,
        )
        return key

    def _create_key_file(self) -> int:
        """Open the key file for exclusive creation (0600); fd or FileExistsError."""
        return os.open(str(self._key_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)

    def _empty_keyfile_safe_to_heal(self) -> bool:
        """An empty key file may be regenerated only when we KNOW nothing
        was encrypted yet (no repository, or a refresh saw zero stored
        credentials) — otherwise the original key may exist in a backup
        and failing loudly is the recoverable path."""
        return self._repo is None or (self._db_accounts_known and not self._db_accounts)

    def _read_key_file(self) -> bytes | None:
        """The stored key (stripped) or None when absent/blank.

        FINAL-PHASE (F7): a pre-existing key with loose permissions is
        tightened to 0600 on read (mirrors what Database.connect does for
        the DB file — creation was already 0600 via O_EXCL).
        """
        if not self._key_path.is_file():
            return None
        try:
            text = self._key_path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as exc:
            raise CredentialsError(
                f"credential key file {self._key_path} is unreadable: {exc}"
            ) from exc
        # FINAL-PHASE (F7): tighten to 0600 on read (creation was 0600 via
        # O_EXCL; a later chmod/restore that loosened it gets FIXED here),
        # and warn when it could not be tightened (POSIX-only; skipped
        # silently elsewhere) — group/world read on a master key is bad
        with contextlib.suppress(OSError, NotImplementedError):
            os.chmod(self._key_path, 0o600)
        try:
            mode = os.stat(self._key_path).st_mode & 0o777
            if mode & 0o077:
                LOG.warning(
                    "credential key file %s has loose permissions (%04o; "
                    "expected 0600) — tighten it: chmod 600 %s",
                    self._key_path,
                    mode,
                    self._key_path,
                )
        except OSError:
            pass  # stat raced a delete: the read above already succeeded
        return text.encode() if text else None

    async def _probe_decrypt(self) -> str | None:
        """FINAL-PHASE (F7): boot canary — decrypt ONE stored ciphertext.

        Converts the silent-at-boot / late-per-account failure mode (key
        lost/replaced, every account failing at first resolve) into one
        explicit boot warning. Never raises; touches nothing on success.
        Returns None when nothing is wrong (or there is nothing to
        probe); otherwise the one-line failure — the boot security audit
        turns it into a queryable finding, the log line stays the
        boot-time signal.
        """
        if self._repo is None or not self._db_accounts:
            return None
        try:
            account = sorted(self._db_accounts)[0]
            ciphertext = await self._repo.load(account)
            if ciphertext is None:
                return None
            self.fernet.decrypt(ciphertext)  # raises InvalidToken on mismatch
        except CredentialsError as exc:
            # master-key LOAD failure (invalid LZ_MASTER_KEY / corrupt key
            # file — the fernet property raises before any decrypt): key
            # misconfiguration must be VISIBLE at boot, not silent
            return self._canary_warning(
                f"credential master key could not be loaded ({type(exc).__name__}: {exc}) — "
                "every stored credential will fail to decrypt until the key is fixed"
            )
        except InvalidToken:
            return self._canary_warning(
                f"master key does not decrypt the stored credentials "
                f"({len(self._db_accounts)} account(s)) — they were stored "
                f"under a different key; re-enter them via the dashboard/CLI"
            )
        except Exception as exc:
            return self._canary_warning(
                f"boot decrypt canary failed unexpectedly ({type(exc).__name__}: {exc})"
            )
        return None

    def _canary_warning(self, sentence: str) -> str:
        """Log and return the probe's one-line failure: the log line is
        the boot-time signal, the return value is what the boot security
        audit persists as a finding."""
        LOG.warning("%s", sentence)
        return sentence

    @property
    def fernet(self) -> Fernet:
        """Lazily-initialized cipher (created on first use, not at boot)."""
        if self._fernet is None:
            key = self._load_or_create_key()
            try:
                self._fernet = Fernet(key)
            except Exception as exc:  # corrupt/truncated key file
                raise CredentialsError(
                    f"credential master key in {self._key_path} is not a "
                    "valid Fernet key (corrupt file? restore it, or delete "
                    "it and re-enter the stored credentials)"
                ) from exc
        return self._fernet

    # ------------------------------------------------------------ storage
    async def store(self, account: str, token: str) -> None:
        """Encrypt + persist a credential and cache it for runtime use.

        No network activity — saving is always separate from connecting
        (spec §16). Plaintext exists only in the runtime cache and the
        caller's argument; the repository receives ciphertext only.
        """
        token = (token or "").strip()
        if not token:
            raise CredentialsError("credential value must not be empty")
        ciphertext = self.fernet.encrypt(token.encode())
        if self._repo is not None:
            del_gen = self._delete_gens.get(account, 0)
            await self._repo.store(account, ciphertext)
            if self._delete_gens.get(account, 0) != del_gen:
                # PHASE-4 (S5-L1): THIS account's credential was DELETED
                # while we were parked on the repo write — writing the
                # caches now would poison memory with a token the
                # operator just removed (mirror of the resolve() guard).
                # The repo UPSERT may still have committed AFTER the
                # delete — tombstone it or a later resolve() would
                # resurrect the deleted token from SQLite.
                with contextlib.suppress(Exception):
                    await self._repo.delete(account)
                return
            self._db_accounts.add(account)
        self._memory[account] = token
        self._runtime_sources[account] = "db"

    async def resolve(self, account: str) -> str | None:
        """Runtime resolution — DATABASE ONLY (no .env fallback).

        The decrypted credential comes exclusively from the encrypted
        credentials table. No environment-variable account-token
        convention exists at runtime; .env tokens enter only through
        the EXPLICIT one-shot ``import_from_env`` migration command.
        """
        cached = self._memory.get(account)
        if cached is not None:
            return cached
        if self._repo is not None and account not in self._db_accounts:
            # unknown name: one list query keeps status() truthful — a
            # nicety that must not fail resolution
            with contextlib.suppress(Exception):
                await self.refresh()
        if self._repo is not None:
            del_gen = self._delete_gens.get(account, 0)
            ciphertext = await self._repo.load(account)
            if ciphertext is not None:
                try:
                    token = self.fernet.decrypt(ciphertext).decode()
                except InvalidToken as exc:
                    raise CredentialsError(
                        f"stored credential for {account!r} cannot be "
                        "decrypted (master key changed? re-enter it)"
                    ) from exc
                if self._delete_gens.get(account, 0) != del_gen:
                    # PHASE-4 (S5-L1): the account's credential was DELETED
                    # while we were parked on the repo load — do not
                    # re-cache the plaintext for the rest of the process.
                    return token
                fresher = self._memory.get(account)
                if fresher is not None:
                    # a store() landed while we were parked on the repo
                    # load: the ciphertext we read is the OLD token —
                    # never overwrite the rotated one in memory
                    return fresher
                self._memory[account] = token
                self._runtime_sources[account] = "db"
                return token
        return None

    async def delete(self, account: str) -> bool:
        """Remove the stored credential + cached plaintext.

        Memory caches are cleared FIRST: a DB failure mid-delete must not
        leave the plaintext token cached for the rest of the process.
        """
        self._memory.pop(account, None)
        self._runtime_sources.pop(account, None)
        self._db_accounts.discard(account)
        self._delete_generation += 1  # PHASE-4 (S5-L1): invalidate in-flight
        # resolves so a parked repo load cannot re-cache the plaintext —
        # and bump THIS account's generation so in-flight stores/resolves
        # for OTHER accounts are untouched (review finding #4)
        self._delete_gens[account] = self._delete_gens.get(account, 0) + 1
        existed = await self._repo.delete(account) if self._repo is not None else False
        return existed

    # ------------------------------------------------------------- status
    def status(self, account: str) -> str:
        """'db' | 'missing' — display-safe (never the token).

        Sync by design (status_dict call sites): answers from the in-memory
        account set kept fresh by store/delete/refresh. Only 'db' and
        'missing' exist — the environment path is GONE at runtime.
        """
        if account in self._db_accounts:
            return "db"
        return "missing"

    async def import_from_env(
        self, env_tokens: dict[str, str], overwrite: bool = False
    ) -> EnvImportReport:
        """Explicit one-shot import of legacy .env tokens (spec §17).

        Never silently overwrites: accounts with an existing DB credential
        are skipped unless ``overwrite``. Returns a report dict —
        ``{imported: [...], skipped: [...], failed: {...}}`` — with
        account NAMES only (no token material).
        """
        imported, skipped, failed = [], [], {}
        known = await self._repo.accounts_with_credential() if self._repo else []
        for account, token in env_tokens.items():
            if not token:
                continue
            if account in known and not overwrite:
                skipped.append(account)
                continue
            try:
                await self.store(account, token)
                imported.append(account)
            except Exception as exc:
                failed[account] = f"{type(exc).__name__}: {exc}"
        return {"imported": imported, "skipped": skipped, "failed": failed}

    def __repr__(self) -> str:  # safety net: never leak material
        return (
            f"<CredentialService repo={self._repo is not None} "
            f"cached={sorted(self._memory)} key={str(self._key_path)!r}>"
        )


__all__ = ["DEFAULT_KEY_PATH", "KEY_ENV", "CredentialService"]
