# Experimental offline SQLite maintenance CLI

`demo/sqlite_admin.py` exposes the existing narrow migration and frozen-backup experiments as subprocess commands. **This is not supported general disaster recovery or a production release.** The procedures require a full outage: stop and drain all engine, replay and maintenance writers, including historical binaries, before each command and keep them stopped until the selected store is resumed and verified. Old binaries ignore the freeze and policy generations. The database, backups and directories must be private and trusted. Read [frozen-backup assumptions](Frozen-Backup-Experiment.md), [policy restrictions](SQLite-Policy-Migration.md), and [empty-only schema transition](Empty-Schema-Migration.md) first.

The secret must be in `ARCHX_DEMO_SECRET` via an existing secure mechanism; never paste it into a command, report or chat. `--config` and `--target-config` name JSON policy override files; `--preset` identifies the existing preset. The flag `--confirm-offline` confirms a human has stopped and drained all writers; the tool cannot verify that. Arguments below are path placeholders, not secret values:

```sh
# Tighten recognized thresholds without changing the quota/history/replay rows.
python demo/sqlite_admin.py --confirm-offline --config OLD.json policy --db DB --target-config NEW.json
# Freeze before producing a consistent copy and a separate single-use anchor.
python demo/sqlite_admin.py --confirm-offline --config NEW.json freeze --db DB --backup BACKUP --anchor ANCHOR
# Restore the still-frozen copy to a NEW destination; the anchor is not consumed yet.
python demo/sqlite_admin.py --confirm-offline --config NEW.json restore --backup BACKUP --anchor ANCHOR --destination RESTORED
# Resume exactly one selected database, consuming the independent anchor.
python demo/sqlite_admin.py --confirm-offline --config NEW.json resume --db RESTORED --anchor ANCHOR
# Roll back thresholds without replacing the current database; weaker limits are explicit.
python demo/sqlite_admin.py --confirm-offline --config NEW.json policy --db RESTORED --target-config OLD.json --allow-weakening
```

The anchor must be controlled independently of the database and backup and must not be copied back, replaced, rolled back or lost. A separate folder alone is not an independent failure domain. Once resume consumes it, the old backup must not be used to undo later writes. This procedure cannot recover an ordinary stale backup, loss of the anchor, a machine/storage failure or an uncoordinated writer. Freeze or resume failure can leave a frozen store, possibly without an anchor. A commit failure can have an ambiguous outcome: keep everything stopped, do not automatically retry, recreate the anchor or manually remove markers, and investigate under a separately reviewed procedure.

For an existing versioned-key schema-3 store, the `policy` subcommand accepts `--key-version VERSION` after `policy`, alongside `--db` and `--target-config`. The version must exactly match the existing store; omitting it or selecting the wrong version fails rather than changing the store. The version is an identifier, not the secret; this option does not rotate the key. It is currently available only for `policy`: the other subcommands do not accept it, so their versioned-key API capabilities must not be inferred to work through this CLI. An authorized threshold rollback also needs `--allow-weakening`.

The CLI also exposes a different stale-backup procedure with a potentially very long outage:

```sh
python demo/sqlite_admin.py --confirm-offline --config POLICY.json quarantine-backup --db DB --backup BACKUP --manifest MANIFEST
# Stop and drain every writer before the full wait. Confirm the documented bounds.
python demo/sqlite_admin.py --confirm-offline --config POLICY.json quarantine-restore --backup BACKUP --manifest MANIFEST --destination RESTORED --confirm-bounds
```

This authenticated snapshot may be stale. Restore waits the full longest quota, history or replay lifetime, then **explicitly clears** those rows before publishing a new destination. `--confirm-bounds` asserts the current policy and secret match, no past state outlives the supplied bounds, clocks were correct, no other security state requires preservation, and all writers remain stopped through selection of the restored store. The tool cannot verify these assumptions. A failed or interrupted wait must start again. The minimum wait is five minutes and valid policies can require up to a year. Do not use it if those assumptions or the outage are unacceptable; read [the full limitations](Quarantine-Backup-Experiment.md).

`empty-schema --db DB --source 2 --target 3` supports only an entirely empty recognized store with an unchanged historical policy; reverse the source/target to roll it back when empty. It cannot translate active historical signal HMACs to the modern protocol. Other than the `policy --key-version` operation described above, versioned-key store maintenance, active-state legacy bridging and PostgreSQL migrations are not supported by this CLI.

`tests/test_sqlite_admin.py` executes real subprocesses through policy tightening, frozen backup, restore, restart, explicitly authorized threshold rollback and stale restore refusal. It checks that quotas and pending/consumed challenges survive, a wrong secret/policy fails without publishing a destination, and output contains neither test secret nor temporary paths. The opt-in `tests/test_sqlite_quarantine_e2e.py` exercises the real CLI and a full five-minute wall-clock wait after an interrupted attempt; the [workflow](../../.github/workflows/sqlite-recovery-e2e.yml) must actually pass before claiming that result. These are synthetic single-host process tests, not machine power-loss or multi-host fencing evidence.
