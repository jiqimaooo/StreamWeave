"""Deployment defaults fail closed and first-install secrets stay private."""

from __future__ import annotations

import stat
import subprocess
import sys

from dotenv import dotenv_values
from pydantic import ValidationError
import pytest

from internal.config.settings import Settings
from scripts.init_env import PROJECT_ROOT, create_env


@pytest.fixture
def clean_settings_environment(monkeypatch):
    for field in Settings.model_fields:
        monkeypatch.delenv(field.upper(), raising=False)
    return monkeypatch


def secure_settings(**overrides) -> Settings:
    values = {
        "app_env": "production",
        "secret_key": "synthetic-signing-value-for-configuration-test",
        "encryption_key": "synthetic-encryption-value-for-configuration-test",
        "play_token": "synthetic-playback-value-for-configuration-test",
        "admin_password": "synthetic-admin-password",
        "database_url": (
            "postgresql+asyncpg://streamweave:synthetic-database-password@postgres/streamweave"
        ),
    }
    return Settings(_env_file=None, **(values | overrides))


@pytest.mark.parametrize("environment", ["production", "staging", "unknown"])
def test_default_secrets_rejected_outside_development(clean_settings_environment, environment):
    with pytest.raises(ValidationError, match="Unsafe deployment configuration"):
        Settings(_env_file=None, app_env=environment)


def test_environment_defaults_to_production(clean_settings_environment):
    with pytest.raises(ValidationError, match="SECRET_KEY"):
        Settings(_env_file=None)


@pytest.mark.parametrize("environment", ["development", "test"])
def test_development_defaults_require_explicit_environment(clean_settings_environment, environment):
    settings = Settings(_env_file=None, app_env=environment)
    assert settings.admin_password == "admin"


@pytest.mark.parametrize(
    ("field", "unsafe_value"),
    [
        ("secret_key", "change-me-in-production-use-long-random-string"),
        ("secret_key", ""),
        ("secret_key", "short-signing-value"),
        ("encryption_key", Settings.model_fields["encryption_key"].default),
        ("play_token", "CLIENT_TOKEN_CHANGE_ME"),
        ("play_token", "short-play-value"),
        ("admin_password", ""),
        ("admin_password", "replace-me-before-deployment"),
        ("database_url", "postgresql+asyncpg://streamweave:streamweave@postgres/db"),
        ("database_url", "postgresql+asyncpg://user:%73treamweave@postgres/db"),
        ("database_url", "postgresql+asyncpg://user@postgres/db"),
        ("database_url_sync", "postgresql://user:short@postgres/db"),
    ],
)
def test_unsafe_configuration_is_rejected(clean_settings_environment, field, unsafe_value):
    with pytest.raises(ValidationError, match=field.upper()):
        secure_settings(**{field: unsafe_value})


def test_valid_configuration_derives_sync_url_and_disables_debug(clean_settings_environment):
    settings = secure_settings()
    assert settings.database_url_sync == settings.database_url.replace("+asyncpg", "")
    assert settings.debug is False
    for field in ("secret_key", "admin_password", "encryption_key", "play_token", "database_url"):
        assert getattr(settings, field) not in repr(settings)


@pytest.mark.parametrize("invalid", [{"admin_password": "replace-me-secret"}, {"api_port": "invalid-port"}])
def test_validation_errors_never_include_input_secrets(clean_settings_environment, invalid):
    secret = "synthetic-cookie-secret-must-never-appear"
    with pytest.raises(ValidationError) as captured:
        secure_settings(quark_cookie=secret, **invalid)
    error = captured.value
    for rendered in (str(error), repr(error), error.json(), repr(error.errors())):
        assert secret not in rendered
        assert "synthetic-signing-value" not in rendered
        assert "replace-me-secret" not in rendered
        assert "invalid-port" not in rendered


def test_init_env_produces_valid_private_unique_configuration(clean_settings_environment, tmp_path):
    output = tmp_path / ".env"
    create_env(output)
    values = dotenv_values(output)
    secrets = [values[name] for name in (
        "SECRET_KEY", "ENCRYPTION_KEY", "PLAY_TOKEN", "POSTGRES_PASSWORD"
    )]
    assert all(value and len(value) >= 32 for value in secrets)
    assert len(set(secrets)) == len(secrets)
    assert values["ADMIN_PASSWORD"] == "admin"
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    settings = Settings(_env_file=output)
    assert settings.app_env == "production"
    assert settings.admin_password == "admin"
    assert values["POSTGRES_PASSWORD"] in settings.database_url
    assert values["POSTGRES_PASSWORD"] in settings.database_url_sync


@pytest.mark.parametrize("kind", ["file", "symlink", "dangling-symlink"])
def test_init_env_refuses_overwrite_and_symlinks(tmp_path, kind):
    output = tmp_path / ".env"
    original = "existing-private-configuration\n"
    target = tmp_path / "existing.env"
    if kind == "file":
        output.write_text(original)
    elif kind == "symlink":
        target.write_text(original)
        output.symlink_to(target)
    else:
        output.symlink_to(target)
    with pytest.raises(FileExistsError):
        create_env(output)
    if kind != "dangling-symlink":
        assert output.read_text() == original
    else:
        assert output.is_symlink()
        assert not target.exists()


def test_init_env_cli_prints_no_secrets(tmp_path):
    output = tmp_path / ".env"
    command = [sys.executable, str(PROJECT_ROOT / "scripts/init_env.py"), "--output", str(output)]
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    for key, value in dotenv_values(output).items():
        if key in {"SECRET_KEY", "ENCRYPTION_KEY", "PLAY_TOKEN", "POSTGRES_PASSWORD"}:
            assert value not in result.stdout + result.stderr
    repeated = subprocess.run(command, capture_output=True, text=True)
    assert repeated.returncode == 1
    assert "Refusing to replace" in repeated.stderr
