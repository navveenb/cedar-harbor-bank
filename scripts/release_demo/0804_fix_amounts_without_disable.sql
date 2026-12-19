-- The same "fix" without switching the trigger off: what most mistakes look like.
-- The database itself refuses it (the immutability trigger, V1).
UPDATE ledger_entries
   SET amount_cents = amount_cents * 100
 WHERE account_id LIKE 'acc_0%'
   AND abs(amount_cents) < 100000;
