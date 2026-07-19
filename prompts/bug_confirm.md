A possible bug was reported. Your job is to PROVE THE CODE IS FINE.

Suspicion ({{category}}): {{suspicion}}

Code context:
{{context}}

Look hard for the defense: a lock, a transaction, an idempotency key, a unique
constraint, a schema check, a retry, a guard clause — anything that makes this a
non-issue. If you find it, answer verdict "code_is_fine" and name the defense.

Only if there is truly no defense, answer verdict "real_concern" and give:
- a concrete trigger: the exact sequence of events that makes it fail
  (no concrete trigger = not a real concern)
- expected vs actual behavior, one short sentence each
- severity: critical (data loss/money), high (broken feature), medium, low
