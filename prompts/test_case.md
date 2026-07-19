Write ONE test case.

Story: {{story}}
Target combination to cover: {{combination}}

Verified flow steps:
{{flow_steps}}

Business meaning of external triggers (word steps from the business action;
keep the "(assumed)" marker if present):
{{boundaries}}

Code context:
{{context}}

Rules: concrete preconditions, 1-8 short steps, one clear expected result.
A step that starts at an external trigger names the business action and the
trigger together ("A user registers a new account; message arrives in
iam_registered"), never the raw message alone.
The expected result must match what the code actually does for this combination.
Plain {{language}}, max {{max_words}} words. Cite chunk ids proving the expected
behavior.
