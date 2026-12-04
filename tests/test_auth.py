import jwt
import pytest
from fastapi.testclient import TestClient

from main_app import auth
from main_app.main import app

client = TestClient(app)


def test_otp_is_six_digits():
    for _ in range(50):
        assert len(auth.generate_otp()) == 6 and auth.generate_otp().isdigit()


def test_invalid_token_is_401_not_500():
    r = client.get("/support/reports/me", headers={"Authorization": "Bearer not-a-token"})
    assert r.status_code == 401


def test_missing_token_is_rejected():
    assert client.get("/support/reports/me").status_code in (401, 403)


def test_legal_pages_are_public():
    for path in ("/legal/privacy", "/legal/terms", "/legal/delete-account"):
        r = client.get(path)
        assert r.status_code == 200 and "Vaahi" in r.text
