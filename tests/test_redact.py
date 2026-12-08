import pytest

from crosstalk.redact import redact

SECRETS = {
    "aws-access-key": "creds AKIAIOSFODNN7EXAMPLE here",
    "github-token": "token ghp_" + "a1B2" * 9,
    "anthropic-key": "key sk-ant-api03-" + "x" * 30,
    "slack-token": "xoxb-1234567890-abcdefghij",
    "private-key": "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----",
    "url-password": "postgres://app:hunter22@db.internal:5432/main",
    "assigned-secret": 'client_secret = "abc123def456"',
    "bearer-token": "Authorization: Bearer abcdefghijklmnop1234",
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
    "crosstalk-key": "ct_" + "Z" * 43,
    "email": "ping maya@corp.example.com",
}


@pytest.mark.parametrize("kind,text", SECRETS.items())
def test_secrets_are_redacted(kind, text):
    out, n = redact(text)
    assert n >= 1
    assert f"[REDACTED:{kind}]" in out


@pytest.mark.parametrize("text", [
    "commit 3f2a9c1e8b7d6f5a4c3b2a1908f7e6d5c4b3a291",
    "id 123e4567-e89b-12d3-a456-426614174000",
    "git clone git@github.com:org/repo.git",
    "sha256:9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
    'headers: {"Authorization": "Bearer ${CROSSTALK_API_KEY}"}',
    "pip install 'pkg>=1.2' && npm i @types/node",
    "see https://github.com:443/org/x and http://localhost:8700/api",
    "the password field must be validated",
    "jobs:\n  build:\n    uses: ./.github/workflows/ci.yml\n    secrets: inherit",
    "interface Login { username: string; password: string }",
    "api_key: Optional[str] = None",
    "PWD=/Users/x/project",
    "private_key_path: ./certs/key.pem",
    "password: ${{ secrets.DB_PASSWORD }}",
    "API_KEY=<your-key-here>",
    "secret_key = {{ vault_secret }}",
])
def test_ordinary_technical_text_survives(text):
    assert redact(text) == (text, 0)


def test_real_assigned_secrets_still_redacted():
    assert redact("password=letmein123") == ("password=[REDACTED:assigned-secret]", 1)
    assert redact('client_secret = "abc123def456"')[1] == 1
    assert redact("DB_PASSWORD: hunter2hunter2")[1] == 1


def test_idempotent():
    text = " ".join(SECRETS.values())
    once, n = redact(text)
    assert n >= len(SECRETS)
    assert redact(once) == (once, 0)


def test_email_redaction_can_be_disabled(monkeypatch):
    monkeypatch.setenv("CROSSTALK_REDACT_EMAILS", "0")
    assert redact("ping maya@corp.example.com") == ("ping maya@corp.example.com", 0)
