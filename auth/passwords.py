"""Password normalization, policy and argon2id hashing.

`argon2` is imported lazily (only when a hasher is built), so the API and the local demo start in an
environment without argon2-cffi. Production always uses RFC 9106 low-memory parameters; tests inject a
cheaper profile through `PasswordHasher(profile=...)`.
"""
from functools import lru_cache
from pathlib import Path
import unicodedata

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 128
MAX_EMAIL_LENGTH = 320
# A shorter local part (e.g. "a@x.com") would reject most passwords by containment alone.
MIN_LOCAL_PART_CHECK = 3
_COMMON_PASSWORDS_FILE = Path(__file__).with_name("common_passwords.txt")


class PasswordPolicyError(ValueError):
    """The message is safe to show to the CLI operator; it never contains the password."""


def normalize_password(password: str) -> str:
    if not isinstance(password, str):
        raise TypeError("password must be text")
    return unicodedata.normalize("NFKC", password)


def normalize_email(email: str) -> str:
    """strip, NFKC, lowercase. Used for storage, lookup and the attempt key alike."""
    if not isinstance(email, str):
        raise TypeError("email must be text")
    return unicodedata.normalize("NFKC", email.strip()).lower()


def validate_email(email: str) -> str:
    """Normalized single plain address (CLI side; login only normalizes and bounds)."""
    value = normalize_email(email)
    if (not value or len(value) > MAX_EMAIL_LENGTH or value.count("@") != 1
            or any(ch.isspace() or not ch.isprintable() for ch in value)):
        raise ValueError("Email must be a single plain address of at most 320 characters")
    local, domain = value.split("@")
    if not local or "." not in domain.strip("."):
        raise ValueError("Email must be a single plain address of at most 320 characters")
    return value


@lru_cache(maxsize=1)
def common_passwords() -> frozenset:
    lines = _COMMON_PASSWORDS_FILE.read_text(encoding="utf-8").splitlines()
    return frozenset(line.strip().casefold() for line in lines if line.strip() and not line.startswith("#"))


def check_policy(password: str, email: str) -> str:
    """Return the normalized password or raise PasswordPolicyError (NIST 800-63B style, no composition rules)."""
    value = normalize_password(password)
    if len(value) < MIN_PASSWORD_LENGTH:
        raise PasswordPolicyError(f"Password must have at least {MIN_PASSWORD_LENGTH} characters")
    if len(value) > MAX_PASSWORD_LENGTH:
        raise PasswordPolicyError(f"Password must have at most {MAX_PASSWORD_LENGTH} characters")
    folded = value.casefold()
    local = normalize_email(email).split("@", 1)[0].casefold()
    if len(local) >= MIN_LOCAL_PART_CHECK and local in folded:
        raise PasswordPolicyError("Password must not contain the email name")
    if folded in common_passwords():
        raise PasswordPolicyError("Password is too common")
    return value


def _production_profile():
    from argon2 import profiles
    return profiles.RFC_9106_LOW_MEMORY


class PasswordHasher:
    """argon2id hashing with a dummy hash of the same parameters for unknown accounts."""

    def __init__(self, profile=None):
        from argon2 import PasswordHasher as Argon2Hasher
        self.parameters = profile if profile is not None else _production_profile()
        self._hasher = Argon2Hasher.from_parameters(self.parameters)
        self._dummy = None

    def hash(self, password: str) -> str:
        return self._hasher.hash(normalize_password(password))

    def verify(self, password_hash: str, password: str) -> bool:
        from argon2.exceptions import InvalidHashError, VerificationError
        try:
            return self._hasher.verify(password_hash, normalize_password(password))
        except (VerificationError, InvalidHashError):
            return False

    def dummy_hash(self) -> str:
        if self._dummy is None:
            self._dummy = self._hasher.hash("cargoai-dummy-password-for-unknown-accounts")
        return self._dummy


@lru_cache(maxsize=1)
def default_hasher() -> PasswordHasher:
    return PasswordHasher()
