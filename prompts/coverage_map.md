Decide if this test case is already covered by an existing automated test.

Test case:
{{test_case}}

Candidate existing tests ({{level}} level):
{{context}}

Answer: covered "yes", "partial", or "no"; the level ("unit", "integration",
"e2e") and the test file path if covered. "partial" means the happy path is
tested but not this exact combination. Be strict: similar names are not enough,
the test must actually exercise the same behavior.
