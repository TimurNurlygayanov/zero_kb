Build a branch model for testing this flow.

Flow: {{flow_name}}
Decision points found by static analysis (trusted locations):
{{decisions}}

Code context:
{{context}}

Turn the decision points into named factors with their possible levels.
A factor is a condition the flow branches on, for example:
- "billing-api response": levels 200, 402, 5xx, timeout
- "order.status": levels new, paid, shipped

Only levels the code actually handles, plus one "anything else" level.
For external services use only observed levels — never imagine their logic.
If an entity has a status field with transitions, list the states and the
transitions you can see ("new -> paid: successful charge").
Cite chunk ids with exact quotes for each factor.
