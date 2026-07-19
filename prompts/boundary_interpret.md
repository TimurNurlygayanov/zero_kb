Our system receives an external trigger we do not produce ourselves:
{{kind}} "{{name}}".

We cannot see the upstream system. Your job: state the BUSINESS ACTION that
most likely causes this trigger, so scenarios can start from it.

How the code uses it (payload fields it reads, branches it takes):
{{context}}

Business documentation (if any):
{{docs}}

Rules:
- One short sentence for the meaning, e.g. "A user registered a new account".
- Name the actor: a user, an operator, or an upstream system.
- List variation dimensions ONLY for payload fields the code actually reads
  and branches on (e.g. "domain: different logic for eu vs us").
- Set based_on_docs=true only if the docs support the meaning; naming alone
  is a guess, keep based_on_docs=false then.
- Never invent details about the upstream system's internals.
