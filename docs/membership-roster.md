# Replay a membership roster write

The Windmill script `f/Membership/record_completed_membership` records one mapped Documenso completion in Google Sheets. The flow below uses it as its roster step. The hosted workspace still has its own version of the flow.

An authorized caller supplies the original positive numeric Documenso document ID, the target spreadsheet ID and tab, a protected Google service-account resource, and a member with four fields:

```json
{"name":"Example Member","email":"sample@example.invalid","membership":"standard","installments":2}
```

Use one Documenso instance and one dedicated spreadsheet for this roster. Reserve the positive document IDs for its receipt metadata. The tab must contain exactly one header for each of `name`, `email`, `membership`, and `installments`, in any order. Extra headers are allowed. The supported membership choices are `standard`, `rca`, `abroad`, and `sophomore`; installments must be 1 or 2. Member strings are written as literal cell values.

A single [Sheets batch update](https://developers.google.com/workspace/sheets/api/reference/rest/v4/spreadsheets/batchUpdate) appends the row and creates a [developer metadata](https://developers.google.com/workspace/sheets/api/guides/metadata) entry whose unique ID is the document ID. Its value is a digest of the four fields, and its location identifies the tab. Concurrent copies cannot both commit that ID. If a request fails or its response is lost, the script checks the marker. An exact match confirms the write. A conflicting marker requires an operator to reconcile the document and roster. An unreadable or absent marker leaves the outcome unconfirmed; restore Sheets access and replay the **same** document ID and field values. Every invocation attempts at most one batch and one reconciliation lookup.

The marker records a committed operation. Subsequent manual row edits or deletion do not remove the marker. Protect the tab and its header layout from concurrent manual edits; the batch does not lock the header read. Deleting the tab also deletes its metadata. Protect the metadata along with the roster, observe Google's per-spreadsheet metadata limits, and retain both in recovery procedures. Do not switch spreadsheets, clear a marker, or choose a new ID to bypass an error.

## The flow that receives the webhook

`f/Membership/documenso_document_completed` in this repository runs these steps:

1. **Preprocessor.** Accepts a `DOCUMENT_COMPLETED` webhook as Documenso 2.21.1 sends it and takes only the document's ID from it.
2. **Read the signer and their choices.** The webhook has no field values, so this step reads the document and its number from Documenso's API. There must be exactly one recipient with the role Signer; a club officer who countersigns needs another role, such as Approver. The signer needs one dropdown with exactly the options `standard`, `rca`, `abroad`, `sophomore`, and one with exactly `1`, `2`.
3. **Google Sheets.** The replay-safe script above, with the document's number as its ID. A repeated delivery succeeds without adding a second row.
4. **Payment email.** [Unfinished](operating-gaps.md#membership-flow-2026-12-30), and skipped with `skip_if`.

The API step needs the variables `f/Membership/documenso_url` and, as a secret, `f/Membership/documenso_api_token`. **This flow is not deployed:** nothing loads it into Terrace's Windmill, whose worker may only reach its own host, and the hosted workspace still has its own version.

This check delivers one signed document three times, twice back to back, to the flow's HTTP trigger in the Nix-built Windmill. Documenso and Sheets are stand-ins. The weekly run of the `Services` workflow includes it as `windmill-membership-check`; it builds Windmill, so pull requests do not. From a clean checkout on the Linux builder:

```sh
BUILD_LOCK=/absolute/shared/build.lock platform/run-check --impure --file platform/windmill-membership-check.nix
```

After changing the flow or a script in `windmill/f/Membership`, renew the hashes in `windmill/wmill-lock.yaml`, or `membership-contract` fails. From `windmill/`, with Bun; this needs no Windmill server:

```sh
bunx windmill-cli@1.917.0 generate-metadata rehash
```

## What job history keeps

Windmill stores every run's input and results, failed or not. For this flow that is the whole webhook, with names, addresses and signing tokens, and the member's four fields. The scripts' own errors and logs leave these out.

Terrace's Windmill deletes completed jobs, with their results and logs, after 7 days (`terrace.windmill.jobRetentionDays`; Windmill's default is 30). This applies to all jobs on the server, and older history is gone for good. Every start of the server sets the limit again, so a change in Windmill's own settings does not last. The check above confirms with a one-second limit that jobs, results and logs with the member's address then go; the [promotion test](nix-promotion.md#test) confirms the 7 days. Deleting a single flow's data after each run (`delete_after_use`) needs the Enterprise build; Terrace's community build ignores it. Database backups keep the data for as long as the backups are kept. The hosted workspace has its own retention.

## Reproduce the contract tests

From the Womb root, run the following. It uses the same pinned Python packages as the Windmill script. The simulated Sheets transport keeps synthetic data in process and cannot open network sockets to Google.

```sh
direnv exec . env UV_CACHE_DIR="$PWD/.devenv/membership-uv" uv run --no-project \
  --with-requirements windmill/f/Membership/merge_records_to_google_sheet.script.lock \
  python -m unittest discover -s tests/membership
direnv exec . env UV_CACHE_DIR="$PWD/.devenv/membership-uv" uv run --no-project \
  --with-requirements windmill/f/Membership/documenso_document_completed.flow/email_quickbooks_payment_link.inline_script.lock \
  python tests/membership/payment_email.py
```

The Google packages sign in with a made-up service account against a local token endpoint. The second command sends the unfinished payment email to a local mail server.

The `membership-contract` job runs these tests with Python 3.12, matching the Windmill lock. The concurrency guarantee derives from the documented unique metadata ID and atomic Sheets batch; the synthetic transport checks the client protocol, not the real provider implementation.

## Cutover prerequisites

Verify the protected signing template, final signer, field mappings, authenticated webhook route, spreadsheet ownership, job access and retention with the operator. The roster script trusts its caller to authenticate and map the completed document; the live HTTP path has been tested only with made-up data in a VM. The preprocessor does not log requests. Review the deployed job’s logging and prior log retention before enabling production traffic. Rehearse a duplicate and a lost acknowledgement against a disposable spreadsheet, including marker backup and recovery. Existing rows written by the old script have no marker. Pause old writes and reconcile the historical rows before deploying this flow. Never backfill by replaying the legacy history directly. Payment email delivery, its own delivery ledger, and the eventual flow switch remain separate work under [issue 5](https://gitlab.com/terrace/tech/womb/-/issues/5).
