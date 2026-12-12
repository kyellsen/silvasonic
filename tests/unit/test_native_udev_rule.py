"""Tests for ``deploy/native/udev/90-silvasonic-recorder.rules`` and repo udev rules (R2-R4).

Provides:
- R2: a strict evaluator for the udev rule syntax used by ``90-silvasonic-recorder.rules``
  (with udev(7) parent-chain semantics) and 7 event/device-chain cases.
- R3: a static check across every ``deploy/**/*.rules`` file forbidding negated parent-chain
  keys (``SUBSYSTEMS!=``, ``KERNELS!=``, ``DRIVERS!=``, ``ATTRS{...}!=``).
- R4: ``udevadm verify --no-style`` on every ``deploy/**/*.rules`` file, honouring
  ``SILVASONIC_REQUIRE_NATIVE_TOOLS=1``.
"""

from __future__ import annotations

import fnmatch
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_DEPLOY_DIR = _ROOT / "deploy"
_RECORDER_RULE = _DEPLOY_DIR / "native" / "udev" / "90-silvasonic-recorder.rules"
_IDENTIFY_CMD = "/opt/silvasonic/current/bin/silvasonic-recorder udev-identify"
_INVENTED_ID = "0869-0389-00000000CAFE"

_USB_CARD_CHAIN: tuple[tuple[str, str], ...] = (
    ("sound", "card0"),
    ("usb", "3-1:1.0"),
    ("usb", "3-1"),
    ("usb", "usb3"),
    ("platform", "xhci-hcd.1"),
)
_PLATFORM_CARD_CHAIN: tuple[tuple[str, str], ...] = (
    ("sound", "card1"),
    ("platform", "vc4-hdmi-0"),
)

_TOKEN_RE = re.compile(
    r"""
    (?P<key>[A-Z]+)
    (?:\{(?P<attr>[^}]+)\})?
    (?P<op>==|!=|\+=|:=|-=|=)
    "(?P<value>(?:\\.|[^"\\])*)"
    """,
    re.VERBOSE,
)
_ENV_SUB_RE = re.compile(r"\$env\{([A-Za-z_][A-Za-z0-9_]*)\}")
_NEGATED_PARENT_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?P<key>(?:SUBSYSTEMS|KERNELS|DRIVERS)|ATTRS\{[^}]*\})\s*!="
)

_SIMPLE_MATCH_KEYS = frozenset({"ACTION", "SUBSYSTEM", "KERNEL"})
_PARENT_MATCH_KEYS = frozenset({"SUBSYSTEMS"})


@dataclass(frozen=True)
class UdevToken:
    """One parsed ``KEY[{attr}]OP"VALUE"`` token from a udev rule line."""

    key: str
    attr: str | None
    op: str
    value: str


@dataclass(frozen=True)
class UdevRuleLine:
    """One logical non-comment udev rule line."""

    lineno: int
    raw: str
    tokens: tuple[UdevToken, ...]


@dataclass(frozen=True)
class EvalResult:
    """Outcome of evaluating a udev rules file against one uevent."""

    env: dict[str, str]
    tags: frozenset[str]
    imports: tuple[str, ...]


def _udev_match(actual: str, pattern: str) -> bool:
    """Match ``actual`` against a udev ``|``-separated fnmatch pattern."""
    return any(fnmatch.fnmatchcase(actual, branch) for branch in pattern.split("|"))


def _unescape_udev_value(raw: str) -> str:
    return raw.replace(r"\"", '"').replace(r"\\", "\\")


def _is_match_token(token: UdevToken) -> bool:
    return (
        token.key in _SIMPLE_MATCH_KEYS
        or token.key in _PARENT_MATCH_KEYS
        or (token.key == "ENV" and token.op in {"==", "!="})
    )


def _is_assignment_token(token: UdevToken) -> bool:
    return token.key == "TAG" or (token.key == "ENV" and token.op == "+=")


def _expand_env_substitutions(value: str, env: dict[str, str], *, lineno: int) -> str:
    """Expand ``$env{KEY}`` substitutions and fail on any unknown ``$``/``%`` token."""
    out: list[str] = []
    pos = 0
    for match in _ENV_SUB_RE.finditer(value):
        literal = value[pos : match.start()]
        if "$" in literal or "%" in literal:
            raise AssertionError(f"Line {lineno}: unsupported udev substitution in value {value!r}")
        out.append(literal)
        out.append(env.get(match.group(1), ""))
        pos = match.end()
    tail = value[pos:]
    if "$" in tail or "%" in tail:
        raise AssertionError(f"Line {lineno}: unsupported udev substitution in value {value!r}")
    out.append(tail)
    return "".join(out)


def _validate_token(token: UdevToken, *, lineno: int) -> None:
    """Fail immediately on any key, attribute, operator, or substitution not implemented."""
    key, attr, op = token.key, token.attr, token.op
    if key in _SIMPLE_MATCH_KEYS or key in _PARENT_MATCH_KEYS:
        if attr is not None or op not in {"==", "!="}:
            raise AssertionError(f"Line {lineno}: unsupported token {token!r}")
    elif key == "ENV":
        if not attr or op not in {"==", "!=", "+="}:
            raise AssertionError(f"Line {lineno}: unsupported ENV token {token!r}")
    elif key in {"GOTO", "LABEL"}:
        if attr is not None or op != "=":
            raise AssertionError(f"Line {lineno}: unsupported {key} token {token!r}")
    elif key == "IMPORT":
        if attr != "program" or op != "=":
            raise AssertionError(f"Line {lineno}: unsupported IMPORT token {token!r}")
    elif key == "TAG":
        if attr is not None or op != "+=":
            raise AssertionError(f"Line {lineno}: unsupported TAG token {token!r}")
    else:
        raise AssertionError(f"Line {lineno}: unknown udev key {key!r} in token {token!r}")

    if _is_match_token(token):
        if "$" in token.value or "%" in token.value:
            raise AssertionError(
                f"Line {lineno}: unsupported substitution in match value {token.value!r}"
            )
    elif _is_assignment_token(token) or key == "IMPORT":
        _expand_env_substitutions(token.value, {}, lineno=lineno)


def _validate_line_ordering(tokens: Sequence[UdevToken], *, lineno: int) -> None:
    """Reject rule lines that cannot be ordered as matches -> IMPORT -> assignments -> GOTO."""
    goto_tokens = [tok for tok in tokens if tok.key == "GOTO"]
    if len(goto_tokens) > 1:
        raise AssertionError(f"Line {lineno}: multiple GOTO tokens on one rule line")

    import_indices = [i for i, tok in enumerate(tokens) if tok.key == "IMPORT"]
    if len(import_indices) > 1:
        raise AssertionError(f"Line {lineno}: cannot order multiple IMPORT tokens on one rule line")
    if import_indices:
        imp_idx = import_indices[0]
        if any(_is_assignment_token(tok) for tok in tokens):
            raise AssertionError(
                f"Line {lineno}: cannot order IMPORT{{program}} with assignments on one rule line"
            )
        if any(_is_match_token(tok) for tok in tokens[imp_idx + 1 :]):
            raise AssertionError(
                f"Line {lineno}: cannot order match key after IMPORT{{program}} on one rule line"
            )

    assigned_env = {tok.attr for tok in tokens if tok.key == "ENV" and tok.op == "+="}
    matched_env = {tok.attr for tok in tokens if tok.key == "ENV" and tok.op in {"==", "!="}}
    overlap = sorted(k for k in (assigned_env & matched_env) if k is not None)
    if overlap:
        raise AssertionError(
            f"Line {lineno}: cannot order assignment and match on the same ENV key(s) "
            f"{overlap!r} on one rule line"
        )


def _parse_udev_rules(text: str) -> tuple[list[UdevRuleLine], dict[str, int]]:
    """Parse udev rule lines strictly, rejecting any syntax outside the supported subset."""
    rules: list[UdevRuleLine] = []
    labels: dict[str, int] = {}

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            raise AssertionError(f"Line {lineno}: line continuations are not supported")

        tokens: list[UdevToken] = []
        pos = 0
        length = len(stripped)
        while pos < length:
            while pos < length and stripped[pos].isspace():
                pos += 1
            match = _TOKEN_RE.match(stripped, pos)
            if match is None:
                raise AssertionError(
                    f"Line {lineno}: unparsed udev rule syntax near {stripped[pos:]!r}"
                )
            tok = UdevToken(
                key=match.group("key"),
                attr=match.group("attr"),
                op=match.group("op"),
                value=_unescape_udev_value(match.group("value")),
            )
            _validate_token(tok, lineno=lineno)
            tokens.append(tok)
            pos = match.end()
            while pos < length and stripped[pos].isspace():
                pos += 1
            if pos < length:
                if stripped[pos] != ",":
                    raise AssertionError(
                        f"Line {lineno}: expected ',' between tokens near {stripped[pos:]!r}"
                    )
                pos += 1
                if pos == length or not stripped[pos:].strip():
                    raise AssertionError(f"Line {lineno}: trailing comma in rule line")

        if any(tok.key == "LABEL" for tok in tokens):
            if len(tokens) != 1:
                raise AssertionError(f"Line {lineno}: LABEL must appear alone on its line")
            label_name = tokens[0].value
            if label_name in labels:
                raise AssertionError(f"Line {lineno}: duplicate LABEL {label_name!r}")
            labels[label_name] = len(rules)
        else:
            _validate_line_ordering(tokens, lineno=lineno)

        rules.append(UdevRuleLine(lineno=lineno, raw=raw_line, tokens=tuple(tokens)))

    # Validate every GOTO target exists strictly after the GOTO line (udev only jumps forward).
    for idx, rule in enumerate(rules):
        for tok in rule.tokens:
            if tok.key == "GOTO":
                target = labels.get(tok.value)
                if target is None:
                    raise AssertionError(
                        f"Line {rule.lineno}: GOTO target {tok.value!r} has no matching LABEL"
                    )
                if target <= idx:
                    raise AssertionError(
                        f"Line {rule.lineno}: backward GOTO to {tok.value!r} is forbidden in udev"
                    )

    return rules, labels


def _match_parent_tokens(
    parent_tokens: Sequence[UdevToken],
    chain: Sequence[tuple[str, str]],
) -> bool:
    """Evaluate udev parent-chain keys per udev(7).

    udev walks upward from the device itself through every parent device. All parent-chain
    keys on one rule line must match the same device in the chain; with ``!=`` a device in
    the chain satisfies the key when its value differs from the pattern.
    """
    for subsystem, _kernel in chain:
        all_match = True
        for tok in parent_tokens:
            if tok.key == "SUBSYSTEMS":
                matched = _udev_match(subsystem, tok.value)
                if tok.op == "!=":
                    matched = not matched
                if not matched:
                    all_match = False
                    break
            else:  # pragma: no cover - guarded by _validate_token
                raise AssertionError(f"Unsupported parent key: {tok.key!r}")
        if all_match:
            return True
    return False


def evaluate_udev_rules(
    rule_text: str,
    *,
    action: str,
    chain: Sequence[tuple[str, str]],
    initial_env: dict[str, str] | None = None,
    import_program: Callable[[str], str] | None = None,
) -> EvalResult:
    """Evaluate ``rule_text`` against one device event and its ``(subsystem, kernel)`` chain."""
    assert chain, "Device chain must contain at least the event device itself"
    rules, labels = _parse_udev_rules(rule_text)
    env: dict[str, str] = dict(initial_env or {})
    tags: set[str] = set()
    imports: list[str] = []
    dev_subsystem, dev_kernel = chain[0]

    idx = 0
    while idx < len(rules):
        rule = rules[idx]
        if len(rule.tokens) == 1 and rule.tokens[0].key == "LABEL":
            idx += 1
            continue

        # Phase 1: apply all match keys (parent-chain, simple, and ENV matches) before any
        # import, assignment, or GOTO takes effect, matching udev(7) rule execution order.
        parent_tokens = [tok for tok in rule.tokens if tok.key in _PARENT_MATCH_KEYS]
        if parent_tokens and not _match_parent_tokens(parent_tokens, chain):
            idx += 1
            continue

        line_matched = True
        for tok in rule.tokens:
            if tok.key == "ACTION":
                matched = _udev_match(action, tok.value)
            elif tok.key == "SUBSYSTEM":
                matched = _udev_match(dev_subsystem, tok.value)
            elif tok.key == "KERNEL":
                matched = _udev_match(dev_kernel, tok.value)
            elif tok.key == "ENV" and tok.op in {"==", "!="}:
                assert tok.attr is not None
                matched = _udev_match(env.get(tok.attr, ""), tok.value)
            else:
                continue
            if tok.op == "!=":
                matched = not matched
            if not matched:
                line_matched = False
                break

        if not line_matched:
            idx += 1
            continue

        # Phase 2: IMPORT{program}, if present.
        for tok in rule.tokens:
            if tok.key != "IMPORT":
                continue
            cmd = _expand_env_substitutions(tok.value, env, lineno=rule.lineno)
            imports.append(cmd)
            output = import_program(cmd) if import_program is not None else ""
            for out_line in output.splitlines():
                cleaned = out_line.strip()
                if not cleaned:
                    continue
                if "=" not in cleaned:
                    raise AssertionError(
                        f"Line {rule.lineno}: malformed IMPORT{{program}} line {cleaned!r}"
                    )
                k, v = cleaned.split("=", 1)
                env[k.strip()] = v.strip()

        # Phase 3: assignments (TAG+= and ENV{...}+=) in line order.
        for tok in rule.tokens:
            if tok.key == "TAG":
                tag = _expand_env_substitutions(tok.value, env, lineno=rule.lineno)
                if tag:
                    tags.add(tag)
            elif tok.key == "ENV" and tok.op == "+=":
                assert tok.attr is not None
                val = _expand_env_substitutions(tok.value, env, lineno=rule.lineno)
                existing = env.get(tok.attr, "")
                env[tok.attr] = f"{existing} {val}" if existing else val

        # Phase 4: GOTO takes effect only after the whole line matched and assignments ran.
        goto_token = next((tok for tok in rule.tokens if tok.key == "GOTO"), None)
        if goto_token is not None:
            idx = labels[goto_token.value]
        else:
            idx += 1

    return EvalResult(env=env, tags=frozenset(tags), imports=tuple(imports))


def _strip_double_quoted_values(line: str) -> str:
    """Replace double-quoted values with empty quotes so static key scans ignore literals."""
    return re.sub(r'"(?:\\.|[^"\\])*"', '""', line)


def _find_negated_parent_chain_keys(text: str) -> list[tuple[int, str, str]]:
    """Return ``(lineno, key, raw_line)`` for every negated parent-chain match in ``text``."""
    findings: list[tuple[int, str, str]] = []
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        unquoted = _strip_double_quoted_values(stripped)
        for match in _NEGATED_PARENT_KEY_RE.finditer(unquoted):
            findings.append((lineno, match.group("key"), stripped))
    return findings


def _repo_udev_rule_files() -> list[Path]:
    files = sorted(_DEPLOY_DIR.rglob("*.rules"))
    assert files, f"No *.rules files found under {_DEPLOY_DIR}"
    return files


def _probe_udevadm_verify(binary: str | None = None) -> tuple[str | None, str | None]:
    """Return ``(udevadm_path, None)`` if ``udevadm verify`` works, else ``(None, reason)``."""
    resolved = binary if binary is not None else shutil.which("udevadm")
    if resolved is None:
        return None, "udevadm is not on PATH; cannot verify udev rules"
    try:
        probe = subprocess.run(
            [resolved, "verify", "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        return None, f"udevadm could not be executed ({exc})"
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout).strip().splitlines()
        hint = detail[-1] if detail else f"exit {probe.returncode}"
        return None, f"udevadm at {resolved} does not support 'verify' ({hint})"
    return resolved, None


def _require_udevadm_verify(binary: str | None = None) -> str:
    """Return ``udevadm`` supporting ``verify``, or skip/fail per native-tools policy."""
    resolved, reason = _probe_udevadm_verify(binary=binary)
    if resolved is not None:
        return resolved
    assert reason is not None
    if os.environ.get("SILVASONIC_REQUIRE_NATIVE_TOOLS") == "1":
        pytest.fail(f"SILVASONIC_REQUIRE_NATIVE_TOOLS=1 but {reason}")
    pytest.skip(reason)


@pytest.mark.unit
class TestRecorderUdevRuleEvaluation:
    """R2: evaluate ``deploy/native/udev/90-silvasonic-recorder.rules`` on 7 event cases."""

    def test_case_1_usb_card_change_initialized_sets_tag_and_want(self) -> None:
        rule_text = _RECORDER_RULE.read_text(encoding="utf-8")
        result = evaluate_udev_rules(
            rule_text,
            action="change",
            chain=_USB_CARD_CHAIN,
            initial_env={"SOUND_INITIALIZED": "1"},
            import_program=lambda _cmd: f"SILVASONIC_DEVICE_ID={_INVENTED_ID}\n",
        )
        assert result.imports == (_IDENTIFY_CMD,)
        assert "systemd" in result.tags
        assert result.env.get("SYSTEMD_WANTS") == f"silvasonic-recorder@{_INVENTED_ID}.service"

    def test_case_2_usb_card_add_initialized_sets_tag_and_want(self) -> None:
        rule_text = _RECORDER_RULE.read_text(encoding="utf-8")
        result = evaluate_udev_rules(
            rule_text,
            action="add",
            chain=_USB_CARD_CHAIN,
            initial_env={"SOUND_INITIALIZED": "1"},
            import_program=lambda _cmd: f"SILVASONIC_DEVICE_ID={_INVENTED_ID}\n",
        )
        assert result.imports == (_IDENTIFY_CMD,)
        assert "systemd" in result.tags
        assert result.env.get("SYSTEMD_WANTS") == f"silvasonic-recorder@{_INVENTED_ID}.service"

    def test_case_3_usb_card_without_sound_initialized_skips_import_and_tag(self) -> None:
        rule_text = _RECORDER_RULE.read_text(encoding="utf-8")
        result = evaluate_udev_rules(
            rule_text,
            action="change",
            chain=_USB_CARD_CHAIN,
            initial_env={},
            import_program=lambda _cmd: f"SILVASONIC_DEVICE_ID={_INVENTED_ID}\n",
        )
        assert result.imports == ()
        assert "systemd" not in result.tags
        assert "SYSTEMD_WANTS" not in result.env

    def test_case_4_usb_card_refused_device_imports_without_tag_or_want(self) -> None:
        rule_text = _RECORDER_RULE.read_text(encoding="utf-8")
        result = evaluate_udev_rules(
            rule_text,
            action="change",
            chain=_USB_CARD_CHAIN,
            initial_env={"SOUND_INITIALIZED": "1"},
            import_program=lambda _cmd: "",
        )
        assert result.imports == (_IDENTIFY_CMD,)
        assert "systemd" not in result.tags
        assert "SYSTEMD_WANTS" not in result.env

    def test_case_5_platform_sound_card_skips_import_and_tag(self) -> None:
        rule_text = _RECORDER_RULE.read_text(encoding="utf-8")
        result = evaluate_udev_rules(
            rule_text,
            action="change",
            chain=_PLATFORM_CARD_CHAIN,
            initial_env={"SOUND_INITIALIZED": "1"},
            import_program=lambda _cmd: f"SILVASONIC_DEVICE_ID={_INVENTED_ID}\n",
        )
        assert result.imports == ()
        assert "systemd" not in result.tags
        assert "SYSTEMD_WANTS" not in result.env

    @pytest.mark.parametrize("child_kernel", ["pcmC0D0c", "controlC0"])
    def test_case_6_child_pcm_or_control_device_below_usb_card_skips_import(
        self, child_kernel: str
    ) -> None:
        rule_text = _RECORDER_RULE.read_text(encoding="utf-8")
        child_chain = (("sound", child_kernel), *_USB_CARD_CHAIN)
        result = evaluate_udev_rules(
            rule_text,
            action="change",
            chain=child_chain,
            initial_env={"SOUND_INITIALIZED": "1"},
            import_program=lambda _cmd: f"SILVASONIC_DEVICE_ID={_INVENTED_ID}\n",
        )
        assert result.imports == ()
        assert "systemd" not in result.tags
        assert "SYSTEMD_WANTS" not in result.env

    def test_case_7_remove_event_skips_import(self) -> None:
        rule_text = _RECORDER_RULE.read_text(encoding="utf-8")
        result = evaluate_udev_rules(
            rule_text,
            action="remove",
            chain=_USB_CARD_CHAIN,
            initial_env={"SOUND_INITIALIZED": "1"},
            import_program=lambda _cmd: f"SILVASONIC_DEVICE_ID={_INVENTED_ID}\n",
        )
        assert result.imports == ()
        assert "systemd" not in result.tags
        assert "SYSTEMD_WANTS" not in result.env

    @pytest.mark.parametrize(
        ("unsupported_rule", "expected_match"),
        [
            ('ATTR{idVendor}=="0869", TAG+="systemd"\n', r"unknown udev key 'ATTR'"),
            ('ACTION=="add", RUN+="/bin/true"\n', r"unknown udev key 'RUN'"),
            ('ENV{FOO}:="bar"\n', r"unsupported ENV token"),
            ('TAG="systemd"\n', r"unsupported TAG token"),
            ('IMPORT{builtin}="usb_id"\n', r"unsupported IMPORT token"),
            ('ENV{SYSTEMD_WANTS}+="$kernel.service"\n', r"unsupported udev substitution"),
            ('ENV{SYSTEMD_WANTS}+="%k.service"\n', r"unsupported udev substitution"),
            ('KERNEL=="$env{CARD}"\n', r"substitution in match value"),
            ('ENV{SOUND_INITIALIZED}=="%k"\n', r"substitution in match value"),
            ('SUBSYSTEMS=="$subsys"\n', r"substitution in match value"),
            ('GOTO="missing_label"\n', r"has no matching LABEL"),
            ('LABEL="top"\nGOTO="top"\n', r"backward GOTO"),
            ('ENV{FOO}+="1", ENV{FOO}=="1"\n', r"cannot order"),
            ('IMPORT{program}="/bin/true", ENV{FOO}=="1"\n', r"cannot order"),
            ('ENV{FOO}+="1", IMPORT{program}="/bin/true"\n', r"cannot order"),
            ('IMPORT{program}="/bin/true", IMPORT{program}="/bin/true"\n', r"cannot order"),
            ('GOTO="a", GOTO="b"\nLABEL="a"\nLABEL="b"\n', r"multiple GOTO"),
            ('LABEL="a", TAG+="systemd"\n', r"LABEL must appear alone"),
            ('LABEL="dup"\nLABEL="dup"\n', r"duplicate LABEL"),
            ('ACTION=="add", \\\nTAG+="systemd"\n', r"line continuations are not supported"),
        ],
    )
    def test_evaluator_fails_on_unknown_keys_operators_or_substitutions(
        self, unsupported_rule: str, expected_match: str
    ) -> None:
        with pytest.raises(AssertionError, match=expected_match):
            evaluate_udev_rules(
                unsupported_rule,
                action="add",
                chain=_USB_CARD_CHAIN,
                initial_env={"SOUND_INITIALIZED": "1"},
            )

    @pytest.mark.parametrize(
        ("first_line", "expected_tags"),
        [
            ('GOTO="skip", ACTION=="remove"', frozenset({"reached"})),
            ('GOTO="skip", SUBSYSTEM=="block"', frozenset({"reached"})),
            ('GOTO="skip", ENV{SOUND_INITIALIZED}=="0"', frozenset({"reached"})),
            ('TAG+="not_applied", GOTO="skip", ACTION=="remove"', frozenset({"reached"})),
            (
                'GOTO="skip", TAG+="applied_before_jump", ACTION=="add"',
                frozenset({"applied_before_jump"}),
            ),
        ],
    )
    def test_evaluator_applies_matches_before_assignments_and_goto_after_line_matches(
        self, first_line: str, expected_tags: frozenset[str]
    ) -> None:
        rule = f'{first_line}\nTAG+="reached"\nLABEL="skip"\n'
        result = evaluate_udev_rules(
            rule,
            action="add",
            chain=_USB_CARD_CHAIN,
            initial_env={"SOUND_INITIALIZED": "1"},
        )
        assert result.tags == expected_tags

    def test_evaluator_appends_space_separated_env_values(self) -> None:
        rule = (
            'ENV{SILVASONIC_DEVICE_ID}=="?*", TAG+="systemd", '
            'ENV{SYSTEMD_WANTS}+="silvasonic-recorder@$env{SILVASONIC_DEVICE_ID}.service"\n'
        )
        result = evaluate_udev_rules(
            rule,
            action="change",
            chain=_USB_CARD_CHAIN,
            initial_env={
                "SILVASONIC_DEVICE_ID": _INVENTED_ID,
                "SYSTEMD_WANTS": "existing.service",
            },
        )
        assert (
            result.env["SYSTEMD_WANTS"]
            == f"existing.service silvasonic-recorder@{_INVENTED_ID}.service"
        )
        assert result.tags == frozenset({"systemd"})


@pytest.mark.unit
class TestUdevRuleStaticGuardsAndVerify:
    """R3 & R4: static negated-parent-key ban and ``udevadm verify --no-style``."""

    def test_no_udev_rule_file_uses_negated_parent_chain_key(self) -> None:
        violations: list[str] = []
        for rule_file in _repo_udev_rule_files():
            rel = rule_file.relative_to(_ROOT)
            for lineno, key, raw_line in _find_negated_parent_chain_keys(
                rule_file.read_text(encoding="utf-8")
            ):
                violations.append(f"{rel}:{lineno}: {key}!= in {raw_line!r}")

        assert not violations, (
            "Negated parent-chain match key(s) found in udev rules. Per udev(7), parent-chain "
            "keys (SUBSYSTEMS, KERNELS, DRIVERS, ATTRS{...}) walk upward from the device itself "
            "and match as soon as any single device in the chain satisfies the operator — so "
            "`!=` matches the event device itself whenever its own value differs and skips the "
            'rule for every device. Use the positive idiom (`KEY=="...", GOTO="..."`, '
            '`GOTO="..._end"`, `LABEL="..."`) instead:\n  - ' + "\n  - ".join(violations)
        )

    @pytest.mark.parametrize(
        ("sample", "expected_keys"),
        [
            ('SUBSYSTEMS!="usb", GOTO="end"\n', ["SUBSYSTEMS"]),
            ('KERNELS!="1-1", GOTO="end"\n', ["KERNELS"]),
            ('DRIVERS!="snd-usb-audio", GOTO="end"\n', ["DRIVERS"]),
            ('ATTRS{idVendor}!="0869", GOTO="end"\n', ["ATTRS{idVendor}"]),
            (
                '# Positive SUBSYSTEMS=="usb" avoids broken SUBSYSTEMS!="usb".\n'
                'SUBSYSTEMS=="usb", GOTO="usb"\n'
                'ATTRS{idVendor}=="0869", GOTO="usb"\n'
                'ENV{NOTE}=="SUBSYSTEMS!=usb"\n',
                [],
            ),
        ],
    )
    def test_negated_parent_chain_guard_catches_all_four_keys(
        self, sample: str, expected_keys: list[str]
    ) -> None:
        found = [key for _lineno, key, _raw in _find_negated_parent_chain_keys(sample)]
        assert found == expected_keys

    def test_all_udev_rule_files_pass_udevadm_verify(self) -> None:
        udevadm = _require_udevadm_verify()
        for rule_file in _repo_udev_rule_files():
            proc = subprocess.run(
                [udevadm, "verify", "--no-style", str(rule_file)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, (
                f"udevadm verify --no-style failed on {rule_file.relative_to(_ROOT)} "
                f"(exit {proc.returncode}):\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )

    def test_udevadm_verify_policy_skips_by_default_and_fails_when_required(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1. Missing udevadm on PATH.
        monkeypatch.setattr(shutil, "which", lambda _cmd: None)
        monkeypatch.delenv("SILVASONIC_REQUIRE_NATIVE_TOOLS", raising=False)
        with pytest.raises(pytest.skip.Exception, match="udevadm is not on PATH"):
            _require_udevadm_verify()

        monkeypatch.setenv("SILVASONIC_REQUIRE_NATIVE_TOOLS", "1")
        with pytest.raises(pytest.fail.Exception, match="SILVASONIC_REQUIRE_NATIVE_TOOLS=1"):
            _require_udevadm_verify()

        # 2. udevadm present, but without the `verify` subcommand.
        fake_udevadm = tmp_path / "fake-udevadm"
        fake_udevadm.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "sys.stderr.write('Unknown command verb verify.\\n')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        fake_udevadm.chmod(0o755)

        monkeypatch.delenv("SILVASONIC_REQUIRE_NATIVE_TOOLS", raising=False)
        with pytest.raises(pytest.skip.Exception, match="does not support 'verify'"):
            _require_udevadm_verify(binary=str(fake_udevadm))

        monkeypatch.setenv("SILVASONIC_REQUIRE_NATIVE_TOOLS", "1")
        with pytest.raises(
            pytest.fail.Exception,
            match=r"SILVASONIC_REQUIRE_NATIVE_TOOLS=1.*does not support 'verify'",
        ):
            _require_udevadm_verify(binary=str(fake_udevadm))
