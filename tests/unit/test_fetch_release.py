"""Unit tests for ``scripts/fetch_release.py`` (WP-R2c P-8, R5).

Exercises ``fetch_release.py`` against a fake ``gh`` executable on ``PATH``:
- downloads a green CI run's release artefact into the target directory and
  verifies the embedded ``manifest.json`` and every artefact checksum;
- supports selecting a single architecture (``--arch arm64``) or all;
- refuses runs that are not green (failed, in-progress, cancelled, or absent)
  without invoking ``gh run download``;
- refuses a tarball whose manifest is corrupted or belongs to another commit,
  leaving the destination directory clean.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _ROOT / "scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import build_release  # noqa: E402
import fetch_release  # noqa: E402


def _make_valid_tarball(
    tmp_path: Path,
    *,
    commit: str,
    arch: str = "arm64",
    version: str = "0.13.0",
    tamper_binary: bool = False,
) -> Path:
    """Create a real release ``.tar.zst`` (optionally corrupted) for fake ``gh``."""
    repo = tmp_path / f"repo-{arch}-{commit[:8]}-{tamper_binary}"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "silvasonic"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    for name in ("recorder-config", "service-status", "segment-journal", "release-manifest"):
        cdir = repo / "contracts" / name
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "schema.json").write_text(
            json.dumps({"x-contract-name": name, "x-contract-version": "1.0.0"}),
            encoding="utf-8",
        )
    native = repo / "deploy" / "native"
    (native / "systemd").mkdir(parents=True, exist_ok=True)
    (native / "udev").mkdir(parents=True, exist_ok=True)
    (native / "tmpfiles").mkdir(parents=True, exist_ok=True)
    (native / "sysusers").mkdir(parents=True, exist_ok=True)
    for script in ("install.py", "accept_recorder.py"):
        p = native / script
        p.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        p.chmod(0o755)
    (native / "systemd" / "silvasonic-recorder@.service").write_text("[Unit]\n", encoding="utf-8")
    (native / "systemd" / "silvasonic-capture.slice").write_text("[Slice]\n", encoding="utf-8")
    (native / "udev" / "90-silvasonic-recorder.rules").write_text("# udev\n", encoding="utf-8")
    (native / "tmpfiles" / "silvasonic.conf").write_text(
        "d /run/silvasonic 0755 silvasonic silvasonic -\n", encoding="utf-8"
    )
    (native / "sysusers" / "silvasonic.conf").write_text(
        'u silvasonic 450 "Silvasonic Station Service" /var/lib/silvasonic /usr/sbin/nologin\n',
        encoding="utf-8",
    )
    binary = repo / "recorder-bin"
    binary.write_bytes(b"\x7fELFfake-binary")
    binary.chmod(0o755)

    out_dir = tmp_path / f"built-{arch}-{commit[:8]}-{tamper_binary}"
    res = build_release.package_release(
        repo_root=repo,
        binary_path=binary,
        arch=arch,
        commit=commit,
        output_dir=out_dir,
        built_at="2026-12-10T14:00:00Z",
    )
    if not tamper_binary:
        return res.tarball_path

    # Rewrite tarball with corrupted binary bytes but original manifest digest.
    raw = build_release._compress_zstd  # sanity check compressor helper exists
    assert callable(raw)
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        bad_bytes = b"\x7fELFcorrupted"
        manifest = {
            "contract_version": 1,
            "version": version,
            "commit": commit,
            "built_at": "2026-12-10T14:00:00Z",
            "target_arch": build_release.ARCH_TO_TARGET[arch],
            "target_os": "debian-13",
            "contracts": {"release-manifest": "1.0.0"},
            "artifacts": [
                {
                    "path": "bin/silvasonic-recorder",
                    "kind": "binary",
                    "size_bytes": len(bad_bytes),
                    "sha256": hashlib.sha256(b"different").hexdigest(),
                    "executable": True,
                }
            ],
        }
        for name, data in (
            ("bin/silvasonic-recorder", bad_bytes),
            ("manifest.json", json.dumps(manifest).encode("utf-8")),
        ):
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))
    res.tarball_path.write_bytes(build_release._compress_zstd(tar_buf.getvalue()))
    return res.tarball_path


def _install_fake_gh(
    tmp_path: Path,
    *,
    runs: list[dict[str, Any]],
    artifacts_by_name: dict[str, Path],
) -> tuple[Path, Path]:
    """Create a fake ``gh`` binary on a temp bin dir and return ``(bin_dir, log_file)``."""
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir(exist_ok=True)
    log_file = tmp_path / "gh-calls.jsonl"
    state_file = tmp_path / "gh-state.json"
    state_file.write_text(
        json.dumps(
            {
                "runs": runs,
                "artifacts": {k: str(v) for k, v in artifacts_by_name.items()},
            }
        ),
        encoding="utf-8",
    )

    gh_script = bin_dir / "gh"
    gh_script.write_text(
        f"""#!{sys.executable}
import fnmatch
import json
import shutil
import sys
from pathlib import Path

log_file = Path({str(log_file)!r})
state = json.loads(Path({str(state_file)!r}).read_text(encoding="utf-8"))
args = sys.argv[1:]
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

if args[:2] == ["run", "list"]:
    print(json.dumps(state["runs"]))
    sys.exit(0)

if args[:2] == ["run", "download"]:
    out_dir = Path(".")
    name = None
    pattern = None
    i = 3
    while i < len(args):
        if args[i] in ("-D", "--dir"):
            out_dir = Path(args[i + 1])
            i += 2
        elif args[i] in ("-n", "--name"):
            name = args[i + 1]
            i += 2
        elif args[i] in ("-p", "--pattern"):
            pattern = args[i + 1]
            i += 2
        else:
            i += 1
    out_dir.mkdir(parents=True, exist_ok=True)
    matched = []
    for art_name, src in state["artifacts"].items():
        if name is not None and art_name == name:
            matched.append((art_name, Path(src)))
        elif pattern is not None and fnmatch.fnmatch(art_name, pattern):
            matched.append((art_name, Path(src)))
    if not matched:
        print("no matching artifact", file=sys.stderr)
        sys.exit(1)
    for art_name, src in matched:
        if pattern is not None:
            dest_dir = out_dir / art_name
            dest_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest_dir / src.name)
        else:
            shutil.copy2(src, out_dir / src.name)
    sys.exit(0)

print(f"unsupported fake gh args: {{args}}", file=sys.stderr)
sys.exit(2)
""",
        encoding="utf-8",
    )
    gh_script.chmod(gh_script.stat().st_mode | stat.S_IEXEC)
    return bin_dir, log_file


def _run_fetch(
    bin_dir: Path, argv: list[str], monkeypatch: pytest.MonkeyPatch
) -> tuple[int, dict[str, Any]]:
    """Run ``fetch_release.main`` with fake ``gh`` first on ``PATH``."""
    old_path = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{old_path}")
    proc = subprocess.run(
        [sys.executable, str(_SCRIPTS / "fetch_release.py"), *argv],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{old_path}"},
        check=False,
    )
    raw = proc.stdout.strip() or proc.stderr.strip()
    return proc.returncode, json.loads(raw)


@pytest.mark.unit
class TestFetchRelease:
    """``scripts/fetch_release.py`` downloads and verifies green CI artefacts via ``gh``."""

    def test_fetches_and_verifies_green_ci_run_all_arches(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        commit = "0123456789abcdef0123456789abcdef01234567"
        arm_tb = _make_valid_tarball(tmp_path, commit=commit, arch="arm64")
        amd_tb = _make_valid_tarball(tmp_path, commit=commit, arch="amd64")
        bin_dir, log_file = _install_fake_gh(
            tmp_path,
            runs=[
                {
                    "databaseId": 1001,
                    "headSha": commit,
                    "event": "push",
                    "headBranch": "main",
                    "status": "completed",
                    "conclusion": "success",
                    "createdAt": "2026-12-10T14:05:00Z",
                    "url": "https://github.com/example/repo/actions/runs/1001",
                }
            ],
            artifacts_by_name={
                f"silvasonic-release-{commit}-arm64": arm_tb,
                f"silvasonic-release-{commit}-amd64": amd_tb,
            },
        )
        dest = tmp_path / "releases"

        code, payload = _run_fetch(bin_dir, [commit[:8], "--output-dir", str(dest)], monkeypatch)

        assert code == 0
        assert payload["ok"] is True
        assert payload["commit"] == commit
        assert payload["run_id"] == 1001
        assert len(payload["files"]) == 2
        assert (dest / arm_tb.name).is_file()
        assert (dest / amd_tb.name).is_file()
        calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        assert any(c[:2] == ["run", "download"] for c in calls)

    def test_fetches_single_architecture_when_requested(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        commit = "abcdef0123456789abcdef0123456789abcdef01"
        arm_tb = _make_valid_tarball(tmp_path, commit=commit, arch="arm64")
        bin_dir, _ = _install_fake_gh(
            tmp_path,
            runs=[
                {
                    "databaseId": 2002,
                    "headSha": commit,
                    "event": "push",
                    "headBranch": "main",
                    "status": "completed",
                    "conclusion": "success",
                    "createdAt": "2026-12-10T14:10:00Z",
                    "url": "https://github.com/example/repo/actions/runs/2002",
                }
            ],
            artifacts_by_name={f"silvasonic-release-{commit}-arm64": arm_tb},
        )
        dest = tmp_path / "releases"

        code, payload = _run_fetch(
            bin_dir,
            [commit, "--arch", "arm64", "--output-dir", str(dest)],
            monkeypatch,
        )

        assert code == 0
        assert payload["ok"] is True
        assert [Path(f["path"]).name for f in payload["files"]] == [arm_tb.name]
        assert (dest / arm_tb.name).is_file()

    @pytest.mark.parametrize(
        ("status", "conclusion"),
        [
            ("completed", "failure"),
            ("completed", "cancelled"),
            ("in_progress", ""),
            ("queued", None),
        ],
    )
    def test_refuses_non_green_ci_run_without_downloading(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        status: str,
        conclusion: str | None,
    ) -> None:
        commit = "1111111122222222333333334444444455555555"
        arm_tb = _make_valid_tarball(tmp_path, commit=commit, arch="arm64")
        bin_dir, log_file = _install_fake_gh(
            tmp_path,
            runs=[
                {
                    "databaseId": 3003,
                    "headSha": commit,
                    "event": "push",
                    "headBranch": "main",
                    "status": status,
                    "conclusion": conclusion,
                    "createdAt": "2026-12-10T14:12:00Z",
                }
            ],
            artifacts_by_name={f"silvasonic-release-{commit}-arm64": arm_tb},
        )
        dest = tmp_path / "releases"

        code, payload = _run_fetch(bin_dir, [commit, "--output-dir", str(dest)], monkeypatch)

        assert code != 0
        assert payload["ok"] is False
        assert not dest.exists() or not list(dest.glob("*.tar.zst"))
        calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        assert not any(c[:2] == ["run", "download"] for c in calls)

    def test_refuses_corrupted_tarball_and_leaves_output_dir_clean(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        commit = "2222222233333333444444445555555566666666"
        bad_tb = _make_valid_tarball(tmp_path, commit=commit, arch="arm64", tamper_binary=True)
        bin_dir, _ = _install_fake_gh(
            tmp_path,
            runs=[
                {
                    "databaseId": 4004,
                    "headSha": commit,
                    "event": "push",
                    "headBranch": "main",
                    "status": "completed",
                    "conclusion": "success",
                    "createdAt": "2026-12-10T14:15:00Z",
                }
            ],
            artifacts_by_name={f"silvasonic-release-{commit}-arm64": bad_tb},
        )
        dest = tmp_path / "releases"

        code, payload = _run_fetch(
            bin_dir,
            [commit, "--arch", "arm64", "--output-dir", str(dest)],
            monkeypatch,
        )

        assert code != 0
        assert payload["ok"] is False
        assert "sha256" in payload["error"].lower()
        assert not (dest.exists() and list(dest.glob("*.tar.zst")))

    def test_refuses_tarball_whose_manifest_commit_mismatches_requested_commit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        requested = "3333333344444444555555556666666677777777"
        other = "9999999988888888777777776666666655555555"
        wrong_tb = _make_valid_tarball(tmp_path, commit=other, arch="arm64")
        bin_dir, _ = _install_fake_gh(
            tmp_path,
            runs=[
                {
                    "databaseId": 5005,
                    "headSha": requested,
                    "event": "push",
                    "headBranch": "main",
                    "status": "completed",
                    "conclusion": "success",
                    "createdAt": "2026-12-10T14:16:00Z",
                }
            ],
            artifacts_by_name={f"silvasonic-release-{requested}-arm64": wrong_tb},
        )
        dest = tmp_path / "releases"

        code, payload = _run_fetch(
            bin_dir,
            [requested, "--arch", "arm64", "--output-dir", str(dest)],
            monkeypatch,
        )

        assert code != 0
        assert payload["ok"] is False
        assert "commit" in payload["error"].lower()
        assert not (dest.exists() and list(dest.glob("*.tar.zst")))
        assert hasattr(fetch_release, "main")

    def test_refuses_ambiguous_short_commit_prefix(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        commit_a = "abcdef0111111111111111111111111111111111"
        commit_b = "abcdef0222222222222222222222222222222222"
        tb_a = _make_valid_tarball(tmp_path, commit=commit_a, arch="arm64")
        tb_b = _make_valid_tarball(tmp_path, commit=commit_b, arch="arm64")
        bin_dir, log_file = _install_fake_gh(
            tmp_path,
            runs=[
                {
                    "databaseId": 6001,
                    "headSha": commit_a,
                    "event": "push",
                    "headBranch": "main",
                    "status": "completed",
                    "conclusion": "success",
                    "createdAt": "2026-12-10T14:20:00Z",
                },
                {
                    "databaseId": 6002,
                    "headSha": commit_b,
                    "event": "push",
                    "headBranch": "main",
                    "status": "completed",
                    "conclusion": "success",
                    "createdAt": "2026-12-10T14:25:00Z",
                },
            ],
            artifacts_by_name={
                f"silvasonic-release-{commit_a}-arm64": tb_a,
                f"silvasonic-release-{commit_b}-arm64": tb_b,
            },
        )
        dest = tmp_path / "releases"

        code, payload = _run_fetch(bin_dir, ["abcdef0", "--output-dir", str(dest)], monkeypatch)

        assert code != 0
        assert payload["ok"] is False
        assert "ambiguous" in payload["error"].lower()
        calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        assert not any(c[:2] == ["run", "download"] for c in calls)

    @pytest.mark.parametrize(
        "mutation",
        ["forbidden_kind", "missing_built_at", "empty_contracts", "empty_target_os"],
    )
    def test_refuses_schema_invalid_manifest_kind_and_required_fields(
        self, tmp_path: Path, mutation: str
    ) -> None:
        commit = "4444444455555555666666667777777788888888"
        payload = b"\x7fELFvalid"
        manifest: dict[str, Any] = {
            "contract_version": 1,
            "version": "0.13.0",
            "commit": commit,
            "built_at": "2026-12-10T14:00:00Z",
            "target_arch": "aarch64",
            "target_os": "debian-13",
            "contracts": {"release-manifest": "1.0.0"},
            "artifacts": [
                {
                    "path": "bin/silvasonic-recorder",
                    "kind": "binary",
                    "size_bytes": len(payload),
                    "sha256": hashlib.sha256(payload).hexdigest(),
                    "executable": True,
                }
            ],
        }
        if mutation == "forbidden_kind":
            manifest["artifacts"][0]["kind"] = "polkit_rule"
        elif mutation == "missing_built_at":
            del manifest["built_at"]
        elif mutation == "empty_contracts":
            manifest["contracts"] = {}
        elif mutation == "empty_target_os":
            manifest["target_os"] = ""

        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
            for name, data in (
                ("bin/silvasonic-recorder", payload),
                ("manifest.json", json.dumps(manifest).encode("utf-8")),
            ):
                info = tarfile.TarInfo(name=name)
                info.size = len(data)
                info.mode = 0o644
                tf.addfile(info, io.BytesIO(data))
        tb = tmp_path / f"silvasonic-0.13.0+{commit[:8]}-linux-arm64.tar.zst"
        tb.write_bytes(build_release._compress_zstd(tar_buf.getvalue()))

        with pytest.raises(fetch_release.FetchReleaseError):
            fetch_release.verify_tarball_manifest(tb, expected_commit=commit)

    def test_main_outermost_json_error_boundary_and_help_exit_codes(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("synthetic fetch crash")

        monkeypatch.setattr(fetch_release, "fetch_release", _boom)
        code = fetch_release.main(["01234567", "--output-dir", str(tmp_path)])
        captured = capsys.readouterr()

        assert code == 1
        assert "RuntimeError: synthetic fetch crash" in captured.err
        payload = json.loads(captured.out)
        assert payload["ok"] is False
        assert payload["error_type"] == "RuntimeError"
        assert "synthetic fetch crash" in payload["error"]

        help_text = fetch_release.build_parser().format_help()
        assert "exit codes" in help_text.lower()

    def test_decompress_zstd_cli_fallback_when_stdlib_zstd_unavailable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_import = fetch_release.importlib.import_module

        def _no_stdlib_zstd(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "compression.zstd":
                raise ImportError("simulated Python 3.13 without compression.zstd")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(fetch_release.importlib, "import_module", _no_stdlib_zstd)

        # 1. Missing zstd binary raises FetchReleaseError.
        monkeypatch.setattr(fetch_release.shutil, "which", lambda _cmd: None)
        with pytest.raises(fetch_release.FetchReleaseError, match="zstd"):
            fetch_release._decompress_zstd(b"frame")

        # 2. Working fake zstd CLI returns decoded stdout.
        fake_zstd = tmp_path / "zstd"
        fake_zstd.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "data = sys.stdin.buffer.read()\n"
            "assert sys.argv[1:] == ['-dc']\n"
            "sys.stdout.buffer.write(data.removeprefix(b'ZSTD:'))\n",
            encoding="utf-8",
        )
        fake_zstd.chmod(0o755)
        monkeypatch.setattr(fetch_release.shutil, "which", lambda _cmd: str(fake_zstd))
        assert fetch_release._decompress_zstd(b"ZSTD:decoded") == b"decoded"

        # 3. Failing zstd CLI raises FetchReleaseError.
        bad_zstd = tmp_path / "zstd-fail"
        bad_zstd.write_text(
            f"#!{sys.executable}\nimport sys\nsys.stderr.write('corrupt frame\\n')\nsys.exit(1)\n",
            encoding="utf-8",
        )
        bad_zstd.chmod(0o755)
        monkeypatch.setattr(fetch_release.shutil, "which", lambda _cmd: str(bad_zstd))
        with pytest.raises(fetch_release.FetchReleaseError, match="corrupt frame"):
            fetch_release._decompress_zstd(b"bad")

    @pytest.mark.parametrize(
        ("event", "branch"),
        [
            ("pull_request", "feature/pr-branch"),
            ("pull_request", "main"),
            ("push", "feature/not-main"),
            ("workflow_dispatch", "main"),
        ],
    )
    def test_o6_refuses_non_main_or_non_push_green_runs(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        event: str,
        branch: str,
    ) -> None:
        """O-6: Only completed successful 'push' runs on 'main' may be fetched."""
        commit = "7777777788888888999999990000000011111111"
        arm_tb = _make_valid_tarball(tmp_path, commit=commit, arch="arm64")
        bin_dir, log_file = _install_fake_gh(
            tmp_path,
            runs=[
                {
                    "databaseId": 7001,
                    "headSha": commit,
                    "event": event,
                    "headBranch": branch,
                    "status": "completed",
                    "conclusion": "success",
                    "createdAt": "2026-12-10T14:30:00Z",
                }
            ],
            artifacts_by_name={f"silvasonic-release-{commit}-arm64": arm_tb},
        )
        dest = tmp_path / "releases"
        code, payload = _run_fetch(
            bin_dir, [commit, "--arch", "arm64", "--output-dir", str(dest)], monkeypatch
        )
        assert code != 0
        assert payload["ok"] is False
        assert "main" in payload["error"] or "push" in payload["error"]
        assert not (dest.exists() and list(dest.glob("*.tar.zst")))
        calls = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        assert not any(c[:2] == ["run", "download"] for c in calls)

    @pytest.mark.parametrize(
        ("requested_arch", "served_arch"),
        [
            ("arm64", "amd64"),
            ("amd64", "arm64"),
        ],
    )
    def test_f4_refuses_wrong_manifest_target_arch_and_leaves_output_dir_empty(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        requested_arch: str,
        served_arch: str,
    ) -> None:
        """F-4: fetch_release refuses a tarball whose manifest target_arch mismatches --arch."""
        commit = "8888888899999999000000001111111122222222"
        wrong_tb = _make_valid_tarball(tmp_path, commit=commit, arch=served_arch)
        bin_dir, _ = _install_fake_gh(
            tmp_path,
            runs=[
                {
                    "databaseId": 8001,
                    "headSha": commit,
                    "event": "push",
                    "headBranch": "main",
                    "status": "completed",
                    "conclusion": "success",
                    "createdAt": "2026-12-10T14:30:00Z",
                }
            ],
            artifacts_by_name={f"silvasonic-release-{commit}-{requested_arch}": wrong_tb},
        )
        dest = tmp_path / "releases"
        code, payload = _run_fetch(
            bin_dir,
            [commit, "--arch", requested_arch, "--output-dir", str(dest)],
            monkeypatch,
        )
        assert code != 0, payload
        assert payload["ok"] is False
        assert "arch" in payload["error"].lower(), payload
        assert not (dest.exists() and list(dest.iterdir()))
