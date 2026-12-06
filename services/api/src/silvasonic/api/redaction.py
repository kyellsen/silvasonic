"""What the Station API never passes on: values encrypted at rest, and keys that name a secret.

One rule for every route that shows stored configuration (``GET /sync``,
``GET /settings``) and for the keys a service logged (``logs.py``).  It is a
net behind the real guarantee, not the guarantee: a settings field that holds
a credential is marked ``STATION_ONLY`` on its model and never dumped at all.
The net works by key name and by the ``enc:`` prefix, so it is best effort: a
secret under a harmless name, unencrypted, passes it.
"""

import re

from silvasonic.core.crypto import ENCRYPTED_PREFIX

#: rclone configuration keys that hold a secret, by exact name; ``GET /sync``
#: reads them for ``has_secret``.
SECRET_KEYS = (
    "pass",
    "password",
    "password2",
    "secret_access_key",
    "token",
    "client_secret",
    "key",
    "key_file",
    "key_file_pass",
    "key_pem",
    "sas_url",
    "service_account_file",
    "service_account_credentials",
)

#: Words that make a key a secret wherever they stand in it.
_SECRET_WORDS = frozenset(
    {
        "password",
        "passwd",
        "passphrase",
        "secret",
        "token",
        "credential",
        "credentials",
        "key",
        "pem",
        "sas",
        "pwd",
        "authorization",
        "cookie",
    }
)

#: A key splits into words at ``_``, ``-``, ``.`` and digits (``password2``).
_WORD_BREAK = re.compile(r"[_\-.\d]+")


def is_secret_key(key: str) -> bool:
    """Whether a configuration key names a secret.

    A key from :data:`SECRET_KEYS`, or one with a secret word in it
    (``api_key``, ``client_secret``, ``password2``).  ``pass`` counts at
    either end only (``pass``, ``key_file_pass``), so ``high_pass_hz`` stays.
    """
    name = key.lower()
    if name in SECRET_KEYS:
        return True
    words = [word for word in _WORD_BREAK.split(name) if word]
    if not words:
        return False
    return bool(_SECRET_WORDS.intersection(words)) or "pass" in (words[0], words[-1])


def is_encrypted(value: object) -> bool:
    """Whether a value is encrypted at rest (``enc:…``)."""
    return isinstance(value, str) and value.startswith(ENCRYPTED_PREFIX)
