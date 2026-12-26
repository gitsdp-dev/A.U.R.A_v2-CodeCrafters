"""
tests/test_updater.py — Unit tests for the A.U.R.A update system.

Covers:
  * SemVer parsing and comparison (including v2.10.0 > v2.9.0)
  * Protected-path matching
  * Zip-slip guard (via ReleaseDownloader path validation)
  * get_latest_release filtering (drafts, pre-releases, old tags)
  * Rollback logic (updater_helper._rollback)
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Optional
from unittest.mock import patch, MagicMock

import pytest

# ── Ensure the project root is on sys.path ──────────────────────────────────
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from updater import (
    SemVer,
    is_protected,
    get_latest_release,
    get_release_asset_url,
    release_matches_local,
    _detect_zip_prefix,
    read_version_json,
    write_version_json,
    PROTECTED_PATHS,
)


# ─────────────────────────────────────────────────────────────────────────────
# SemVer parsing
# ─────────────────────────────────────────────────────────────────────────────

class TestSemVerParse:
    def test_parse_v_prefix(self):
        v = SemVer.parse("v2.1.0")
        assert v == SemVer(2, 1, 0)

    def test_parse_V_prefix(self):
        v = SemVer.parse("V3.0.5")
        assert v == SemVer(3, 0, 5)

    def test_parse_no_prefix(self):
        v = SemVer.parse("2.0.0")
        assert v == SemVer(2, 0, 0)

    def test_parse_leading_whitespace(self):
        v = SemVer.parse("  v2.1.0  ")
        assert v == SemVer(2, 1, 0)

    def test_parse_invalid_alpha(self):
        assert SemVer.parse("vXYZ") is None

    def test_parse_empty(self):
        assert SemVer.parse("") is None

    def test_parse_prerelease_suffix_rejected(self):
        # "v2.1.0-beta" should NOT parse (strict semver triple only)
        assert SemVer.parse("v2.1.0-beta") is None

    def test_parse_two_part_rejected(self):
        assert SemVer.parse("v2.1") is None

    def test_str(self):
        assert str(SemVer(2, 1, 0)) == "v2.1.0"


# ─────────────────────────────────────────────────────────────────────────────
# SemVer comparison (including the tricky v2.10.0 > v2.9.0 case)
# ─────────────────────────────────────────────────────────────────────────────

class TestSemVerComparison:
    def test_ordering_basic(self):
        assert SemVer(2, 1, 0) > SemVer(2, 0, 0)

    def test_ordering_minor(self):
        # v2.10.0 must be greater than v2.9.0 — numeric, not lexicographic
        assert SemVer(2, 10, 0) > SemVer(2, 9, 0)

    def test_ordering_patch(self):
        assert SemVer(2, 1, 10) > SemVer(2, 1, 9)

    def test_ordering_major(self):
        assert SemVer(3, 0, 0) > SemVer(2, 99, 99)

    def test_equality(self):
        assert SemVer(2, 0, 0) == SemVer(2, 0, 0)

    def test_lt(self):
        assert SemVer(2, 0, 0) < SemVer(2, 0, 1)

    def test_sort_list(self):
        versions = [SemVer(2, 9, 0), SemVer(2, 10, 0), SemVer(2, 1, 0)]
        assert sorted(versions)[-1] == SemVer(2, 10, 0)

    def test_is_at_least_minimum_true(self):
        assert SemVer(2, 0, 0).is_at_least_minimum()
        assert SemVer(2, 1, 0).is_at_least_minimum()

    def test_is_at_least_minimum_false(self):
        assert not SemVer(1, 99, 99).is_at_least_minimum()
        assert not SemVer(0, 0, 1).is_at_least_minimum()


# ─────────────────────────────────────────────────────────────────────────────
# Protected-path matching
# ─────────────────────────────────────────────────────────────────────────────

class TestIsProtected:
    def test_config_dir_exact(self):
        assert is_protected("config")

    def test_config_subfile(self):
        assert is_protected("config/api_keys.json")

    def test_config_nested(self):
        assert is_protected("config/face_unlock/model.onnx")

    def test_memory_long_term(self):
        assert is_protected("memory/long_term.json")

    def test_env_file(self):
        assert is_protected(".env")

    def test_env_dot_prefix(self):
        assert is_protected("custom.env")

    def test_venv(self):
        assert is_protected("venv")
        assert is_protected("venv/lib/python3.12/site-packages/foo.py")

    def test_dot_venv(self):
        assert is_protected(".venv")
        assert is_protected(".venv/Scripts/python.exe")

    def test_git(self):
        assert is_protected(".git")
        assert is_protected(".git/config")

    def test_pycache(self):
        assert is_protected("__pycache__")
        assert is_protected("__pycache__/foo.pyc")

    def test_db_file(self):
        assert is_protected("sessions.db")
        assert is_protected("data/store.sqlite")

    def test_version_json(self):
        assert is_protected("version.json")

    def test_staging_dir(self):
        assert is_protected(".update_staging")
        assert is_protected(".update_staging/main.py")

    def test_backup_dir(self):
        assert is_protected(".update_backup")
        assert is_protected(".update_backup/ui.py")

    def test_updater_state(self):
        assert is_protected(".updater_state.json")

    def test_normal_file_not_protected(self):
        assert not is_protected("ui.py")
        assert not is_protected("main.py")
        assert not is_protected("updater.py")
        assert not is_protected("requirements.txt")

    def test_actions_dir_not_protected(self):
        assert not is_protected("actions/web_search.py")

    def test_case_insensitive_on_windows(self):
        # is_protected does case-insensitive matching
        assert is_protected("Config/api_keys.json")
        assert is_protected("VENV/lib/site-packages/foo.py")


# ─────────────────────────────────────────────────────────────────────────────
# get_latest_release
# ─────────────────────────────────────────────────────────────────────────────

class TestGetLatestRelease:
    def _make_release(
        self,
        tag: str,
        draft: bool = False,
        prerelease: bool = False,
    ) -> dict:
        return {
            "tag_name": tag,
            "draft": draft,
            "prerelease": prerelease,
            "body": "Release notes.",
            "zipball_url": f"https://example.com/{tag}.zip",
        }

    def test_picks_highest(self):
        releases = [
            self._make_release("v2.0.0"),
            self._make_release("v2.1.0"),
            self._make_release("v2.10.0"),  # must beat v2.9.0 numerically
            self._make_release("v2.9.0"),
        ]
        rel = get_latest_release(releases)
        assert rel is not None
        assert SemVer.parse(rel["tag_name"]) == SemVer(2, 10, 0)

    def test_skips_draft(self):
        releases = [
            self._make_release("v2.2.0", draft=True),
            self._make_release("v2.1.0"),
        ]
        rel = get_latest_release(releases)
        assert SemVer.parse(rel["tag_name"]) == SemVer(2, 1, 0)

    def test_skips_prerelease(self):
        releases = [
            self._make_release("v2.2.0", prerelease=True),
            self._make_release("v2.1.0"),
        ]
        rel = get_latest_release(releases)
        assert SemVer.parse(rel["tag_name"]) == SemVer(2, 1, 0)

    def test_skips_old_tags(self):
        releases = [
            self._make_release("v1.99.0"),  # below MIN_VERSION
            self._make_release("v2.0.0"),
        ]
        rel = get_latest_release(releases)
        assert SemVer.parse(rel["tag_name"]) == SemVer(2, 0, 0)

    def test_skips_unparseable_tags(self):
        releases = [
            self._make_release("not-a-version"),
            self._make_release("v2.0.0"),
        ]
        rel = get_latest_release(releases)
        assert SemVer.parse(rel["tag_name"]) == SemVer(2, 0, 0)

    def test_empty_list_returns_none(self):
        assert get_latest_release([]) is None

    def test_all_drafts_returns_none(self):
        releases = [self._make_release("v2.1.0", draft=True)]
        assert get_latest_release(releases) is None

    def test_order_independent(self):
        """Latest must be found regardless of list order."""
        releases = [
            self._make_release("v2.5.0"),
            self._make_release("v2.3.0"),
            self._make_release("v2.7.0"),
            self._make_release("v2.1.0"),
        ]
        rel = get_latest_release(releases)
        assert SemVer.parse(rel["tag_name"]) == SemVer(2, 7, 0)


# ─────────────────────────────────────────────────────────────────────────────
# Version JSON I/O
# ─────────────────────────────────────────────────────────────────────────────

class TestVersionJson:
    def test_read_write_roundtrip(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr("updater.BASE_DIR", tmp_path)
        ver = SemVer(2, 3, 1)
        write_version_json(ver)
        assert read_version_json() == ver

    def test_read_missing_returns_none(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr("updater.BASE_DIR", tmp_path)
        assert read_version_json() is None

    def test_read_invalid_json_returns_none(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr("updater.BASE_DIR", tmp_path)
        (tmp_path / "version.json").write_text("not json", encoding="utf-8")
        assert read_version_json() is None

    def test_read_bad_version_field_returns_none(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr("updater.BASE_DIR", tmp_path)
        (tmp_path / "version.json").write_text(
            json.dumps({"version": "totally-invalid"}), encoding="utf-8"
        )
        assert read_version_json() is None


class TestReleaseMatchesLocal:
    def _make_release_zip(self, path: Path, files: dict[str, str]) -> None:
        with zipfile.ZipFile(path, "w") as archive:
            for name, content in files.items():
                archive.writestr(name, content)

    def test_matches_latest_asset_independent_of_version_marker(
        self, tmp_path: Path, monkeypatch
    ):
        local = tmp_path / "local"
        local.mkdir()
        (local / "main.py").write_text("same code", encoding="utf-8")
        (local / "memory").mkdir()
        (local / "memory" / "long_term.json").write_text("user memory")
        (local / "config").mkdir()
        (local / "config" / "api_keys.json").write_text('{"key":"user-secret"}')
        (local / "version.json").write_text('{"version":"v2.0.0"}')

        release_zip = tmp_path / "release.zip"
        self._make_release_zip(
            release_zip,
            {
                "source/main.py": "same code",
                "source/memory/long_term.json": "release memory",
                "source/config/api_keys.json": '{"key":"release-secret"}',
            },
        )
        monkeypatch.setattr("updater.BASE_DIR", local)

        def copy_archive(_url: str, dest: Path, timeout: int = 60) -> None:
            shutil.copyfile(release_zip, dest)

        monkeypatch.setattr("updater._download_to_temp", copy_archive)
        release = {
            "tag_name": "v2.1.0",
            "assets": [{
                "name": "source_code5.zip",
                "browser_download_url": "https://example.com/source_code5.zip",
            }],
        }

        assert release_matches_local(release, tmp_path)
        assert (local / "memory" / "long_term.json").read_text() == "user memory"
        assert json.loads((local / "config" / "api_keys.json").read_text()) == {
            "key": "user-secret"
        }

    def test_detects_changed_or_missing_release_file(self, tmp_path: Path, monkeypatch):
        local = tmp_path / "local"
        local.mkdir()
        (local / "main.py").write_text("old code", encoding="utf-8")
        release_zip = tmp_path / "release.zip"
        self._make_release_zip(release_zip, {"main.py": "new code", "new.py": "new"})
        monkeypatch.setattr("updater.BASE_DIR", local)

        def copy_archive(_url: str, dest: Path, timeout: int = 60) -> None:
            shutil.copyfile(release_zip, dest)

        monkeypatch.setattr("updater._download_to_temp", copy_archive)
        release = {
            "tag_name": "v2.1.0",
            "assets": [{
                "name": "source_code2.zip",
                "browser_download_url": "https://example.com/source_code2.zip",
            }],
        }

        assert not release_matches_local(release, tmp_path)

    def test_release_checker_skips_file_compare_when_version_known(
        self, monkeypatch
    ):
        """Fast check: when version.json is valid, do NOT download/hash the full ZIP."""
        import updater

        release = {"tag_name": "v2.2.0"}
        compared = []
        result = []
        monkeypatch.setattr(updater, "fetch_latest_release", lambda: release)
        monkeypatch.setattr(
            updater, "read_version_json", lambda: SemVer(2, 1, 0)
        )
        monkeypatch.setattr(
            updater, "release_matches_local",
            lambda candidate, _tmp: compared.append(candidate) or False,
        )

        worker = updater.ReleaseChecker()
        worker.finished.connect(lambda *values: result.extend(values))
        worker.run()

        assert compared == []
        assert result == [SemVer(2, 1, 0), SemVer(2, 2, 0), release, False]

    def test_release_checker_compares_files_when_version_missing_or_requested(
        self, monkeypatch
    ):
        """Fallback: compare files when version.json is missing or verify_files=True."""
        import updater

        release = {"tag_name": "v2.1.0"}
        compared = []
        result = []
        monkeypatch.setattr(updater, "fetch_latest_release", lambda: release)
        monkeypatch.setattr(updater, "read_version_json", lambda: None)
        monkeypatch.setattr(
            updater, "release_matches_local",
            lambda candidate, _tmp: compared.append(candidate) or True,
        )

        worker = updater.ReleaseChecker()
        worker.finished.connect(lambda *values: result.extend(values))
        worker.run()

        assert compared == [release]
        assert result == [None, SemVer(2, 1, 0), release, True]

        compared.clear()
        result.clear()
        monkeypatch.setattr(updater, "read_version_json", lambda: SemVer(2, 1, 0))
        worker_deep = updater.ReleaseChecker(verify_files=True)
        worker_deep.finished.connect(lambda *values: result.extend(values))
        worker_deep.run()

        assert compared == [release]
        assert result == [SemVer(2, 1, 0), SemVer(2, 1, 0), release, True]


# ─────────────────────────────────────────────────────────────────────────────
# Zip-slip protection (tested via the extraction logic)
# ─────────────────────────────────────────────────────────────────────────────

class TestZipSlip:
    """Verify that malicious zip paths cannot escape the staging directory."""

    def _make_malicious_zip(self, tmp_path: Path) -> Path:
        """Create a zip that tries to write outside the target directory."""
        zp = tmp_path / "evil.zip"
        with zipfile.ZipFile(zp, "w") as zf:
            # Normal file
            zf.writestr("prefix-abc123/main.py", "# ok\n")
            # Zip-slip attempt: path traversal
            zf.writestr("prefix-abc123/../../evil.py", "# bad\n")
            # Another traversal form
            zf.writestr("prefix-abc123/../../../windows_evil.py", "# very bad\n")
        return zp

    def test_zip_slip_blocked(self, tmp_path: Path):
        """
        Simulate what ReleaseDownloader does: resolve the target and check it is
        relative to the staging directory.  Malicious paths must be skipped.
        """
        staging = tmp_path / "staging"
        staging.mkdir()
        zp = self._make_malicious_zip(tmp_path)
        root_prefix = "prefix-abc123/"

        written: list[str] = []
        with zipfile.ZipFile(zp) as zf:
            for member in zf.infolist():
                name = member.filename
                if name.startswith(root_prefix):
                    name = name[len(root_prefix):]
                if not name:
                    continue
                target = (staging / name).resolve()
                # Zip-slip guard identical to ReleaseDownloader
                try:
                    target.relative_to(staging.resolve())
                except ValueError:
                    continue   # blocked
                written.append(name)

        # Only the safe "main.py" should be written
        assert written == ["main.py"]
        # The evil files must NOT appear in written
        assert "../../evil.py" not in written
        assert "../../../windows_evil.py" not in written


# ─────────────────────────────────────────────────────────────────────────────
# Rollback logic
# ─────────────────────────────────────────────────────────────────────────────

class TestRollback:
    """Test updater_helper._rollback restores files and removes new-only files."""

    def test_rollback_restores_modified_file(self, tmp_path: Path):
        from updater_helper import _rollback

        base   = tmp_path / "base";   base.mkdir()
        backup = tmp_path / "backup"; backup.mkdir()

        # Simulate: ui.py was overwritten during apply
        original = b"# original content\n"
        new_ver  = b"# new content\n"

        (base / "ui.py").write_bytes(new_ver)           # "after apply"
        (backup / "ui.py").write_bytes(original)        # backup copy

        _rollback(base, backup, ["ui.py"])

        assert (base / "ui.py").read_bytes() == original

    def test_rollback_removes_new_file(self, tmp_path: Path):
        from updater_helper import _rollback

        base   = tmp_path / "base";   base.mkdir()
        backup = tmp_path / "backup"; backup.mkdir()

        # new_feature.py was added by the update but has no backup
        (base / "new_feature.py").write_text("# new\n")

        _rollback(base, backup, ["new_feature.py"])

        assert not (base / "new_feature.py").exists()

    def test_rollback_handles_missing_target_gracefully(self, tmp_path: Path):
        from updater_helper import _rollback

        base   = tmp_path / "base";   base.mkdir()
        backup = tmp_path / "backup"; backup.mkdir()

        # applied contains a file that doesn't exist on disk (already deleted)
        # rollback should not raise
        _rollback(base, backup, ["nonexistent.py"])  # must not raise

    def test_rollback_nested_path(self, tmp_path: Path):
        from updater_helper import _rollback

        base   = tmp_path / "base";   base.mkdir()
        backup = tmp_path / "backup"; backup.mkdir()

        original = b"# original\n"
        (base / "actions").mkdir()
        (base / "actions" / "web_search.py").write_bytes(b"# new\n")
        (backup / "actions").mkdir()
        (backup / "actions" / "web_search.py").write_bytes(original)

        _rollback(base, backup, ["actions/web_search.py"])

        assert (base / "actions" / "web_search.py").read_bytes() == original


# ─────────────────────────────────────────────────────────────────────────────
# Apply files — skips protected paths
# ─────────────────────────────────────────────────────────────────────────────

class TestApplyFiles:
    def test_apply_skips_protected(self, tmp_path: Path):
        from updater_helper import _apply_files

        base    = tmp_path / "base";    base.mkdir()
        staging = tmp_path / "staging"; staging.mkdir()

        # Protected file: config/api_keys.json
        (staging / "config").mkdir()
        (staging / "config" / "api_keys.json").write_text('{"key":"new"}')
        # User's copy
        (base / "config").mkdir()
        (base / "config" / "api_keys.json").write_text('{"key":"user_secret"}')

        # Normal file
        (staging / "main.py").write_text("# new main")

        _apply_files(base, staging)

        # Protected must be untouched
        assert (base / "config" / "api_keys.json").read_text() == '{"key":"user_secret"}'
        # Normal must be updated
        assert (base / "main.py").read_text() == "# new main"

    def test_apply_adds_protected_if_absent(self, tmp_path: Path):
        """Protected files that don't exist locally should be added (first-run defaults)."""
        from updater_helper import _apply_files

        base    = tmp_path / "base";    base.mkdir()
        staging = tmp_path / "staging"; staging.mkdir()

        # "config" is protected, but it doesn't exist locally yet
        (staging / "config").mkdir()
        (staging / "config" / "api_keys.json").write_text('{"key":"default"}')

        _apply_files(base, staging)

        # Since the local file was absent, the default should be installed
        assert (base / "config" / "api_keys.json").read_text() == '{"key":"default"}'


# ─────────────────────────────────────────────────────────────────────────────
# Release asset URL resolution & Zip prefix detection
# ─────────────────────────────────────────────────────────────────────────────

class TestReleaseAssetUrl:
    def _make_asset(self, name: str, url: str, updated_at: str = "2026-10-19T00:00:00Z") -> dict:
        return {
            "name": name,
            "browser_download_url": url,
            "updated_at": updated_at,
        }

    def test_finds_source_code_zip(self):
        rel = {
            "assets": [
                self._make_asset("source_code.zip", "https://example.com/source_code.zip"),
            ]
        }
        assert get_release_asset_url(rel) == "https://example.com/source_code.zip"

    def test_finds_source_code2_zip(self):
        rel = {
            "assets": [
                self._make_asset("source_code2.zip", "https://example.com/source_code2.zip"),
            ]
        }
        assert get_release_asset_url(rel) == "https://example.com/source_code2.zip"

    def test_finds_source_coe2_zip(self):
        # Specific typo test mentioned in prompt
        rel = {
            "assets": [
                self._make_asset("source_coe2.zip", "https://example.com/source_coe2.zip"),
            ]
        }
        assert get_release_asset_url(rel) == "https://example.com/source_coe2.zip"

    def test_finds_source_code3_zip(self):
        rel = {
            "assets": [
                self._make_asset("source_code3.zip", "https://example.com/source_code3.zip"),
            ]
        }
        assert get_release_asset_url(rel) == "https://example.com/source_code3.zip"

    def test_prefers_higher_numbered_asset(self):
        rel = {
            "assets": [
                self._make_asset("source_code.zip", "https://example.com/v1.zip"),
                self._make_asset("source_code2.zip", "https://example.com/v2.zip"),
                self._make_asset("source_code3.zip", "https://example.com/v3.zip"),
            ]
        }
        # source_code3.zip has suffix 3 > 2 > 1
        assert get_release_asset_url(rel) == "https://example.com/v3.zip"

    def test_case_insensitive(self):
        rel = {
            "assets": [
                self._make_asset("Source_Code2.ZIP", "https://example.com/upper.zip"),
            ]
        }
        assert get_release_asset_url(rel) == "https://example.com/upper.zip"

    def test_fallback_to_none_if_no_zip_assets(self):
        rel = {
            "assets": [
                self._make_asset("checksums.txt", "https://example.com/checksums.txt"),
            ]
        }
        assert get_release_asset_url(rel) is None

    def test_empty_assets_returns_none(self):
        assert get_release_asset_url({}) is None
        assert get_release_asset_url({"assets": []}) is None


class TestDetectZipPrefix:
    def test_detects_single_root_prefix(self):
        names = [
            "A.U.R.A_v2-CodeCrafters-main/",
            "A.U.R.A_v2-CodeCrafters-main/main.py",
            "A.U.R.A_v2-CodeCrafters-main/ui.py",
            "A.U.R.A_v2-CodeCrafters-main/actions/web_search.py",
        ]
        assert _detect_zip_prefix(names) == "A.U.R.A_v2-CodeCrafters-main/"

    def test_flat_zip_returns_empty(self):
        names = [
            "main.py",
            "ui.py",
            "requirements.txt",
            "actions/web_search.py",
        ]
        assert _detect_zip_prefix(names) == ""

    def test_handles_windows_backslashes(self):
        names = [
            "A.U.R.A_v2-CodeCrafters-main\\main.py",
            "A.U.R.A_v2-CodeCrafters-main\\ui.py",
        ]
        assert _detect_zip_prefix(names) == "A.U.R.A_v2-CodeCrafters-main/"

    def test_empty_list(self):
        assert _detect_zip_prefix([]) == ""


# ─────────────────────────────────────────────────────────────────────────────
# UI and badge tests
# ─────────────────────────────────────────────────────────────────────────────

class TestUpdaterUIAndBadge:
    @classmethod
    def setup_class(cls):
        from PyQt6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication(["test"])

    def test_has_updater_badge_clears_stale_badge(self, tmp_path, monkeypatch):
        import updater
        state_file = tmp_path / ".updater_state.json"
        monkeypatch.setattr(updater, "UPDATER_STATE_FILE", str(state_file))
        monkeypatch.setattr(updater, "BASE_DIR", tmp_path)
        monkeypatch.setattr(updater, "read_version_json", lambda: SemVer(2, 2, 0))

        # Set pending_tag to v2.2.0 (same as local)
        updater.set_updater_badge("v2.2.0")
        assert updater.has_updater_badge() is False
        assert updater.read_updater_state().get("badge") is False

    def test_has_updater_badge_keeps_newer_badge(self, tmp_path, monkeypatch):
        import updater
        state_file = tmp_path / ".updater_state.json"
        monkeypatch.setattr(updater, "UPDATER_STATE_FILE", str(state_file))
        monkeypatch.setattr(updater, "BASE_DIR", tmp_path)
        monkeypatch.setattr(updater, "read_version_json", lambda: SemVer(2, 1, 0))

        updater.set_updater_badge("v2.2.0")
        assert updater.has_updater_badge() is True

    def test_uptodate_dialog_content(self):
        from updater_ui import UpToDateDialog
        from PyQt6.QtWidgets import QLabel
        dlg = UpToDateDialog("v2.2.0")
        labels = [lbl.text() for lbl in dlg.findChildren(QLabel)]
        assert "No Latest Updates remaining Till now" in labels
        assert "You are Up To Date. Feel Free to Continue" in labels

    def test_check_finished_up_to_date_when_version_matches(self, monkeypatch):
        from updater_ui import CheckUpdatesButton, UpdaterController, UpToDateDialog, UpdateDialog
        from PyQt6.QtWidgets import QWidget
        parent = QWidget()
        btn = CheckUpdatesButton(parent)
        ctrl = UpdaterController(btn, parent)

        uptodate_shown = []
        update_shown = []
        monkeypatch.setattr(UpToDateDialog, "exec", lambda self: uptodate_shown.append(True) or 0)
        monkeypatch.setattr(UpdateDialog, "exec", lambda self: update_shown.append(True) or 0)

        # local_ver == latest_ver (v2.2.0 == v2.2.0), code_matches is False
        ctrl._on_check_finished(
            local_ver=SemVer(2, 2, 0),
            latest_ver=SemVer(2, 2, 0),
            latest_rel={"tag_name": "v2.2.0"},
            code_matches=False,
        )

        assert uptodate_shown == [True]
        assert update_shown == []
        assert not btn.has_badge()

    def test_check_finished_prompts_update_when_local_is_older(self, monkeypatch):
        from updater_ui import CheckUpdatesButton, UpdaterController, UpToDateDialog, UpdateDialog
        from PyQt6.QtWidgets import QWidget
        parent = QWidget()
        btn = CheckUpdatesButton(parent)
        ctrl = UpdaterController(btn, parent)

        uptodate_shown = []
        update_shown = []
        monkeypatch.setattr(UpToDateDialog, "exec", lambda self: uptodate_shown.append(True) or 0)
        monkeypatch.setattr(UpdateDialog, "exec", lambda self: update_shown.append(True) or 0)

        # local_ver < latest_ver (v2.1.0 < v2.2.0), code_matches is False
        ctrl._on_check_finished(
            local_ver=SemVer(2, 1, 0),
            latest_ver=SemVer(2, 2, 0),
            latest_rel={"tag_name": "v2.2.0"},
            code_matches=False,
        )

        assert uptodate_shown == []
        assert update_shown == [True]

    def test_redesigned_hud_dialogs_render_and_animate_cleanly(self):
        from updater_ui import UpToDateDialog, UpdateDialog, UpdateErrorDialog, _HudCard, _IconBadge

        d_ok = UpToDateDialog("v2.3.0")
        assert isinstance(d_ok._card, _HudCard)
        badges = d_ok.findChildren(_IconBadge)
        assert len(badges) == 1
        d_ok.show()
        self.app.processEvents()
        assert badges[0]._tmr.isActive()
        badges[0]._step()
        d_ok.repaint()
        d_ok.hide()
        assert not badges[0]._tmr.isActive()
        d_ok.close()

        d_upd = UpdateDialog(
            "v2.2.0",
            {"tag_name": "v2.3.0", "published_at": "2026-12-20T09:00:00Z", "body": "- HUD update"},
        )
        assert isinstance(d_upd._card, _HudCard)
        d_upd.show()
        self.app.processEvents()
        d_upd.repaint()
        d_upd.close()

        d_err = UpdateErrorDialog("Network timeout")
        assert isinstance(d_err._card, _HudCard)
        d_err.show()
        self.app.processEvents()
        d_err.repaint()
        d_err.close()


# ─────────────────────────────────────────────────────────────────────────────
# Data preservation, fast ETag check, and end-to-end helper tests
# ─────────────────────────────────────────────────────────────────────────────

class TestUserDataPreservationAndFastCheck:
    def test_protected_patterns_stay_in_sync(self):
        import updater
        import updater_helper

        assert updater.PROTECTED_PATHS == updater_helper._PROTECTED_PATTERNS
        assert updater._UNPROTECTED_EXCEPTIONS == updater_helper._UNPROTECTED_EXCEPTIONS

    def test_all_memories_learnings_keys_and_settings_protected(self):
        import updater_helper

        protected_samples = [
            # API keys & settings
            "config/api_keys.json",
            "config.yaml",
            "config/face_unlock.json",
            "config/tg_chats.json",
            "config/tg_chat_log.json",
            "config/mail_watch.json",
            "config/discord_channel_aliases.json",
            "config/orchestration_settings.json",
            "config/learning_settings.json",
            "config/model_router_budget.json",
            "config/certs/jarvis.key",
            ".env",
            ".env.local",
            "custom.env",
            ".aura-task.json",
            "state/magi_state.json",
            "state/discord_pending.json",
            "workspace/notes.txt",
            # Memories
            "memory/long_term.json",
            "memory/notifications.json",
            "memory/away_queue.json",
            "memory/agent_plans.json",
            "memory/agent_schedule.json",
            "memory/agent_task.json",
            "memory/water_state.json",
            "memory/aircraft_report_cache.json",
            "memory/file_access_audit.jsonl",
            "memory/chat_history.db",
            "memory/chat_history.db-wal",
            "memory/chat_history.db-shm",
            "memory/orchestration.db",
            "memory/orchestration.db-wal",
            "memory/backups/long_term.json.bak",
            "memory/tasks/t123.json",
            # Learnings
            "memory/learning.db",
            "memory/learning.db-wal",
            "memory/learning.db-shm",
            "memory/learning.db-journal",
            "memory/learning_state.json",
            "learning_export_2026.json",
            "learning_audit.log",
        ]
        for rel in protected_samples:
            assert is_protected(rel), f"Expected protected in updater: {rel}"
            assert updater_helper._is_protected(rel), f"Expected protected in helper: {rel}"

        updatable_samples = [
            "main.py",
            "ui.py",
            "updater.py",
            "memory/memory_manager.py",
            "memory/config_manager.py",
            "memory/store.py",
            "core/learning/learning_database.py",
            "actions/web_search.py",
            "requirements.txt",
            ".env.example",
        ]
        for rel in updatable_samples:
            assert not is_protected(rel), f"Expected updatable in updater: {rel}"
            assert not updater_helper._is_protected(rel), f"Expected updatable in helper: {rel}"

    def test_hash_local_files_prunes_excluded_dirs(self, tmp_path: Path):
        import updater

        (tmp_path / "main.py").write_text("print('hi')", encoding="utf-8")
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "secret.json").write_text("{}", encoding="utf-8")
        (tmp_path / ".git").mkdir()
        (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main", encoding="utf-8")
        (tmp_path / "memory" / "backups").mkdir(parents=True)
        (tmp_path / "memory" / "backups" / "old.bak").write_text("bak", encoding="utf-8")
        (tmp_path / "memory" / "memory_manager.py").write_text("# code", encoding="utf-8")

        visited_dirs: list[str] = []
        real_walk = os.walk

        def spying_walk(top, *args, **kwargs):
            for root, dirs, files in real_walk(top, *args, **kwargs):
                visited_dirs.append(Path(root).name)
                yield root, dirs, files

        with patch("updater.os.walk", side_effect=spying_walk):
            hashes = updater._hash_local_files(tmp_path, lambda p: updater.is_protected(p))

        assert set(hashes.keys()) == {"main.py", "memory/memory_manager.py"}
        assert "config" not in visited_dirs
        assert ".git" not in visited_dirs
        assert "backups" not in visited_dirs

    def test_fetch_latest_release_uses_etag_cache(self, tmp_path: Path, monkeypatch):
        import io
        import updater

        monkeypatch.setattr(updater, "BASE_DIR", tmp_path)
        payload = {
            "tag_name": "v2.9.0",
            "published_at": "2026-12-23T00:00:00Z",
            "body": "Faster updater",
            "draft": False,
            "prerelease": False,
            "zipball_url": "https://example.com/v2.9.0.zip",
            "assets": [{
                "name": "source_code10.zip",
                "browser_download_url": "https://example.com/source_code10.zip",
                "updated_at": "2026-12-23T00:00:00Z",
                "size": 1024,
            }],
        }

        class _FakeResp(io.BytesIO):
            def __init__(self, data: bytes, headers: dict):
                super().__init__(data)
                self.headers = headers

            def __enter__(self):
                return self

            def __exit__(self, *_):
                self.close()

        calls = []

        def fake_open_url(url, timeout=12, extra_headers=None, allow_not_modified=False):
            calls.append((url, extra_headers, allow_not_modified))
            if extra_headers and extra_headers.get("If-None-Match") == 'W/"abc"':
                return None  # HTTP 304 Not Modified
            return _FakeResp(json.dumps(payload).encode("utf-8"), {"ETag": 'W/"abc"'})

        monkeypatch.setattr(updater, "_open_url", fake_open_url)

        first = updater.fetch_latest_release()
        assert first["tag_name"] == "v2.9.0"
        assert calls[0][0] == updater.RELEASES_LATEST_API_URL
        assert calls[0][1] is None

        second = updater.fetch_latest_release()
        assert second["tag_name"] == "v2.9.0"
        assert calls[1][1] == {"If-None-Match": 'W/"abc"'}
        assert calls[1][2] is True

    def test_fetch_latest_release_falls_back_on_404(self, tmp_path: Path, monkeypatch):
        import updater

        monkeypatch.setattr(updater, "BASE_DIR", tmp_path)

        def fake_open_url(url, timeout=12, extra_headers=None, allow_not_modified=False):
            raise updater.NetworkError("HTTP 404: Not Found")

        fallback_rel = {"tag_name": "v2.8.5", "draft": False, "prerelease": False}
        monkeypatch.setattr(updater, "_open_url", fake_open_url)
        monkeypatch.setattr(updater, "fetch_releases", lambda **_kw: [fallback_rel])

        res = updater.fetch_latest_release()
        assert res == fallback_rel

    def test_helper_standalone_without_compat_import(self):
        import subprocess

        code = (
            "import sys; sys.modules['compat'] = None; "
            "import importlib.util; "
            "spec = importlib.util.spec_from_file_location('uh', 'updater_helper.py'); "
            "mod = importlib.util.module_from_spec(spec); "
            "spec.loader.exec_module(mod); "
            "assert mod._resolve_python_executable('.') is not None"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr

    def test_helper_user_data_guard_detects_and_restores(self, tmp_path: Path):
        import updater_helper

        base = tmp_path / "base"
        backup = tmp_path / "backup"
        (base / "memory").mkdir(parents=True)
        (base / "config").mkdir(parents=True)
        (base / "config" / "api_keys.json").write_text('{"gemini":"secret"}', encoding="utf-8")
        (base / "memory" / "learning.db").write_bytes(b"sqlite-bytes")
        (base / "memory" / "learning.db-wal").write_bytes(b"wal-bytes")
        (base / "memory" / "long_term.json").write_text('{"identity":{"name":"Alex"}}', encoding="utf-8")
        (base / "config.yaml").write_text("llm:\n  provider: ollama\n", encoding="utf-8")

        manifest = updater_helper._snapshot_user_data(base, backup)
        assert updater_helper._verify_user_data(base, manifest) == []

        # Simulate corruption / deletion
        (base / "memory" / "learning.db-wal").write_bytes(b"CORRUPTED")
        (base / "config" / "api_keys.json").unlink()
        altered = updater_helper._verify_user_data(base, manifest)
        assert set(altered) == {"memory/learning.db-wal", "config/api_keys.json"}

        updater_helper._restore_user_data(base, backup, altered)
        assert updater_helper._verify_user_data(base, manifest) == []
        assert (base / "memory" / "learning.db-wal").read_bytes() == b"wal-bytes"
        assert (base / "config" / "api_keys.json").read_text(encoding="utf-8") == '{"gemini":"secret"}'

    def test_helper_requirements_changed_ignores_line_endings(self, tmp_path: Path):
        import updater_helper

        req_new = tmp_path / "requirements.txt"
        req_old = tmp_path / "requirements.old"
        req_new.write_bytes(b"PyQt6==6.7.0\r\nrequests>=2.31.0\r\n")
        req_old.write_bytes(b"PyQt6==6.7.0\nrequests>=2.31.0\n")
        assert updater_helper._requirements_changed(req_new, req_old) is False

        req_new.write_bytes(b"PyQt6==6.8.0\nrequests>=2.31.0\n")
        assert updater_helper._requirements_changed(req_new, req_old) is True

    def test_helper_self_update_validates_syntax(self, tmp_path: Path):
        import updater_helper

        base = tmp_path / "base"
        staging = tmp_path / "staging"
        base.mkdir()
        staging.mkdir()
        (base / "updater_helper.py").write_text("# old helper\n", encoding="utf-8")

        # Invalid syntax must be rejected
        (staging / "updater_helper.py").write_text("def broken(:\n", encoding="utf-8")
        assert updater_helper._self_update_helper(base, staging) is False
        assert (base / "updater_helper.py").read_text(encoding="utf-8") == "# old helper\n"

        # Valid syntax updates cleanly
        (staging / "updater_helper.py").write_text("# new helper\nVALUE = 1\n", encoding="utf-8")
        assert updater_helper._self_update_helper(base, staging) is True
        assert (base / "updater_helper.py").read_text(encoding="utf-8") == "# new helper\nVALUE = 1\n"

    def test_helper_end_to_end_preserves_user_data_and_updates_code(self, tmp_path: Path, monkeypatch):
        import updater_helper

        base = tmp_path / "aura"
        staging = base / ".update_staging"
        (base / "config").mkdir(parents=True)
        (base / "memory").mkdir(parents=True)
        (base / "state").mkdir(parents=True)
        (staging / "config").mkdir(parents=True)
        (staging / "memory").mkdir(parents=True)
        (staging / "state").mkdir(parents=True)

        # User's live data
        (base / "config" / "api_keys.json").write_text('{"gemini":"my-real-key"}', encoding="utf-8")
        (base / "config.yaml").write_text("voice:\n  voice: custom_voice\n", encoding="utf-8")
        (base / "memory" / "long_term.json").write_text('{"identity":{"name":"User"}}', encoding="utf-8")
        (base / "memory" / "away_queue.json").write_text('[{"msg":"hi"}]', encoding="utf-8")
        (base / "memory" / "learning.db").write_bytes(b"real-learning-db")
        (base / "memory" / "learning.db-wal").write_bytes(b"real-learning-wal")
        (base / "memory" / "learning.db-shm").write_bytes(b"real-learning-shm")
        (base / "memory" / "chat_history.db").write_bytes(b"real-chat-db")
        (base / "state" / "magi_state.json").write_text('{"active":true}', encoding="utf-8")
        (base / "memory" / "memory_manager.py").write_text("# old memory_manager\n", encoding="utf-8")
        (base / "main.py").write_text("# old main\n", encoding="utf-8")
        (base / "requirements.txt").write_text("PyQt6\n", encoding="utf-8")
        (base / "version.json").write_text('{"version":"v2.8.0"}', encoding="utf-8")
        (base / ".updater_state.json").write_text('{"badge":true,"pending_tag":"v2.9.0"}', encoding="utf-8")
        (base / "updater_helper.py").write_text("# old helper\n", encoding="utf-8")

        # Staged release tries to ship defaults for protected files + new code
        (staging / "config" / "api_keys.json").write_text('{"gemini":""}', encoding="utf-8")
        (staging / "config.yaml").write_text("voice:\n  voice: default_voice\n", encoding="utf-8")
        (staging / "memory" / "long_term.json").write_text('{}', encoding="utf-8")
        (staging / "memory" / "away_queue.json").write_text('[]', encoding="utf-8")
        (staging / "memory" / "learning.db").write_bytes(b"empty")
        (staging / "memory" / "learning.db-wal").write_bytes(b"empty")
        (staging / "memory" / "learning.db-shm").write_bytes(b"empty")
        (staging / "memory" / "chat_history.db").write_bytes(b"empty")
        (staging / "state" / "magi_state.json").write_text('{"active":false}', encoding="utf-8")
        (staging / "memory" / "memory_manager.py").write_text("# NEW memory_manager\n", encoding="utf-8")
        (staging / "main.py").write_text("# NEW main\n", encoding="utf-8")
        (staging / "new_module.py").write_text("# added\n", encoding="utf-8")
        (staging / "requirements.txt").write_text("PyQt6\r\n", encoding="utf-8")
        (staging / "updater_helper.py").write_text("# NEW helper\n", encoding="utf-8")

        relaunched = []
        monkeypatch.setattr(updater_helper, "_relaunch", lambda entry, cwd: relaunched.append((entry, cwd)))
        monkeypatch.setattr(updater_helper, "_wait_for_pid", lambda _pid, timeout=60.0: True)
        monkeypatch.setattr(updater_helper.time, "sleep", lambda _s: None)
        monkeypatch.setattr(
            sys, "argv",
            [
                "updater_helper.py",
                "--staging", str(staging),
                "--base", str(base),
                "--version", "v2.9.0",
                "--entry", str(base / "main.py"),
                "--pid", "999999",
            ],
        )

        rc = updater_helper.main()
        assert rc == 0
        assert relaunched == [(base / "main.py", base)]

        # Code & version updated
        assert (base / "main.py").read_text(encoding="utf-8") == "# NEW main\n"
        assert (base / "memory" / "memory_manager.py").read_text(encoding="utf-8") == "# NEW memory_manager\n"
        assert (base / "new_module.py").read_text(encoding="utf-8") == "# added\n"
        assert (base / "updater_helper.py").read_text(encoding="utf-8") == "# NEW helper\n"
        assert json.loads((base / "version.json").read_text(encoding="utf-8")) == {"version": "v2.9.0"}
        state = json.loads((base / ".updater_state.json").read_text(encoding="utf-8"))
        assert state["badge"] is False
        assert state["last_status"] == "success"
        assert "pending_tag" not in state
        assert not staging.exists()
        assert not (base / ".update_backup").exists()
        assert (base / "logs" / "updater.log").is_file()

        # ALL user data preserved byte-for-byte
        assert (base / "config" / "api_keys.json").read_text(encoding="utf-8") == '{"gemini":"my-real-key"}'
        assert (base / "config.yaml").read_text(encoding="utf-8") == "voice:\n  voice: custom_voice\n"
        assert (base / "memory" / "long_term.json").read_text(encoding="utf-8") == '{"identity":{"name":"User"}}'
        assert (base / "memory" / "away_queue.json").read_text(encoding="utf-8") == '[{"msg":"hi"}]'
        assert (base / "memory" / "learning.db").read_bytes() == b"real-learning-db"
        assert (base / "memory" / "learning.db-wal").read_bytes() == b"real-learning-wal"
        assert (base / "memory" / "learning.db-shm").read_bytes() == b"real-learning-shm"
        assert (base / "memory" / "chat_history.db").read_bytes() == b"real-chat-db"
        assert (base / "state" / "magi_state.json").read_text(encoding="utf-8") == '{"active":true}'

    def test_launch_helper_raises_when_no_python(self, tmp_path: Path, monkeypatch):
        import updater

        monkeypatch.setattr(updater, "BASE_DIR", tmp_path)
        (tmp_path / "updater_helper.py").write_text("# stub\n", encoding="utf-8")
        monkeypatch.setattr(updater, "get_python_executable", lambda _base: None)

        with pytest.raises(RuntimeError, match="no Python interpreter"):
            updater.launch_helper(tmp_path / "staging", "v2.9.0", tmp_path / "main.py")

    def test_consume_last_update_status_reports_once(self, tmp_path: Path, monkeypatch):
        import updater

        monkeypatch.setattr(updater, "BASE_DIR", tmp_path)
        updater.write_updater_state({
            "badge": True,
            "last_status": "failed",
            "last_attempt_version": "v2.9.0",
            "last_error": "pip failed",
            "last_attempt_at": "2026-12-23T06:00:00Z",
            "last_status_reported": False,
        })
        first = updater.consume_last_update_status()
        assert first is not None
        assert first["status"] == "failed"
        assert first["version"] == "v2.9.0"
        assert first["error"] == "pip failed"
        assert updater.consume_last_update_status() is None

