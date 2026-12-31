"""Runtime secret reference resolution, redaction, and child-process guards (ADR-0057 §2.3, §2.9).

Secrets are never accepted on the command line, never placed into a child's
environment or argument vector, never written outside the ``0700`` in-memory
staged tree, and scrubbed from all diagnostics and exceptions.
"""

from __future__ import annotations

import contextlib
import getpass
import json
import os
import re
import shlex
import signal
import subprocess
import threading
import time
import unicodedata
from collections.abc import Callable, Generator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from _provision import load_abp4_install_module

#: Environment variable configuring an operator secret-lookup command (ADR-0057 §2.3).
SECRET_CMD_ENV_VAR: str = "SILVASONIC_PROVISION_SECRET_CMD"

#: Allowed format for a secret reference name in a batch TOML file.
SECRET_REF_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")

#: Bcrypt password hash format imported from ``deploy/native/install.py`` (abp4).
BCRYPT_HASH_RE: re.Pattern[str] = load_abp4_install_module()._BCRYPT_HASH_RE

#: Inline secret patterns scrubbed as defense-in-depth even if unregistered.
BCRYPT_INLINE_RE: re.Pattern[str] = re.compile(r"\$2[aby]\$\d{2}\$[./A-Za-z0-9]{53}")
_BCRYPT_INLINE_RE: re.Pattern[str] = BCRYPT_INLINE_RE
_FLEET_TOKEN_INLINE_RE: re.Pattern[str] = re.compile(
    r"\b(?:sft|silvasonic_st)_[A-Za-z0-9._-]{8,}\b"
)
_PEM_PRIVATE_KEY_RE: re.Pattern[str] = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)

#: Environment variable name substrings stripped before launching any child process.
_SECRET_ENV_KEY_RE: re.Pattern[str] = re.compile(
    r"(?:SECRET|TOKEN|PASSWORD|PASSWD|PASSPHRASE|PSK|PRIVATE_KEY|ENCRYPTION_KEY|"
    r"CREDENTIAL|API_KEY|AUTH_KEY|PASSWORD_HASH)",
    re.IGNORECASE,
)

#: WPA-PSK raw 64-hex key pattern.
WPA_HEX_PSK_RE: re.Pattern[str] = re.compile(r"^[0-9a-fA-F]{64}$")
_WPA_HEX_PSK_RE: re.Pattern[str] = WPA_HEX_PSK_RE

#: ANSI/VT escape sequences stripped from untrusted server text before terminal output (R15).
_ANSI_ESCAPE_RE: re.Pattern[str] = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
    r"|\x9b[0-?]*[ -/]*[@-~]"
)


def sanitize_terminal_text(text: str) -> str:
    """Strip ANSI escape sequences and control/format characters from untrusted text (R15)."""
    cleaned = _ANSI_ESCAPE_RE.sub("", text)
    out: list[str] = []
    for ch in cleaned:
        if ch in {"\r", "\n", "\t"}:
            out.append(" ")
            continue
        cat = unicodedata.category(ch)
        if cat in {"Cc", "Cf"}:
            continue
        out.append(ch)
    return "".join(out)


class SecretLeakError(RuntimeError):
    """Raised when a secret would cross a prohibited boundary (argv, child env, or ledger)."""


class SecretResolutionError(RuntimeError):
    """Raised when a secret reference cannot be resolved or fails validation."""


@dataclass(frozen=True)
class GatewayLoginSecret:
    """Resolved Gateway Basic-Auth credentials (user plus bcrypt hash or plaintext password)."""

    user: str
    password_hash: str | None = None
    password: str | None = None

    def __repr__(self) -> str:
        """Never render secret material in ``repr``."""
        kind = "password_hash" if self.password_hash is not None else "password"
        return f"GatewayLoginSecret(user={self.user!r}, {kind}='[REDACTED]')"


@dataclass(frozen=True)
class WifiSecret:
    """Resolved Wi-Fi SSID and WPA-PSK passphrase."""

    ssid: str
    psk: str
    key_mgmt: str = "wpa-psk"

    def __repr__(self) -> str:
        """Never render the Wi-Fi passphrase in ``repr``."""
        return f"WifiSecret(ssid={self.ssid!r}, psk='[REDACTED]', key_mgmt={self.key_mgmt!r})"


class SecretRedactor:
    """Tracks every secret literal seen in a run and scrubs them from diagnostics."""

    def __init__(self) -> None:
        """Initialize an empty secret registry."""
        self._lock = threading.Lock()
        self._literals: set[str] = set()

    def register(self, value: str | None) -> None:
        """Register a secret literal (plus stripped and JSON-escaped forms) for redaction (L3)."""
        if not value:
            return
        candidates = (value, value.strip())
        to_add: list[str] = []
        for cand in candidates:
            if len(cand) < 4:
                continue
            to_add.append(cand)
            escaped_ascii = json.dumps(cand, ensure_ascii=True)[1:-1]
            escaped_utf8 = json.dumps(cand, ensure_ascii=False)[1:-1]
            if len(escaped_ascii) >= 4:
                to_add.append(escaped_ascii)
            if len(escaped_utf8) >= 4:
                to_add.append(escaped_utf8)
        if to_add:
            with self._lock:
                self._literals.update(to_add)

    def register_many(self, values: Sequence[str | None]) -> None:
        """Register multiple secret literals at once."""
        for value in values:
            self.register(value)

    def explain_match(self, text: str) -> str | None:
        """Describe why *text* was flagged as carrying a secret without revealing any secret."""
        with self._lock:
            snapshot = tuple(self._literals)
        if any(secret in text for secret in snapshot):
            return "cause: value contains a registered secret literal as a substring"
        if _PEM_PRIVATE_KEY_RE.search(text):
            return "cause: value contains a PEM private key block"
        if _BCRYPT_INLINE_RE.search(text):
            return "cause: value contains an inline bcrypt password hash"
        if _FLEET_TOKEN_INLINE_RE.search(text):
            return "cause: value contains an inline fleet token"
        return None

    def contains_secret(self, text: str) -> bool:
        """Return True if *text* contains any registered literal or known secret pattern."""
        return self.explain_match(text) is not None

    def redact(self, text: str) -> str:
        """Replace every registered secret literal and inline secret pattern with ``[REDACTED]``."""
        with self._lock:
            snapshot = sorted(self._literals, key=len, reverse=True)
        scrubbed = text
        for literal in snapshot:
            if literal in scrubbed:
                scrubbed = scrubbed.replace(literal, "[REDACTED]")
        scrubbed = _PEM_PRIVATE_KEY_RE.sub("[REDACTED]", scrubbed)
        scrubbed = _BCRYPT_INLINE_RE.sub("[REDACTED]", scrubbed)
        scrubbed = _FLEET_TOKEN_INLINE_RE.sub("[REDACTED]", scrubbed)
        return scrubbed


def validate_secret_ref(ref: str, *, field: str) -> str:
    """Validate that *ref* is a safe secret reference name, never an inline secret."""
    if not isinstance(ref, str) or not ref:
        raise SecretResolutionError(f"{field}: secret reference must be a non-empty string")
    if ref.startswith("sft_") or _BCRYPT_INLINE_RE.search(ref) or _WPA_HEX_PSK_RE.fullmatch(ref):
        raise SecretResolutionError(f"{field}: secret reference looks like a literal secret")
    if not SECRET_REF_RE.fullmatch(ref):
        raise SecretResolutionError(
            f"{field}: invalid secret reference name (expected [A-Za-z0-9._/-], 1..128 chars)"
        )
    return ref


def _is_tool_secret_env_key(key: str) -> bool:
    """Return True for Silvasonic secret env keys (preserve operator store vars)."""
    return key.upper().startswith("SILVASONIC_") and bool(_SECRET_ENV_KEY_RE.search(key))


def _value_contains_inline_secret(value: str) -> bool:
    return bool(
        _BCRYPT_INLINE_RE.search(value)
        or _FLEET_TOKEN_INLINE_RE.search(value)
        or _PEM_PRIVATE_KEY_RE.search(value)
    )


def sanitized_child_env(
    base_env: Mapping[str, str] | None = None,
    *,
    redactor: SecretRedactor | None = None,
) -> dict[str, str]:
    """Build a child-process environment stripped of Silvasonic/tool secrets only (F9).

    Preserves operator credential-store variables (e.g. ``PASSWORD_STORE_DIR``,
    ``VAULT_TOKEN``, ``OP_SERVICE_ACCOUNT_TOKEN``) so configured secret helpers
    work, while removing all ``SILVASONIC_*`` secret variables and any variable
    whose value carries a registered or inline Silvasonic secret.
    """
    source = os.environ if base_env is None else base_env
    clean: dict[str, str] = {}
    for key, value in source.items():
        if _is_tool_secret_env_key(key):
            continue
        has_secret = (redactor is not None and redactor.contains_secret(value)) or (
            _value_contains_inline_secret(value)
        )
        if has_secret:
            if base_env is not None:
                raise SecretLeakError(
                    f"refusing to pass secret value to child process in environment variable {key}"
                )
            continue
        clean[key] = value
    return clean


def assert_clean_subprocess_args(
    cmd: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    redactor: SecretRedactor | None = None,
) -> dict[str, str]:
    """Verify no secret appears in *cmd* or *env* and return a sanitized child environment."""
    if not cmd:
        raise ValueError("subprocess command must not be empty")
    for idx, arg in enumerate(cmd):
        if redactor is not None and redactor.contains_secret(arg):
            raise SecretLeakError(
                f"refusing to pass secret value as argument {idx} to child process {cmd[0]!r}"
            )
        if _BCRYPT_INLINE_RE.search(arg) or _FLEET_TOKEN_INLINE_RE.search(arg):
            raise SecretLeakError(
                f"refusing to pass secret-like literal as argument {idx} to child process "
                f"{cmd[0]!r}"
            )
    if env is not None:
        for key, value in env.items():
            if redactor is not None and redactor.contains_secret(value):
                raise SecretLeakError(
                    f"refusing to pass secret value to child process in environment variable {key}"
                )
            if _BCRYPT_INLINE_RE.search(value) or _FLEET_TOKEN_INLINE_RE.search(value):
                raise SecretLeakError(
                    "refusing to pass secret-like literal to child process in environment "
                    f"variable {key}"
                )
    clean_env = sanitized_child_env(env, redactor=redactor)
    if Path(cmd[0]).name == "sudo":
        # L-B: force C locale so sudo stderr ("a password is required") is never localized.
        clean_env["LC_ALL"] = "C"
        clean_env.pop("LANGUAGE", None)
    return clean_env


_SIGINT_SHIELD_LOCK = threading.Lock()
_SIGINT_SHIELD_DEPTH: int = 0


@contextlib.contextmanager
def shield_helper_subprocesses_from_sigint() -> Generator[None]:
    """Place ``run_clean_subprocess`` children in their own process group (F2).

    Keeps helper tools (``ssh-keygen``, ``debugfs``, ``lsblk``, ``mdir``,
    ``sudo -n -v``, ``rpi-eeprom-config``) in the same session while shielding
    them from a terminal's first Ctrl-C during series runs.
    """
    global _SIGINT_SHIELD_DEPTH
    with _SIGINT_SHIELD_LOCK:
        _SIGINT_SHIELD_DEPTH += 1
    try:
        yield
    finally:
        with _SIGINT_SHIELD_LOCK:
            _SIGINT_SHIELD_DEPTH = max(0, _SIGINT_SHIELD_DEPTH - 1)


def run_clean_subprocess(
    cmd: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    redactor: SecretRedactor | None = None,
    stdin_bytes: bytes | None = None,
    timeout: float | None = 120.0,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Execute *cmd* after verifying no secret appears in argv or the child environment."""
    clean_env = assert_clean_subprocess_args(cmd, env=env, redactor=redactor)
    with _SIGINT_SHIELD_LOCK:
        shielded = _SIGINT_SHIELD_DEPTH > 0
    return subprocess.run(
        list(cmd),
        input=stdin_bytes,
        capture_output=True,
        env=clean_env,
        timeout=timeout,
        cwd=cwd,
        check=False,
        process_group=0 if shielded else None,
    )


def ensure_foreground_sudo_auth(*, redactor: SecretRedactor | None = None) -> bool:
    """Validate or prompt ``sudo -v`` in the foreground process group (controlling TTY).

    Running ``sudo`` directly inside a background ``process_group=0`` stops on
    ``SIGTTOU`` when ``sudo`` turns off echo on ``/dev/tty`` to ask for a
    password. Validating in the foreground first lets ``sudo`` prompt cleanly,
    and the shielded ``rpiboot`` child can then run with ``sudo -n``.
    """
    clean_env = assert_clean_subprocess_args(["sudo", "-v"], redactor=redactor)
    try:
        proc = subprocess.run(["sudo", "-v"], env=clean_env, check=False)
    except OSError:
        return False
    return proc.returncode == 0


def run_uninterruptible_subprocess(
    cmd: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    redactor: SecretRedactor | None = None,
    timeout: float | None = 135.0,
    cwd: Path | None = None,
    on_interrupt: Callable[[int], None] | None = None,
) -> tuple[subprocess.CompletedProcess[bytes], bool]:
    """Run *cmd* in its own process group and wait for it to finish even on Ctrl-C.

    Used by ``rpiboot`` callers (bootloader flash and USB mass-storage boot) so a
    running flash is never cut off by Ctrl-C, always finishes within its time
    limit, and never outlives the tool. Returns ``(completed_process, was_interrupted)``.
    """
    clean_env = assert_clean_subprocess_args(cmd, env=env, redactor=redactor)
    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    popen = subprocess.Popen(
        list(cmd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=clean_env,
        cwd=cwd,
        process_group=0,
    )
    assert popen.stdout is not None and popen.stderr is not None

    def _drain(stream: object, target: list[bytes]) -> None:
        read_fn = getattr(stream, "read", None)
        if callable(read_fn):
            with contextlib.suppress(OSError, ValueError):
                data = read_fn()
                if isinstance(data, bytes):
                    target.append(data)

    out_thr = threading.Thread(target=_drain, args=(popen.stdout, stdout_chunks), daemon=True)
    err_thr = threading.Thread(target=_drain, args=(popen.stderr, stderr_chunks), daemon=True)
    out_thr.start()
    err_thr.start()

    deadline = (time.monotonic() + timeout) if timeout is not None else None
    interrupted_count = 0
    timed_out = False
    try:
        while popen.poll() is None:
            wait_slice = 0.25
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                wait_slice = min(wait_slice, remaining)
            try:
                popen.wait(timeout=wait_slice)
            except subprocess.TimeoutExpired:
                continue
            except KeyboardInterrupt:
                interrupted_count += 1
                if on_interrupt is not None:
                    with contextlib.suppress(KeyboardInterrupt):
                        on_interrupt(interrupted_count)
                continue
        if timed_out and popen.poll() is None:
            with contextlib.suppress(OSError):
                os.killpg(popen.pid, signal.SIGKILL)
            with contextlib.suppress(OSError):
                popen.kill()
            reap_end = time.monotonic() + 5.0
            while popen.poll() is None and time.monotonic() < reap_end:
                with contextlib.suppress(subprocess.TimeoutExpired, KeyboardInterrupt, OSError):
                    popen.wait(timeout=0.5)
            raise subprocess.TimeoutExpired(list(cmd), timeout if timeout is not None else 0.0)
        returncode = popen.wait()
    finally:
        for thr in (out_thr, err_thr):
            join_end = time.monotonic() + 5.0
            while thr.is_alive() and time.monotonic() < join_end:
                with contextlib.suppress(KeyboardInterrupt):
                    thr.join(timeout=0.5)
        for stream in (popen.stdout, popen.stderr):
            with contextlib.suppress(OSError, ValueError):
                stream.close()

    return (
        subprocess.CompletedProcess(
            list(cmd), returncode, b"".join(stdout_chunks), b"".join(stderr_chunks)
        ),
        interrupted_count > 0,
    )


def _validate_gateway_user(user: str) -> str:
    """Validate Gateway username through imported ``deploy/native/install.py`` (abp4)."""
    install_mod = load_abp4_install_module()
    try:
        return str(install_mod._validate_gateway_user(user))
    except install_mod.InstallerError as exc:
        raise SecretResolutionError(str(exc)) from exc


def _validate_wifi_ssid(ssid: str) -> str:
    if (
        not ssid
        or len(ssid.encode("utf-8")) > 32
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in ssid)
    ):
        raise SecretResolutionError(
            "wifi SSID must be 1..32 UTF-8 bytes without control characters"
        )
    return ssid


def _validate_wifi_psk(psk: str) -> str:
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in psk):
        raise SecretResolutionError("wifi PSK must not contain control characters or newlines")
    if _WPA_HEX_PSK_RE.fullmatch(psk):
        return psk
    if psk.isascii() and 8 <= len(psk) <= 63:
        return psk
    raise SecretResolutionError(
        "wifi PSK must be 8..63 printable ASCII characters or 64 hexadecimal digits"
    )


def resolve_secret_command(
    cli_command: str | Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    redactor: SecretRedactor | None = None,
) -> tuple[str, ...] | None:
    """Parse secret helper command from CLI or ``SILVASONIC_PROVISION_SECRET_CMD``."""
    raw_source: str | Sequence[str] | None = cli_command
    if raw_source is None:
        source_env = os.environ if env is None else env
        env_val = source_env.get(SECRET_CMD_ENV_VAR, "").strip()
        raw_source = env_val if env_val else None
    if raw_source is None:
        return None
    if isinstance(raw_source, str):
        stripped = raw_source.strip()
        if not stripped:
            return None
        try:
            tokens = tuple(shlex.split(stripped))
        except ValueError as exc:
            raise SecretResolutionError(
                f"invalid {SECRET_CMD_ENV_VAR} command syntax: {exc}"
            ) from exc
    else:
        tokens = tuple(raw_source)
    if not tokens:
        return None
    for idx, tok in enumerate(tokens):
        if _value_contains_inline_secret(tok) or (
            redactor is not None and redactor.contains_secret(tok)
        ):
            raise SecretLeakError(f"refusing secret-like literal in secret command token {idx}")
    return tokens


class SecretResolver:
    """Resolve ``gateway_login`` and ``wifi`` secret references via command or prompt."""

    def __init__(
        self,
        *,
        command: Sequence[str] | None = None,
        redactor: SecretRedactor | None = None,
        prompt_text: Callable[[str], str] | None = None,
        prompt_secret: Callable[[str], str] | None = None,
        timeout: float | None = 120.0,
    ) -> None:
        """Configure either a secret-lookup command or interactive prompts."""
        self.command: tuple[str, ...] | None = tuple(command) if command else None
        self.redactor: SecretRedactor = redactor if redactor is not None else SecretRedactor()
        self._prompt_text: Callable[[str], str] = prompt_text if prompt_text is not None else input
        self._prompt_secret: Callable[[str], str] = (
            prompt_secret if prompt_secret is not None else getpass.getpass
        )
        self.timeout: float | None = timeout

    @classmethod
    def from_environment(
        cls,
        *,
        cli_command: str | Sequence[str] | None = None,
        env: Mapping[str, str] | None = None,
        redactor: SecretRedactor | None = None,
        prompt_text: Callable[[str], str] | None = None,
        prompt_secret: Callable[[str], str] | None = None,
    ) -> SecretResolver:
        """Construct a :class:`SecretResolver` from CLI or ``SILVASONIC_PROVISION_SECRET_CMD``."""
        active_redactor = redactor if redactor is not None else SecretRedactor()
        cmd = resolve_secret_command(cli_command, env=env, redactor=active_redactor)
        return cls(
            command=cmd,
            redactor=active_redactor,
            prompt_text=prompt_text,
            prompt_secret=prompt_secret,
        )

    def _run_helper(self, kind: str, ref: str) -> str:
        assert self.command is not None
        validate_secret_ref(ref, field=kind)
        try:
            proc = run_clean_subprocess(
                [*self.command, kind, ref],
                redactor=self.redactor,
                timeout=self.timeout,
            )
        except FileNotFoundError as exc:
            raise SecretResolutionError(
                f"secret command not found ({self.command[0]!r}) for {kind} reference {ref!r}"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise SecretResolutionError(
                f"secret command timed out after {self.timeout}s for {kind} reference {ref!r}"
            ) from exc
        except OSError as exc:
            raise SecretResolutionError(
                f"cannot execute secret command ({self.command[0]!r}) for {kind} reference "
                f"{ref!r}: {exc.strerror or exc}"
            ) from exc
        raw_out = proc.stdout.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            # Never echo helper stderr into exceptions: stderr may contain an unseen secret (L2).
            raise SecretResolutionError(
                f"secret command failed for {kind} reference {ref!r} "
                f"(exit status {proc.returncode}; stderr suppressed to avoid secret leaks)"
            )
        return raw_out.strip()

    def resolve_gateway_login(self, ref: str) -> GatewayLoginSecret:
        """Resolve a ``gateway_login`` reference to user and bcrypt hash (or password)."""
        validate_secret_ref(ref, field="gateway_login")
        if self.command is not None:
            raw = self._run_helper("gateway_login", ref)
            return self._parse_gateway_payload(raw, ref=ref)
        user = _validate_gateway_user(self._prompt_text(f"Gateway user [{ref}]: "))
        secret_val = self._prompt_secret(f"Gateway password hash (or password) [{ref}]: ")
        self.redactor.register(secret_val)
        if not secret_val:
            raise SecretResolutionError(f"empty gateway secret entered for reference {ref!r}")
        if secret_val.startswith(("$2a$", "$2b$", "$2y$")):
            if not BCRYPT_HASH_RE.fullmatch(secret_val):
                raise SecretResolutionError(
                    f"gateway_login reference {ref!r}: malformed bcrypt password hash"
                )
            return GatewayLoginSecret(user=user, password_hash=secret_val)
        return GatewayLoginSecret(user=user, password=secret_val)

    def _parse_gateway_payload(self, raw: str, *, ref: str) -> GatewayLoginSecret:
        self.redactor.register(raw)
        if not raw:
            raise SecretResolutionError(f"secret command returned empty output for {ref!r}")
        if raw.startswith("{"):
            try:
                doc = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise SecretResolutionError(
                    f"secret command returned invalid JSON for gateway_login {ref!r}"
                ) from exc
            if not isinstance(doc, dict):
                raise SecretResolutionError(
                    f"secret command for gateway_login {ref!r} must return a JSON object"
                )
            raw_user = doc.get("user")
            raw_hash = doc.get("password_hash")
            raw_pass = doc.get("password")
            if isinstance(raw_hash, str):
                self.redactor.register(raw_hash)
            if isinstance(raw_pass, str):
                self.redactor.register(raw_pass)
            if not isinstance(raw_user, str):
                raise SecretResolutionError(f"gateway_login {ref!r}: missing string 'user' field")
            user = _validate_gateway_user(raw_user)
            if raw_hash is not None and raw_pass is not None:
                raise SecretResolutionError(
                    f"gateway_login {ref!r}: specify either 'password_hash' or 'password', not both"
                )
            if isinstance(raw_hash, str):
                cleaned_hash = raw_hash.strip()
                self.redactor.register(cleaned_hash)
                if not BCRYPT_HASH_RE.fullmatch(cleaned_hash):
                    raise SecretResolutionError(
                        f"gateway_login {ref!r}: invalid bcrypt password_hash"
                    )
                return GatewayLoginSecret(user=user, password_hash=cleaned_hash)
            if isinstance(raw_pass, str) and raw_pass:
                return GatewayLoginSecret(user=user, password=raw_pass)
            raise SecretResolutionError(
                f"gateway_login {ref!r}: missing 'password_hash' (or 'password') field"
            )

        if ":" in raw and "\n" not in raw:
            user_part, hash_part = raw.split(":", 1)
            self.redactor.register(hash_part)
            user = _validate_gateway_user(user_part)
            cleaned_hash = hash_part.strip()
            self.redactor.register(cleaned_hash)
            if not BCRYPT_HASH_RE.fullmatch(cleaned_hash):
                raise SecretResolutionError(
                    f"gateway_login {ref!r}: 'user:hash' form requires a valid bcrypt hash"
                )
            return GatewayLoginSecret(user=user, password_hash=cleaned_hash)

        raise SecretResolutionError(
            f"gateway_login {ref!r}: expected JSON object or 'user:$2b$...' line"
        )

    def resolve_wifi(self, ref: str) -> WifiSecret:
        """Resolve a ``wifi`` reference to SSID and WPA-PSK passphrase."""
        validate_secret_ref(ref, field="wifi")
        if self.command is not None:
            raw = self._run_helper("wifi", ref)
            return self._parse_wifi_payload(raw, ref=ref)
        ssid = _validate_wifi_ssid(self._prompt_text(f"Wi-Fi SSID [{ref}]: ").strip())
        psk = self._prompt_secret(f"Wi-Fi passphrase [{ref}]: ")
        self.redactor.register(psk)
        return WifiSecret(ssid=ssid, psk=_validate_wifi_psk(psk))

    def _parse_wifi_payload(self, raw: str, *, ref: str) -> WifiSecret:
        self.redactor.register(raw)
        if not raw:
            raise SecretResolutionError(f"secret command returned empty output for wifi {ref!r}")
        try:
            doc = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SecretResolutionError(
                f"secret command returned invalid JSON for wifi {ref!r}"
            ) from exc
        if not isinstance(doc, dict):
            raise SecretResolutionError(
                f"secret command for wifi {ref!r} must return a JSON object"
            )
        raw_ssid = doc.get("ssid")
        raw_psk = doc.get("psk")
        raw_km = doc.get("key_mgmt", "wpa-psk")
        if isinstance(raw_psk, str):
            self.redactor.register(raw_psk)
        if not isinstance(raw_ssid, str) or not isinstance(raw_psk, str):
            raise SecretResolutionError(f"wifi {ref!r}: JSON object requires 'ssid' and 'psk'")
        if not isinstance(raw_km, str) or raw_km not in {"wpa-psk", "sae"}:
            raise SecretResolutionError(
                f"wifi {ref!r}: unsupported key_mgmt (expected 'wpa-psk' or 'sae')"
            )
        return WifiSecret(
            ssid=_validate_wifi_ssid(raw_ssid),
            psk=_validate_wifi_psk(raw_psk),
            key_mgmt=raw_km,
        )
