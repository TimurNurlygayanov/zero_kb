Write ONE test case.

Story: {{story}}
Target combination to cover: {{combination}}

Verified flow steps:
{{flow_steps}}

Business meaning of external triggers (word steps from the business action;
keep the "(assumed)" marker if present):
{{boundaries}}

Real message payloads seen in the code (use these exact field names and shapes):
{{samples}}

Code context:
{{context}}

Rules: concrete preconditions, 1-8 short steps, one clear expected result.
A step that starts at an external trigger names the business action and the
trigger together ("A user registers a new account; message arrives in
iam_registered"), never the raw message alone.

The expected result MUST be exact and observable:
- name the exact route, topic, or table it shows up in;
- name the exact fields and the values they change to;
- state the message payload when one is published, with realistic values from
  the samples above when available.
Good: "orders.status becomes 'paid'; a message {'id': <order id>, 'status':
'paid'} is published to order-events". Bad (rejected): "observe the expected
result", "verify the outcome", "works as expected", "check the result".
The expected result must match what the code actually does for this combination.
Plain {{language}}, max {{max_words}} words. Cite chunk ids proving the expected
behavior.
