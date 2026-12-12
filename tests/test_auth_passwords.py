"""T1: password normalization, policy and argon2id hashing (pilot password login plan)."""
import os
import subprocess
import sys
import unicodedata
from pathlib import Path

import pytest
from argon2 import extract_parameters, profiles

from auth import config
from auth.passwords import (MAX_PASSWORD_LENGTH, PasswordHasher, PasswordPolicyError, check_policy,
                            common_passwords, default_hasher, normalize_email, validate_email)

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def hasher():
    return PasswordHasher(profile=profiles.CHEAPEST)


def test_hash_verify_round_trip(hasher):
    stored = hasher.hash("long enough pilot secret")
    assert stored.startswith("$argon2id$")
    assert "long enough" not in stored
    assert hasher.verify(stored, "long enough pilot secret")
    assert not hasher.verify(stored, "long enough pilot secreT")


def test_verify_rejects_garbage_hash(hasher):
    assert hasher.verify("not-a-hash", "whatever password") is False


def test_nfkc_composed_and_decomposed_forms_both_verify(hasher):
    composed = "Çalışkan şifre örneği"
    decomposed = unicodedata.normalize("NFD", composed)
    assert composed != decomposed
    stored = hasher.hash(composed)
    assert hasher.verify(stored, decomposed)
    assert hasher.verify(hasher.hash(decomposed), composed)


@pytest.mark.parametrize("password", ["a" * 11, "b" * (MAX_PASSWORD_LENGTH + 1)])
def test_policy_rejects_length(password):
    with pytest.raises(PasswordPolicyError, match="characters"):
        check_policy(password, "pilot.user@example.com")


def test_policy_accepts_12_and_128_characters():
    assert check_policy("river stone 7", "pilot@example.com") == "river stone 7"
    assert check_policy("x9" * 64, "pilot@example.com")


def test_policy_length_counts_after_nfkc():
    # U+FB01 (fi ligature) becomes two characters under NFKC.
    assert len(check_policy("ﬁ" * 6, "pilot@example.com")) == 12


def test_policy_rejects_email_local_part_case_insensitively():
    with pytest.raises(PasswordPolicyError, match="email name"):
        check_policy("my-Serkan.Ops-key-77", "serkan.ops@example.com")


def test_policy_ignores_very_short_local_part():
    assert check_policy("unrelated words 991", "ab@example.com")


def test_policy_rejects_deny_list_entry_case_insensitively():
    assert "password123456" in common_passwords()
    with pytest.raises(PasswordPolicyError, match="too common"):
        check_policy("Password123456", "pilot@example.com")


def test_deny_list_has_about_a_thousand_long_entries():
    entries = common_passwords()
    assert 800 <= len(entries) <= 3000
    assert all(len(entry) >= 12 for entry in entries)


def test_policy_error_never_contains_the_password():
    secret = "Password123456"
    with pytest.raises(PasswordPolicyError) as error:
        check_policy(secret, "pilot@example.com")
    assert secret.lower() not in str(error.value).lower()


def test_email_normalization():
    assert normalize_email("  Pilot.User@Example.COM ") == "pilot.user@example.com"
    assert normalize_email("ｐｉｌｏｔ@example.com") == "pilot@example.com"  # fullwidth -> NFKC
    assert validate_email(" Ops@Forwarder.com.tr ") == "ops@forwarder.com.tr"
    for bad in ["", "no-at-sign", "a@b", "two@@x.com", "a b@x.com", "x@" + "d" * 320 + ".com"]:
        with pytest.raises(ValueError):
            validate_email(bad)


def test_dummy_hash_has_production_parameters():
    production = default_hasher()
    assert extract_parameters(production.dummy_hash()) == profiles.RFC_9106_LOW_MEMORY
    assert production.parameters == profiles.RFC_9106_LOW_MEMORY


def test_injected_profile_dummy_hash_matches_its_own_parameters(hasher):
    assert extract_parameters(hasher.dummy_hash()) == profiles.CHEAPEST
    assert hasher.dummy_hash() == hasher.dummy_hash()


def test_password_login_flag(monkeypatch):
    monkeypatch.delenv("CARGOAI_PASSWORD_LOGIN", raising=False)
    assert config.password_login_enabled() is False
    monkeypatch.setenv("CARGOAI_PASSWORD_LOGIN", "1")
    assert config.password_login_enabled() is True
    monkeypatch.setenv("CARGOAI_PASSWORD_LOGIN", "yes")
    with pytest.raises(config.AuthConfigError):
        config.password_login_enabled()


def test_api_imports_without_argon2():
    code = ("import sys; sys.modules['argon2'] = None\n"
            "import api.main\n"
            "import auth.passwords\n"
            "assert 'argon2' not in [m for m in sys.modules if m.startswith('argon2.')]\n")
    env = {**os.environ, "OPENAI_API_KEY": "offline-test-placeholder"}
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr[-2000:]
