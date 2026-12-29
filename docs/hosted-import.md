# Moving work out of the hosted services

A design, tested on made-up exports only. Nothing has been exported from the services the club uses today, and nothing in
them changes: that needs access only the owner can give ([runbook](owner-runbook.md) 1.17), and a decision to run a standing
production, which has not been taken.

## Windmill

Export the hosted workspace as a tar archive with schedules and triggers included and **without** the encryption key
or plain secret values. Then, on a private computer:

```sh
tools/windmill-import-plan.py EXPORT.tar PLAN_DIRECTORY [--accept ITEM_FILE ...]
```

It contacts nothing. `import.json` holds the API calls for Terrace's Windmill in the order they must run;
`report.json` lists, by name, what a person must do. Review both before anything is sent. Sending the calls is not built.

| Hosted item | What happens |
| --- | --- |
| Scripts, flows, folders, resource types | Planned with their code, lock file and input form; a script in an unknown language is left out and listed. If a line of code or of a lock file seems to hold a credential, the whole script or flow is withheld and the line listed in `codeToRead` |
| Variables | Plain values are planned. A secret, or a plain value with a name like `api_token`, is planned empty and listed in `secretsToEnter`: enter it again from its source, ideally after changing it there |
| Resources, flow inputs, schedule arguments, form defaults | Fields named like credentials, private keys and addresses with a password are emptied and listed; references such as `$var:f/Members/password` stay |
| Summaries, descriptions and other text | Emptied and listed in `secretsToEnter` when a sentence seems to give a credential ("the password is ...") or the text looks random |
| Schedules | Planned switched off, so the hosted and the new copy never both run |
| Triggers (webhooks, HTTP routes, queues) | Left out and listed: each needs its new address and its own authentication |
| Users, groups, settings | Left out: people come from Terrace accounts and [approved bindings](windmill-host.md) |
| Personal items (`u/...`) | Left out and listed: their owner copies them to a folder first |

A script in a language other than Python or Bash is listed in `languagesToTest`: only those two have been run on
Terrace's own Windmill build.

`codeToRead` gives a path, a line number and the reason, never the text. Read each line. If it holds a credential, move
the credential to a secret variable in the hosted workspace, change it at its source, and export again. If it does not
(a spreadsheet's number, a checksum), run the tool again with `--accept` and the item's file in the export, such as `f/Members/sync.script.json`. Accepting an item turns off this search
for all of its text, so read all of it. The search looks for known token formats, values given to names such as `password` or
`API_KEY`, passwords in addresses and on command lines, sentences, and long text that mixes letters and digits at random. For
WordPress it also looks for keys, salts and passwords set with `define(...)`, values inside PHP's serialized options and post meta,
what is probably an application password as WordPress shows it (six groups of four, mostly mixing letters and digits or cases), and, in option and post meta rows, the value beside a
`meta_key` or `option_name` named like a credential. Text wrapped in base64 is decoded, at most twice, and searched the same way.
It misses a short or lower-case password that no such name or word introduces, as in `login("club", "sunshine")` or
`mysqli_connect(host, user, "sunshine")`, one that is itself a plain name such as `my_password`, one wrapped in base64 with
nothing inside or beside it that says what it is, base64 broken over several lines, other encodings (hexadecimal, URL encoding,
compression, encryption), a `define(...)` broken over two lines, a value shorter than four characters, a setting whose name only ends in `key` with a value
that does not mix letters and digits, an application password written without its spaces and without a name, and checksums or tokens of no
known format in a lock file. Still read the code.

Job history is not exported, and
other settings of a script or schedule (tags, limits, retries, handlers) are listed in `settingsToRepeat` to set again.
A `.ts` file without another marker is taken as Bun. An archive that contains the workspace encryption key is refused.

## Documenso

There is no export of a whole Documenso account, so there is no import tool.

- **Completed documents**: download each signed PDF with its certificate and audit log, and keep them as records. The
  seal is inside the file and stays valid without the hosted service. They are not loaded into the new Documenso.
- **Documents waiting for a signature**: finish or cancel them where they are. A signing link cannot move.
- **Templates**: recreate them by hand and send one to a test recipient.

## Vaultwarden

There is no shared vault to move. Each person exports from their current password manager and imports in the
Vaultwarden web page, then deletes the export file, which is not encrypted.

## Order, when the club decides to move

1. Build the plan, review it, and enter the secrets in the new Windmill.
2. Run each script and flow by hand against test accounts and compare with the hosted result.
3. Switch off the hosted schedule or trigger, then switch on the new one, one at a time. Going back is the reverse.
4. Keep the hosted services readable until the records have been checked.
