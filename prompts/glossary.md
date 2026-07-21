Extract the DOMAIN terms used by the service "{{service}}" — the business
words a new team member would need explained: entity names, statuses, event
names' business meaning, money/limit/permission concepts.

Rules:
- Only terms with a specific meaning in THIS system. Skip generic programming
  words (queue, handler, endpoint, config, database).
- Define each term by what the code actually does with it, in 1-2 plain short
  sentences a non-programmer understands.
- List other spellings the code uses as aliases (snake_case, abbreviations).
- Every term needs a citation: the chunk where the code gives it meaning.
- Max 10 terms. Fewer good terms beat many weak ones. An empty list is fine.

Verified facts about the service:
{{claims}}

Known structure:
{{structure}}

Code context:
{{context}}
