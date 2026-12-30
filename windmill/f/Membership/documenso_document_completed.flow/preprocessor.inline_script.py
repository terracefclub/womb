"""Read who signed from Documenso's DOCUMENT_COMPLETED webhook.

The webhook names the document and its recipients. It carries no field values, so
the next step reads the signed choices from Documenso. Errors never quote the event.
"""


def preprocessor(event: dict) -> dict:
    body = event["body"]
    if body.get("event") != "DOCUMENT_COMPLETED":
        raise ValueError("Not a DOCUMENT_COMPLETED webhook.")
    document = body.get("payload")
    if not isinstance(document, dict) or document.get("status") != "COMPLETED":
        raise ValueError("The webhook does not describe a completed document.")
    # Viewers, approvers and people in copy are also recipients.
    signers = [person for person in document.get("recipients", []) if person["role"] == "SIGNER"]
    if len(signers) != 1 or signers[0]["signingStatus"] != "SIGNED":
        raise ValueError("The document must have exactly one signer, who has signed.")
    return {
        "envelope_id": document["envelopeId"],
        "recipient_id": signers[0]["id"],
        "name": signers[0]["name"],
        "email": signers[0]["email"],
    }
