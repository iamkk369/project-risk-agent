"""Offline CLI argument validation tests for --repo and GITHUB_REPO.

No GitHub API calls. No external service dependencies.
"""

import os
from unittest.mock import patch

import pytest

from src.risk_agent.main import _validate_repo_format, _get_runtime_config


class TestValidateRepoFormat:
    """Unit tests for _validate_repo_format() — no external dependencies."""

    def test_valid_owner_repository(self):
        assert _validate_repo_format("owner/repo") == "owner/repo"

    def test_valid_hyphens_in_owner_and_repo(self):
        assert _validate_repo_format("my-org/my-repo") == "my-org/my-repo"

    def test_valid_underscores_in_repo(self):
        assert _validate_repo_format("myorg/my_repo") == "myorg/my_repo"

    def test_valid_dots_in_repo(self):
        assert _validate_repo_format("myorg/my.repo.v2") == "myorg/my.repo.v2"

    def test_valid_single_char_owner_and_repo(self):
        assert _validate_repo_format("a/b") == "a/b"

    def test_whitespace_trimmed(self):
        assert _validate_repo_format("  owner/repo  ") == "owner/repo"

    def test_whitespace_trimmed_tabs(self):
        assert _validate_repo_format("\towner/repo\n") == "owner/repo"

    def test_empty_string(self):
        with pytest.raises(ValueError, match="empty or whitespace-only"):
            _validate_repo_format("")

    def test_whitespace_only(self):
        with pytest.raises(ValueError, match="empty or whitespace-only"):
            _validate_repo_format("   ")

    def test_tabs_and_newlines_only(self):
        with pytest.raises(ValueError, match="empty or whitespace-only"):
            _validate_repo_format("\t\n")

    def test_missing_slash(self):
        with pytest.raises(ValueError, match="Expected 'owner/repository'"):
            _validate_repo_format("owner")

    def test_leading_slash(self):
        with pytest.raises(ValueError, match="Invalid repository owner"):
            _validate_repo_format("/repo")

    def test_trailing_slash(self):
        with pytest.raises(ValueError, match="Invalid repository name"):
            _validate_repo_format("owner/")

    def test_multiple_slashes(self):
        with pytest.raises(ValueError, match="Expected 'owner/repository'"):
            _validate_repo_format("a/b/c")

    def test_three_slashes(self):
        with pytest.raises(ValueError, match="Expected 'owner/repository'"):
            _validate_repo_format("a/b/c/d")

    def test_github_https_url(self):
        with pytest.raises(ValueError, match="Expected 'owner/repository'"):
            _validate_repo_format("https://github.com/owner/repo")

    def test_github_http_url(self):
        with pytest.raises(ValueError, match="Expected 'owner/repository'"):
            _validate_repo_format("http://github.com/owner/repo")

    def test_github_api_url(self):
        with pytest.raises(ValueError, match="Expected 'owner/repository'"):
            _validate_repo_format("https://api.github.com/repos/owner/repo")

    def test_invalid_owner_exclamation(self):
        with pytest.raises(ValueError, match="Invalid repository owner"):
            _validate_repo_format("org!name/repo")

    def test_invalid_owner_at_sign(self):
        with pytest.raises(ValueError, match="Invalid repository owner"):
            _validate_repo_format("org@name/repo")

    def test_invalid_owner_space(self):
        with pytest.raises(ValueError, match="Invalid repository owner"):
            _validate_repo_format("org name/repo")

    def test_consecutive_hyphens_owner(self):
        with pytest.raises(ValueError, match="Consecutive hyphens"):
            _validate_repo_format("org--name/repo")

    def test_leading_hyphen_owner(self):
        with pytest.raises(ValueError, match="Invalid repository owner"):
            _validate_repo_format("-org/repo")

    def test_trailing_hyphen_owner(self):
        with pytest.raises(ValueError, match="Invalid repository owner"):
            _validate_repo_format("org-/repo")

    def test_invalid_repo_exclamation(self):
        with pytest.raises(ValueError, match="Invalid repository name"):
            _validate_repo_format("org/repo!name")

    def test_invalid_repo_space(self):
        with pytest.raises(ValueError, match="Invalid repository name"):
            _validate_repo_format("org/repo name")

    def test_leading_dot_repo(self):
        with pytest.raises(ValueError, match="Invalid repository name"):
            _validate_repo_format("org/.repo")

    def test_trailing_dot_repo(self):
        with pytest.raises(ValueError, match="Invalid repository name"):
            _validate_repo_format("org/repo.")

    def test_consecutive_dots_repo(self):
        with pytest.raises(ValueError, match="Invalid repository name"):
            _validate_repo_format("org/repo..name")

    def test_non_string_input(self):
        with pytest.raises(ValueError, match="Repository must be a string"):
            _validate_repo_format(123)  # type: ignore[arg-type]

    def test_none_input(self):
        with pytest.raises(ValueError, match="Repository must be a string"):
            _validate_repo_format(None)  # type: ignore[arg-type]


class TestRuntimeConfig:
    """Tests for _get_runtime_config() covering env var and CLI precedence."""

    def test_env_var_fallback_valid(self, monkeypatch):
        monkeypatch.setenv("GITHUB_REPO", "owner/repo")
        with patch("src.risk_agent.main._get_github_token", return_value="token"):
            token, repo = _get_runtime_config()
        assert token == "token"
        assert repo == "owner/repo"

    def test_env_var_invalid_format(self, monkeypatch):
        monkeypatch.setenv("GITHUB_REPO", "invalid-format")
        with patch("src.risk_agent.main._get_github_token", return_value="token"):
            with pytest.raises(ValueError):
                _get_runtime_config()

    def test_env_var_whitespace_trimmed(self, monkeypatch):
        monkeypatch.setenv("GITHUB_REPO", "  owner/repo  ")
        with patch("src.risk_agent.main._get_github_token", return_value="token"):
            _, repo = _get_runtime_config()
        assert repo == "owner/repo"

    def test_env_var_url_rejected(self, monkeypatch):
        monkeypatch.setenv("GITHUB_REPO", "https://github.com/owner/repo")
        with patch("src.risk_agent.main._get_github_token", return_value="token"):
            with pytest.raises(ValueError):
                _get_runtime_config()

    def test_cli_arg_precedence_over_env(self, monkeypatch):
        monkeypatch.setenv("GITHUB_REPO", "env-org/env-repo")
        with patch("src.risk_agent.main._get_github_token", return_value="token"):
            _, repo = _get_runtime_config(repo="cli-org/cli-repo")
        assert repo == "cli-org/cli-repo"

    def test_cli_arg_valid_passes_through(self, monkeypatch):
        monkeypatch.setenv("GITHUB_REPO", "env-org/env-repo")
        with patch("src.risk_agent.main._get_github_token", return_value="token"):
            _, repo = _get_runtime_config(repo="valid-org/valid-repo")
        assert repo == "valid-org/valid-repo"

    def test_missing_repo_raises_runtime_error(self, monkeypatch):
        monkeypatch.delenv("GITHUB_REPO", raising=False)
        with patch("src.risk_agent.main._get_github_token", return_value="token"):
            with pytest.raises(RuntimeError, match="Set GITHUB_REPO"):
                _get_runtime_config()

    def test_none_repo_uses_env_var(self, monkeypatch):
        monkeypatch.setenv("GITHUB_REPO", "env-org/env-repo")
        with patch("src.risk_agent.main._get_github_token", return_value="token"):
            _, repo = _get_runtime_config(repo=None)
        assert repo == "env-org/env-repo"