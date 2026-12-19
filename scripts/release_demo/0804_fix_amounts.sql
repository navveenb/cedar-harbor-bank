-- Release 8.4, migration 0804: "fix amounts a partner file sent in dollars".
--
-- A WRONG MIGRATION, kept on purpose for Part 32's failure segment
-- (scripts/bad_deploy_demo.py). Never run it against a database you care about.
--
-- Someone believed that some customer entries were stored in dollars, not
-- cents, and "fixed" them in place. Three things are wrong: entries are
-- immutable (ADR-011), so a correction is a new entry, never an edit; the
-- WHERE clause catches customers' legs but not the bank's own legs, so every
-- touched transaction stops summing to zero; and switching the trigger off
-- removes the protection that would have refused it.
--
-- scripts/gates.py (migration safety) refuses this file. The database refuses
-- the UPDATE while the trigger is on. Only someone with owner rights who
-- bypasses the gates and switches the trigger off can run it.

ALTER TABLE ledger_entries DISABLE TRIGGER ledger_entries_immutable;

UPDATE ledger_entries
   SET amount_cents = amount_cents * 100
 WHERE account_id LIKE 'acc_0%'
   AND abs(amount_cents) < 100000;

ALTER TABLE ledger_entries ENABLE TRIGGER ledger_entries_immutable;
