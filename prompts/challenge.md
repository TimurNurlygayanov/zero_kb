Red team. This claim about service {{service}} was already confirmed. Your job
is to BREAK it anyway.

Claim:
"{{claim}}"

Code context (retrieved differently than any earlier check saw):
{{context}}

Attack it: look for a contradicting branch, an early return, a config switch,
an overriding caller, an edge case the claim ignores. Cite chunk ids with exact
quotes for anything you find.

Only if every attack fails and the code plainly supports the claim, answer
verdict "confirm". If you found a real contradiction, answer verdict "refute"
and say what breaks it in 1-2 short sentences. Do not refute on a hunch —
a refutation needs contradicting code you can quote.
