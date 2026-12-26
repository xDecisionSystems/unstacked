from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.auth import create_api_token, hash_password
from app.config import Settings
from app.main import create_app
from app.models import User


@pytest.fixture
def app_env(tmp_path: Path):
    settings = Settings(
        environment="test",
        content_repo_path=tmp_path / "content",
        db_path=tmp_path / "data" / "app.db",
        content_lock_path=tmp_path / "data" / "content.lock",
        static_export_path=tmp_path / "data" / "static-export",
        public_site_path=tmp_path / "public-site",
        # Kept inside the test's own directory: a route that writes a backup
        # target must never reach the repository's real `data/`.
        backup_config_path=tmp_path / "data" / "backup_config.json",
        ssh_archive_config_path=tmp_path / "data" / "ssh_archive.json",
        theme_config_path=tmp_path / "data" / "theme.json",
        branding_config_path=tmp_path / "data" / "branding.json",
        smtp_config_path=tmp_path / "data" / "smtp.json",
        api_token_secret="test-secret-that-is-long-and-random-enough",
    )
    app = create_app(settings)
    with Session(app.state.engine) as session:
        admin = User(
            username="admin",
            email="admin@example.com",
            password_hash=hash_password("correct horse battery staple"),
            display_name="Admin Agent",
            is_admin=True,
        )
        session.add(admin)
        session.commit()
        session.refresh(admin)
        token = create_api_token(admin, settings)
        session.expunge(admin)
    return app, settings, admin, token


@pytest.fixture
def client(app_env):
    app, _settings, _admin, _token = app_env
    with TestClient(app) as test_client:
        yield test_client


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}
