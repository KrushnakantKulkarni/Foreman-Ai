import pytest
from pydantic import ValidationError
from rootsign.sdk import facade

from app.core.config import Settings, settings
from app.tools.audit import initialize_audit


@pytest.fixture
def intake_options(monkeypatch):
    for name in ("DEMO_INTAKE_ENABLED", "DEMO_INTAKE_RELAY_SECRET", "LOCAL_REDIS_URL",
                 "UPSTASH_REDIS_REST_URL", "UPSTASH_REDIS_REST_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    return dict(_env_file=None, SECRET_KEY="synthetic-test-key", local_redis_url=None)


def test_demo_intake_defaults(intake_options):
    config = Settings(**intake_options)
    assert config.demo_intake_enabled is False
    assert config.demo_intake_relay_secret is None
    assert config.email_delivery_mode == "simulated"
    assert config.audit_enabled is False


def test_demo_intake_enabled_and_secret_privacy(intake_options, monkeypatch):
    value = "synthetic-relay-test-only-" + "a" * 40
    monkeypatch.setenv("DEMO_INTAKE_ENABLED", "true")
    monkeypatch.setenv("DEMO_INTAKE_RELAY_SECRET", value)
    config = Settings(**intake_options)
    assert config.demo_intake_enabled
    assert config.demo_intake_relay_secret.get_secret_value() == value
    assert value not in str(config) and value not in repr(config)


@pytest.mark.parametrize("value", [None, "", "x" * 42, "x" * 257,
                                        "x" * 43 + " ", "x" * 43 + "\n", "é" * 43])
def test_demo_intake_invalid_enabled_secret(intake_options, value):
    with pytest.raises(ValidationError) as captured:
        Settings(**intake_options, demo_intake_enabled=True, demo_intake_relay_secret=value)
    if value:
        assert value not in str(captured.value)


@pytest.mark.parametrize("key", [
    "", "  ", " leading", "trailing ", "bad\x00key", "bad\nkey",
    '{"kty":"oct","k":"abc"}', '{"keys":[]}', '{"kid":"value"}', '["other"]',
    '"quoted"', "null", "true", "123", "{invalid",
    "-----BEGIN PUBLIC KEY-----", "---- BEGIN SSH2 PUBLIC KEY ----",
    "ssh-rsa AAAA", "ecdsa-sha2-nistp256 AAAA",
    "302a300506032b6570032100" + "ab" * 32,
    "MCowBQYDK2VwAyEA" + "A" * 43 + "=",
])
def test_reject_unsafe_secret(key):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, SECRET_KEY=key, environment="local", local_redis_url=None)


@pytest.mark.parametrize("environment", ["local", "test", "development", "staging", "prod", "production"])
def test_secret_size_and_privacy(environment):
    options = dict(_env_file=None, environment=environment, local_redis_url=None)
    if environment in {"local", "test"}:
        assert Settings(**options, SECRET_KEY="test").SECRET_KEY == "test"
    else:
        with pytest.raises(ValidationError) as exc:
            Settings(**options, SECRET_KEY="x" * 31)
        assert "x" * 31 not in str(exc.value)
    private = dict(database_url="PRIVATE-db", openai_api_key="PRIVATE-openai",
                   anthropic_api_key="PRIVATE-anthropic", langfuse_secret_key="PRIVATE-trace",
                   langfuse_public_key="PRIVATE-public", langfuse_host="PRIVATE-host",
                   upstash_redis_rest_url="PRIVATE-url", upstash_redis_rest_token="PRIVATE-token")
    config = Settings(**options, SECRET_KEY="x" * 32, **private)
    for rendered in (repr(config), str(config)):
        assert "PRIVATE" not in rendered and "x" * 32 not in rendered


@pytest.mark.parametrize(("environment", "expected"), [
    ("local", "development"), ("test", "development"), ("development", "development"),
    ("staging", "staging"), ("prod", "production"), ("production", "production"),
    ("unknown", None),
])
def test_real_audit_environment(monkeypatch, tmp_path, environment, expected):
    monkeypatch.setattr(settings, "audit_enabled", True)
    monkeypatch.setattr(settings, "environment", environment)
    monkeypatch.setattr(settings, "audit_data_dir", str(tmp_path))
    monkeypatch.setattr(facade, "_init_config", None)
    for name in ("ROOTSIGN_BACKEND", "ROOTSIGN_DATA_DIR", "ROOTSIGN_ON_RECORD_LOSS"):
        monkeypatch.setenv(name, "")
    if expected is None:
        with pytest.raises(ValueError, match="Unsupported audit environment"):
            initialize_audit()
        assert facade.get_init_config() is None
    else:
        initialize_audit()
        assert facade.get_init_config().environment == expected
