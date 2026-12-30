"""Find the completed document in Documenso's DOCUMENT_COMPLETED webhook.

The webhook has no field values, so the next step reads the signer and their
choices from Documenso itself. Errors never quote the event.
"""


def preprocessor(event: dict) -> dict:
    body = event["body"]
    if body.get("event") != "DOCUMENT_COMPLETED":
        raise ValueError("Not a DOCUMENT_COMPLETED webhook.")
    document = body.get("payload")
    if not isinstance(document, dict) or document.get("status") != "COMPLETED":
        raise ValueError("The webhook does not describe a completed document.")
    return {"envelope_id": document["envelopeId"]}
