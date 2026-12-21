"""Mint a provider API key by running a command (``key_cmd``).

Enterprise gateways (SSO/OIDC brokers, cloud IAM, auth proxies) issue SHORT-LIVED bearers; a key
copied into ``.env`` goes stale within the hour. ``key_cmd`` names a command that PRINTS a token
(the ``apiKeyHelper`` / ``gcloud auth print-access-token`` idiom). Both wire clients accept a
callable API key and invoke it per request; the token is cached until shortly before expiry.
Output contract: ONLY the token on stdout, bare or as JSON with an ``access_token`` field
(``expires_in`` / ISO ``expiry`` honoured). Precedence: explicit ``--api-key`` wins (one-off
recovery escape hatch); otherwise ``key_cmd`` beats a static ``api_key`` / ``key_env``.
"""

from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
from typing import Optional

from agent.credential_source import KEY_CMD

logger = logging.getLogger(__name__)

# Treat a token as spent slightly before expiry so a request can't be signed with one that dies in
# flight (60s = usual OAuth cache leeway).
_TOKEN_REFRESH_LEEWAY_SECONDS = 60.0
# Most helpers answer in milliseconds, but a keyring-backed one (`kynver-secret-stdout`, Windows DPAPI via
# powershell) takes ~2.5 s per read and retries itself when the keyring is busy; 45 s still means hung.
_MINT_TIMEOUT_SECONDS = 45
# A helper that EXITS non-zero (keyring locked / busy, broker blip) is retried in-process this many times
# with short backoff before the request fails. Timeouts and bad output are not retried (not transient).
_MINT_ATTEMPTS = 3
_MINT_BACKOFF_SECONDS = (1.0, 2.0)
# Mint failed but the last good token has not hard-expired (no-TTL keys: minted within this window):
# keep serving it and try the helper again after _STALE_RETRY_SECONDS. 21 Dec 2026: one flaky keyring read
# failed whole chat turns for Shade although the same key had been read fine seconds earlier.
_NO_TTL_STALE_MAX_SECONDS = 24 * 3600.0
_STALE_RETRY_SECONDS = 60.0
# No advertised expiry: nothing in the request path re-mints on 401 (the SDK retries 429/5xx only), so
# a process-lifetime cache would 401 forever once the token died. Re-mint on a bounded window instead.
_NO_TTL_REFRESH_SECONDS = 900.0


class CommandTokenError(RuntimeError):
    """A ``key_cmd`` failed to produce a usable token."""


class _CommandExitError(CommandTokenError):
    """The helper exited non-zero: possibly transient (locked keyring, broker blip), so retried."""


def materialize_probe_api_key(api_key: object) -> str:
    """Best-effort probe credential; never send a callable's repr or log mint errors."""
    try:
        token = api_key() if callable(api_key) else api_key
    except Exception:
        return ""
    return token.strip() if isinstance(token, str) else ""


def _mint(command: str, label: str) -> tuple[str, Optional[float]]:
    """Run *command*, returning ``(token, ttl_seconds_or_None)``. The helper runs FOR the profile whose
    provider is being minted: it gets that profile's own env (secrets + HERMES_HOME), never the multiplexer's
    launch environ — an ``op read`` / ``vault kv get`` helper must sign in as the served profile."""
    from tools.environments.local import served_profile_child_env

    try:
        completed = subprocess.run(
            command, stdin=subprocess.DEVNULL, shell=True, capture_output=True, text=True, errors="replace", timeout=_MINT_TIMEOUT_SECONDS,
            env=served_profile_child_env(inherit_credentials=True),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise CommandTokenError(
            f"key_cmd for provider {label!r} timed out after {_MINT_TIMEOUT_SECONDS}s"
        ) from exc
    except OSError as exc:
        raise CommandTokenError(f"key_cmd for provider {label!r} could not be executed: {exc}") from exc

    if completed.returncode != 0:
        # NEVER include stdout/stderr (may hold a token) or the command string (may embed
        # `--client-secret=…`); name the provider instead.
        raise _CommandExitError(
            f"key_cmd for provider {label!r} exited {completed.returncode}. "
            f"Run that provider's key_cmd manually to see why "
            f"(e.g. `databricks auth login` if its OAuth session expired)."
        )

    stdout = completed.stdout or ""
    if not stdout.strip():
        raise CommandTokenError(f"key_cmd for provider {label!r} produced no output")

    # JSON payload — the shape `databricks auth token --output json` prints.
    if stdout.lstrip().startswith("{"):
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            token = str(payload.get("access_token") or "").strip()
            if not token:
                raise CommandTokenError(
                    f"key_cmd for provider {label!r} returned JSON without an 'access_token' field"
                )
            ttl = payload.get("expires_in")
            if isinstance(ttl, (int, float)) and ttl > 0:
                return token, float(ttl)
            # CLI helpers often print an absolute ISO 8601 deadline instead of OAuth's relative
            # lifetime; honour it or the token 401s once past. Lazy import: hermes_cli.auth imports agent.*.
            from hermes_cli.auth import _parse_iso_timestamp

            for field in ("expiry", "expiresOn"):
                deadline = _parse_iso_timestamp(payload.get(field))
                remaining = deadline - time.time() if deadline is not None else 0
                if remaining > 0:
                    return token, remaining
            return token, None

    # Bare token: stdout carries the token and nothing else. Do NOT keep one line of several — that
    # turns a misconfigured helper (banner, warning) into a corrupt-key 401 far harder to diagnose.
    token = stdout.strip()
    if "\n" in token:
        raise CommandTokenError(
            f"key_cmd for provider {label!r} printed multiple lines; it must "
            "print only the token (or JSON with an 'access_token' field)"
        )
    return token, None


def _mint_with_retry(command: str, label: str) -> tuple[str, Optional[float]]:
    """``_mint`` with a short retry when the helper exits non-zero (the transient case)."""
    for attempt in range(_MINT_ATTEMPTS):
        try:
            return _mint(command, label)
        except _CommandExitError as exc:
            if attempt + 1 >= _MINT_ATTEMPTS:
                raise
            delay = _MINT_BACKOFF_SECONDS[min(attempt, len(_MINT_BACKOFF_SECONDS) - 1)]
            logger.warning("%s Retrying in %.0fs (attempt %d/%d).", exc, delay, attempt + 2, _MINT_ATTEMPTS)
            time.sleep(delay)
    raise AssertionError("unreachable")


class _SharedToken:
    """One cache per key_cmd for the whole process (memory only, never on disk)."""

    __slots__ = ("expires_at", "hard_expires_at", "lock", "token")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.token = ""
        self.expires_at = 0.0
        self.hard_expires_at: Optional[float] = None


# 21 Dec 2026: every agent, auxiliary client and background review built its own CommandTokenSource, so a
# single chat turn ran the helper many times and the overlapping keyring reads failed each other. All
# sources with the same command now share one cache and one in-flight mint.
_SHARED: dict[str, _SharedToken] = {}
_SHARED_GUARD = threading.Lock()


def _shared_entry(command: str) -> _SharedToken:
    with _SHARED_GUARD:
        entry = _SHARED.get(command)
        if entry is None:
            entry = _SHARED[command] = _SharedToken()
        return entry


def _reset_shared_token_cache() -> None:
    """Tests only: forget every cached token."""
    with _SHARED_GUARD:
        _SHARED.clear()


class CommandTokenSource:
    """Callable returning a bearer token, cached until shortly before expiry."""

    hermes_credential_source = KEY_CMD  # display label source; read without calling (agent.credential_source)

    def __init__(self, command: str, label: str = "custom") -> None:
        self._command = command
        self._label = label or "custom"
        self._entry = _shared_entry(command)

    @property
    def cache_identity(self) -> str:
        """Stable catalog identity; token rotation must not mint on cache reads."""
        return f"cmd:{self._command}"

    @property
    def _token(self) -> str:
        return self._entry.token

    @property
    def _expires_at(self) -> float:
        return self._entry.expires_at

    @_expires_at.setter
    def _expires_at(self, value: float) -> None:
        self._entry.expires_at = value

    def _usable_stale(self, now: float) -> Optional[str]:
        entry = self._entry
        if entry.token and entry.hard_expires_at is not None and now < entry.hard_expires_at:
            return entry.token
        return None

    def __call__(self) -> str:
        entry = self._entry
        # Another caller is already refreshing (a slow keyring read can take tens of seconds with retries):
        # while the last good key has not hard-expired, answer with it at once instead of queueing behind
        # the helper, so parallel LLM calls / aux clients never stall on one refresh.
        if not entry.lock.acquire(blocking=False):
            stale = self._usable_stale(time.monotonic())
            if stale is not None:
                return stale
            entry.lock.acquire()
        try:
            return self._call_locked()
        finally:
            entry.lock.release()

    def _call_locked(self) -> str:
        entry = self._entry
        now = time.monotonic()
        if entry.token and now < entry.expires_at:
            return entry.token
        try:
            token, ttl = _mint_with_retry(self._command, self._label)
        except CommandTokenError as exc:
            if self._usable_stale(now) is not None:
                entry.expires_at = now + _STALE_RETRY_SECONDS
                logger.warning(
                    "%s Reusing the last good key for provider %s; trying the helper again in %.0fs.",
                    exc, self._label, _STALE_RETRY_SECONDS,
                )
                return entry.token
            raise
        now = time.monotonic()
        entry.token = token
        entry.expires_at = now + (
            max(ttl - _TOKEN_REFRESH_LEEWAY_SECONDS, 5.0) if ttl else _NO_TTL_REFRESH_SECONDS
        )
        entry.hard_expires_at = now + (ttl if ttl else _NO_TTL_STALE_MAX_SECONDS)
        logger.debug(
            "Minted key_cmd token for provider %s (ttl=%s)",
            self._label, f"{int(ttl)}s" if ttl else "unknown",
        )
        return token


def build_command_token_provider(key_cmd: str, provider_label: str = "custom") -> Optional[CommandTokenSource]:
    """A per-request token provider for *key_cmd*, or ``None`` when unset."""
    command = str(key_cmd or "").strip()
    return CommandTokenSource(command, provider_label) if command else None
