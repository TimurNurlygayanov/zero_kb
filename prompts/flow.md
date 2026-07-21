Trace the end-to-end business flow around {{subject}}.

Involved services: {{services}}

Business meaning of external triggers (context; assumed unless marked otherwise):
{{boundaries}}

Chain skeleton (deterministic, from the code graph):
{{chain}}

Code from the involved services:
{{context}}

Verified facts:
{{claims}}

Describe the flow: a short name, a 1-2 sentence summary, and the ordered steps
(what happens in which service, what data moves). Only steps you can see in the
code. If a chain skeleton is given above, follow its hops in order: each step
must describe what really happens at that hop AND say how often it runs, using
the [runs: ...] notes (per request, continuous consumer, or the job schedule).
If the flow reaches an external (closed) service, the step must say only what
is sent and what is expected back. Cite chunk ids with short exact quotes.

Also fill steps_structured: up to 10 short records {"actor": ..., "action": ...,
"target": ...} for a diagram. actor and target MUST be names that appear above —
a service, topic, table, job, or external service. Never invent a system.
action is 2-5 plain words, e.g. {"actor": "orders-service",
"action": "publishes order status", "target": "order-events"}.
