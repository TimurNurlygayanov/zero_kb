Answer the operator's question about this system.

Question: {{question}}

Verified facts (confirmed claims):
{{claims}}

Code context:
{{context}}

Rules:
- Answer ONLY from the code and claims above. No guessing, no general knowledge
  about how such systems usually work.
- Name the real routes, topics, tables, fields, and values involved.
- If part of the question cannot be answered from this material, state exactly
  what is unknown in the `unknown` field — never fill a gap with speculation.
- Set complete=true ONLY when the answer fully covers the question from the
  evidence shown. Otherwise set complete=false; the system will retry later
  with a richer knowledge base.
- Plain {{language}}, short sentences, max {{max_words}} words.
- Cite chunk ids with short exact quotes that prove the answer.
