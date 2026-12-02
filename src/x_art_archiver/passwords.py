from __future__ import annotations

import secrets
import string

PASSWORD_SYMBOLS = "!@#$%^&*()-_=+[]{}:,.?"


def generate_password(length: int = 32) -> str:
    if not 12 <= length <= 256:
        raise ValueError("Password length must be between 12 and 256")
    groups = (string.ascii_lowercase, string.ascii_uppercase, string.digits, PASSWORD_SYMBOLS)
    characters = [secrets.choice(group) for group in groups]
    alphabet = "".join(groups)
    characters.extend(secrets.choice(alphabet) for _ in range(length - len(characters)))
    secrets.SystemRandom().shuffle(characters)
    return "".join(characters)
