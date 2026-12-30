"""Read who signed the membership document, and what they chose, from Documenso.

The result is what record_completed_membership takes: the document's number, which
keeps a repeated delivery from adding a second row, and the member.

The signer must have one dropdown with exactly the options in MEMBERSHIPS and one
with exactly those in INSTALLMENTS. Documenso's editor gives dropdowns no name, so
the options identify them. Errors never quote the document or the token.
"""
import json
import re
import urllib.parse
import urllib.request

MEMBERSHIPS = {"standard", "rca", "abroad", "sophomore"}
INSTALLMENTS = {"1", "2"}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # A redirect would carry the token to another address.


def choice(fields: list, options: set) -> str:
    found = [field for field in fields if field["type"] == "DROPDOWN"
             and {option["value"] for option in (field["fieldMeta"] or {}).get("values") or []} == options]
    if len(found) != 1 or not found[0]["inserted"] or found[0]["customText"] not in options:
        raise ValueError(f"The signer needs exactly one completed dropdown with the options {sorted(options)}.")
    return found[0]["customText"]


def main(envelope_id: str, documenso_url: str, documenso_token: str) -> dict:
    if not re.fullmatch(r"envelope_[A-Za-z0-9]{1,64}", envelope_id):
        raise ValueError("Unexpected Documenso envelope ID.")
    address = urllib.parse.urlsplit(documenso_url)
    if address.scheme != "https" and (address.scheme, address.hostname) != ("http", "127.0.0.1"):
        raise ValueError("The Documenso address must use HTTPS or loopback.")
    request = urllib.request.Request(f"{documenso_url.rstrip('/')}/api/v2/envelope/{envelope_id}",
                                     headers={"Authorization": f"Bearer {documenso_token}"})
    try:
        opener = urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=20) as response:
            envelope = json.load(response)
    except Exception:
        raise RuntimeError("Could not read the document from Documenso. Check its address and API token.") from None
    if envelope["id"] != envelope_id or envelope["status"] != "COMPLETED":
        raise ValueError("Documenso does not report this document as completed.")
    document = re.fullmatch(r"document_([0-9]{1,10})", envelope["secondaryId"])
    if not document:
        raise ValueError("Unexpected Documenso document number.")
    # Viewers, approvers and people in copy are also recipients.
    signers = [person for person in envelope["recipients"] if person["role"] == "SIGNER"]
    if len(signers) != 1 or signers[0]["signingStatus"] != "SIGNED":
        raise ValueError("The document must have exactly one signer, who has signed.")
    fields = [field for field in envelope["fields"] if field["recipientId"] == signers[0]["id"]]
    member = {
        "name": signers[0]["name"],
        "email": signers[0]["email"],
        "membership": choice(fields, MEMBERSHIPS),
        "installments": int(choice(fields, INSTALLMENTS)),
    }
    return {"document_id": int(document[1]), "member": member}
