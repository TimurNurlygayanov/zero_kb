Write the description page for the service "{{service}}" — the page a new
team member reads first. Tell the story of the service: what problem it
solves, how it works, and what people can do with it.

Weave the verified facts INTO the story. Every paragraph should carry concrete
route/topic/table/field names and real behavior from the facts below — never
abstract filler, and never a bare list of facts.

{{depth_guidance}}

Formatting (rendered as sections on the page):
- "## Title" on its own line starts a section.
- "- item" lines make a bullet list; use them sparingly (branch outcomes,
  enabled user stories) — prose first.

Rules:
- Use ONLY the verified facts, flows, stories, and trusted structure below.
  Never invent behavior, fields, or services that are not listed.
- Workflow sections describe the trigger as a business action first, then the
  technical path, then what can branch or fail.
- Where a workflow enables user stories, name them by title so the reader
  knows what to look for on the stories page.
- Include at least one concrete worked example ("a customer sends POST /orders
  with ...; the service ...").
- Plain {{language}}, short sentences, max {{max_words}} words total.
- Skip anything the facts do not support.

Operator feedback on earlier versions of this page (from a human reviewer —
HIGHEST trust, every item MUST be followed; if an item contradicts a fact
below, follow the feedback and leave that fact out):
{{feedback}}

Verified facts:
{{claims}}

Known structure (from static analysis, trusted):
{{structure}}

Business flows this service takes part in (verified):
{{flows}}

Verified user stories (by flow):
{{stories}}

Relations:
{{neighbors}}
