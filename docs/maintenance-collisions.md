# Backup and maintenance timer windows

`platform/maintenance.json` is the shared source for the shipped default
calendar, randomized delay, and accuracy of `terrace-backup`,
`terrace-backup-check`, and `terrace-cms-sweep`. The backup and website modules
read it with `builtins.fromJSON`; their calendar options remain configurable by
host.

Run the offline checker and targeted tests from the Womb checkout:

```sh
python3 -B tools/maintenance-collisions.py
python3 -B tests/platform/test_maintenance_collisions.py -v
```

The checker parses the supported daily and weekday calendar forms and compares
their timer start windows cyclically over a week. A window includes both
`RandomizedDelaySec` and `AccuracySec`. Unsupported calendars, malformed JSON,
missing or duplicate keys, and invalid durations fail closed. CI runs the same
commands in the check-supervision job.

This verifies shipped defaults only; host calendar overrides are not evaluated.
Systemd's persistent catch-up can run a missed event after activation or a
reboot, outside its normal scheduled window. The checker does not model that
catch-up, held timers, or service runtime overlap (backup and check services
have six-hour limits). Consult the host's timer state and operating procedure
when coordinating a live restore or update.
