import json
import tempfile
from pathlib import Path

# Mismos usuarios y hashes que el users.json del enunciado
# 'user' -> contraseña 'secret'
# 'jdoe' -> contraseña 'jdoe123'
USERS = {
    "user": {
        "comment": "password 'secret'",
        "fullname": "Testing User",
        "email": "test.user@example.com",
        "is_premium": False,
        "created_at": "2025-01-01T00:00:00Z",
        "salt": "1239459d33341643",
        "digest": "e749c418e1ccbf65c090c5c7859647b8"
    },
    "jdoe": {
        "comment": "password 'jdoe123'",
        "fullname": "John Doe",
        "email": "jdoe@example.com",
        "is_premium": False,
        "created_at": "2024-12-23T00:00:00Z",
        "salt": "7638e527d9c9d67a",
        "digest": "1763b227199003fcfba7b1c9dace6614"
    }
}


def make_users_file(testcase):
    """Escribe un fichero de usuarios temporal que se borra al terminar el test."""
    tmp = tempfile.TemporaryDirectory()
    testcase.addCleanup(tmp.cleanup)

    path = Path(tmp.name) / 'users.json'
    path.write_text(json.dumps(USERS))
    return path
