import pytest
from pydantic import SecretStr, ValidationError

from leadgen.config.settings import _CONTACTS_TIMEOUT_S, ContactsConfig
from leadgen.workers import names

_KEY = SecretStr("hunter-test-key")


def test_defaults_are_disabled() -> None:
    cfg = ContactsConfig()
    assert cfg.enabled is False
    assert cfg.hunter_api_key is None
    assert cfg.verifier == "hunter"


def test_contacts_timeout_matches_worker_constant() -> None:
    assert names.CONTACTS_TIMEOUT_S == _CONTACTS_TIMEOUT_S


def test_enabled_requires_a_key() -> None:
    with pytest.raises(ValidationError, match="hunter_api_key is required"):
        ContactsConfig(enabled=True)
    with pytest.raises(ValidationError, match="hunter_api_key is required"):
        ContactsConfig(enabled=True, hunter_api_key=SecretStr(""))


def test_enabled_with_key_is_valid() -> None:
    assert ContactsConfig(enabled=True, hunter_api_key=_KEY).enabled is True


def test_verify_top_n_cannot_exceed_contacts_per_lead() -> None:
    with pytest.raises(ValidationError, match="verify_top_n"):
        ContactsConfig(max_contacts_per_lead=2, verify_top_n=3)
    assert ContactsConfig(max_contacts_per_lead=2, verify_top_n=2).verify_top_n == 2


def test_searching_lease_covers_twice_the_task_timeout() -> None:
    # The field floor (600) already sits above 2 * task timeout; the model
    # validator keeps that true if the task timeout is ever raised.
    assert 2 * _CONTACTS_TIMEOUT_S <= 600
    assert ContactsConfig(searching_stale_s=600).searching_stale_s == 600
    with pytest.raises(ValidationError):
        ContactsConfig(searching_stale_s=599)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"timeout_s": 0.5},
        {"timeout_s": 61.0},
        {"max_concurrency": 0},
        {"max_concurrency": 11},
        {"candidate_limit": 0},
        {"candidate_limit": 26},
        {"max_contacts_per_lead": 0},
        {"max_contacts_per_lead": 6},
        {"verify_top_n": -1},
        {"verify_top_n": 6},
        {"min_provider_confidence": -1},
        {"min_provider_confidence": 101},
        {"max_attempts": 0},
        {"max_attempts": 11},
        {"pending_stale_s": 299},
        {"searching_stale_s": 599},
        {"verifier": "other"},
        {"provider": "other"},
        {"unknown_field": 1},
    ],
)
def test_out_of_range_values_are_rejected(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ContactsConfig(**kwargs)


def test_api_key_is_masked_in_repr() -> None:
    cfg = ContactsConfig(enabled=True, hunter_api_key=_KEY)
    assert "hunter-test-key" not in repr(cfg)
