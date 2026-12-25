"""Refuse to run website environments that share any secret value.

Reads the private directories named on the command line. Prints environment and
file names only, never a value or its fingerprint.
"""
import hashlib
import sys
from pathlib import Path

# Whole files that are secret, relative to one environment's directory.
FILES = ("inputs/db-password", "backup/password", "backup/ssh-key", "tls/key.pem")
ENVIRONMENT_FILES = ("inputs/cms.env", "inputs/web.env")


def secrets(directory):
    for name in FILES:
        path = directory / name
        if path.is_file() and (value := path.read_bytes().strip()):
            yield name, value
    for name in ENVIRONMENT_FILES:
        path = directory / name
        if not path.is_file():
            continue
        for line in path.read_bytes().splitlines():
            key, _, value = line.partition(b"=")
            if key.endswith(b"SECRET") and value.strip():
                yield f"{name} {key.decode(errors='replace')}", value.strip()


def shared(directories):
    seen, problems = {}, []
    for directory in directories:
        for name, value in secrets(directory):
            other = seen.setdefault(hashlib.sha256(value).digest(), (directory.name, name))
            if other[0] != directory.name:
                problems.append(f"{directory.name} {name} equals {other[0]} {other[1]}")
    return problems


def main(arguments):
    problems = shared([Path(argument) for argument in arguments])
    for problem in problems:
        print(f"Refused: environments share a secret: {problem}.", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
