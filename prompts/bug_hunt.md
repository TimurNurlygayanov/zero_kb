Look for real problems in this code. Service: {{service}}.

Code:
{{context}}

Verified behavior facts:
{{claims}}

Look for (only these categories):
- race conditions: check-then-act on shared data, non-idempotent Kafka
  consumers, missing transactions or locks
- error handling gaps: swallowed errors, missing timeout/retry, partial writes
- conflicting logic: two places doing the same thing differently
- state machine issues: transitions with no guard, unreachable states

Report at most 3 suspicions. Skip anything you are not reasonably sure about —
finding nothing is a fine answer. Each suspicion: category, 1-2 short sentences,
citations (chunk id + exact quote).
