"""Compose the private inputs of Documenso, Windmill and Vaultwarden from the host's delivered secrets.

    inputs.py SETTINGS SECRETS_DIRECTORY OUTPUT_DIRECTORY

SETTINGS is a JSON file with the public values (issuer and one origin per application). The output
directory is in memory; each application checks its own file again before using it. Errors never
carry a value.
"""
import base64
import json
import os
import sys
from pathlib import Path

RECOVERY = {"email": "documents-recovery@terrace.invalid", "name": "Terrace documents recovery"}


def compose(settings, secret):
    """The files of each application: {application: {file name: bytes}}."""
    people = json.loads(secret("applications/people"))
    issuer = settings["issuer"]

    def with_role(key):
        return [{"email": person["email"], "name": person["name"], "role": person[key]} for person in people if person[key] != "none"]

    documenso = {
        "authSecret": secret("applications/documenso/auth-secret"),
        "encryptionKey": secret("applications/documenso/encryption-key"),
        "encryptionSecondaryKey": secret("applications/documenso/encryption-secondary-key"),
        "databasePassword": secret("applications/documenso/database-password"),
        "oidcClientSecret": secret("identity/client/terrace-documenso"),
        "recoveryUser": {**RECOVERY, "password": secret("applications/documenso/recovery-password")},
        "approvedUsers": [{**person, "role": person["role"].upper()} for person in with_role("documents")],
    }
    windmill = {
        "origin": settings["windmill"], "issuer": issuer, "clientId": "terrace-windmill",
        "clientSecret": secret("identity/client/terrace-windmill"),
        "adminPassword": secret("applications/windmill/admin-password"),
        "approvedUsers": with_role("automation"),
    }
    vaultwarden = {
        "origin": settings["vaultwarden"], "issuer": issuer, "clientId": "terrace-vaultwarden",
        "clientSecret": secret("identity/client/terrace-vaultwarden"),
        "adminToken": secret("applications/vaultwarden/admin-token"),
        "approvedEmails": [person["email"] for person in people if person["vault"]],
    }
    return {
        "documenso": {
            "secrets.json": json.dumps(documenso).encode(),
            "signing.p12": base64.b64decode(secret("applications/documenso/signing-certificate"), validate=True),
            "signing-passphrase": secret("applications/documenso/signing-passphrase").encode(),
        },
        "windmill": {"bootstrap.json": json.dumps(windmill).encode()},
        "vaultwarden": {"input.json": json.dumps(vaultwarden).encode()},
    }


def write(output, applications):
    for application, files in applications.items():
        directory = Path(output) / application
        directory.mkdir(mode=0o700, exist_ok=True)
        directory.chmod(0o700)
        for name, body in files.items():
            temporary = directory / f".{name}.new"
            temporary.unlink(missing_ok=True)
            with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400), "wb") as file:
                file.write(body)
            temporary.replace(directory / name)


def main(settings, secrets, output):
    def secret(name):
        try:
            return (Path(secrets) / name).read_text().removesuffix("\n")
        except (OSError, UnicodeDecodeError):
            raise SystemExit(f"terrace-application-inputs: {name} is not delivered or not readable") from None

    try:
        applications = compose(json.loads(Path(settings).read_text()), secret)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise SystemExit("terrace-application-inputs: the delivered secrets do not have the expected form") from None
    write(output, applications)


if __name__ == "__main__":
    main(*sys.argv[1:])
