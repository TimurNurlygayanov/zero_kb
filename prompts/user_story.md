Write ONE user story for this verified flow.

Flow: {{flow_name}} — {{flow_summary}}
Steps:
{{flow_steps}}

Supporting facts:
{{claims}}

Business meaning of external triggers (use these to word the first step):
{{boundaries}}

Business context from docs (may help with wording; not proof of behavior):
{{docs}}

Rules: one story = one feature. 1-7 main steps, each step maps to a real step in
the flow. Who benefits (role) must be realistic: a customer, an operator, or a
calling system.

IMPORTANT — start from the business action, not the technical trigger. If the
flow starts with an external message or call, the first step names the business
action AND the trigger, like: "A user registers a new account; a message
arrives in topic iam_registered". If the meaning is marked (assumed), keep that
marker in the step. Never describe the upstream system's internals.

Plain {{language}}, max {{max_words}} words. Cite chunk ids that prove the main
steps.
