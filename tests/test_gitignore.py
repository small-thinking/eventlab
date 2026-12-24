"""Check repository ignore behavior in an isolated temporary Git repository."""

import subprocess
from pathlib import Path

import pytest

IGNORE = Path(__file__).resolve().parents[1] / ".gitignore"


@pytest.fixture
def git_repo(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text(IGNORE.read_text())
    return tmp_path


def ignored(repo, path):
    result = subprocess.run(
        ["git", "check-ignore", "--quiet", "--no-index", path],
        cwd=repo,
        check=False,
    )
    assert result.returncode in (0, 1)
    return result.returncode == 0


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        ".env.local",
        ".env.production",
        "nested/worker.env",
        "app/prod.api-key.txt",
        "api_key.json",
        "keys/access.token",
        "nested/credentials/issuer.json",
        "nested/private/personal.csv",
        "nested/exports/report.csv",
        "local/session.har",
        "custom/sets/hist-123.json",
        "custom/days/2026-12-01.json",
        "custom/.build.lock",
        "custom/sets/.writing-abc.json",
        "kalshi-api-key.txt",
        "Downloads/kalshi-2026.txt",
        "Downloads/Kalshi_private_key.txt",
        "nested/id_rsa",
        "id_ed25519",
        "private.pem",
        "nested/private.p8",
        "private.p12",
        "private.pfx",
        "private.der",
        "private.key",
        "private.jwk",
        "credentials.json",
        "nested/secrets.json",
        "passwords.txt",
        "api_keys.json",
        "api-keys.json",
        "api_key.txt",
        "api-key.txt",
        "password.txt",
        "secret.json",
        "secret.txt",
        "client_secret123.json",
        "service-account-prod.json",
        ".local/trial.json",
        "data/signals.jsonl",
        "datasets/nyc.json",
        "custom/datasets/cache/2026-12-01.json",
        "outputs/report.json",
        "runs/run-1.json",
        "artifacts/result.json",
        "backups/archive.json",
        "trial.forecasts.json",
        "trial.sqlite",
        "trial.sqlite-wal",
        "trial.sqlite3-shm",
        "trial.db",
        "trial.db-journal",
        "private/export.csv",
        "secrets/key",
        "nested/.env.staging",
        "nested/.env.example",
        "nested/desk.sqlite-wal",
        "nested/desk.db",
        "worker.log",
        "worker.pid",
        ".venv/bin/python",
        ".uv-cache/wheel",
        ".ruff_cache/state",
        ".pytest_cache/state",
        ".mypy_cache/state",
        ".tox/py/bin/python",
        "__pycache__/module.pyc",
        "module.pyc",
        ".coverage",
        "coverage.xml",
        "htmlcov/index.html",
        "notes.bak",
        "notes.backup",
        "notes.orig",
        "notes~",
        ".DS_Store",
    ],
)
def test_sensitive_or_generated_paths_are_ignored(git_repo, path):
    assert ignored(git_repo, path), path


@pytest.mark.parametrize(
    "path",
    [
        ".env.example",
        "uv.lock",
        "pyproject.toml",
        "README.md",
        "docs/guide.md",
        "docs/images/architecture.png",
        ".gitattributes",
        "strategies/production/config.json",
        "strategies/wider_edge/config.json",
        "strategies/production/prompts/research.md",
        "strategies/cautious/prompts/probability.md",
        "tests/fixtures/market.json",
        "tests/fixtures/evidence.jsonl",
        "tests/test_weather.py",
        "eventlab/weather.py",
    ],
)
def test_source_and_intentional_fixtures_are_not_ignored(git_repo, path):
    assert not ignored(git_repo, path), path
