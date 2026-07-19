Compare the message contract between producer and consumer of topic "{{topic}}".

Producer code ({{producer_service}}):
{{producer_context}}

Consumer code ({{consumer_service}}):
{{consumer_context}}

List the fields the producer actually sends, and the fields the consumer actually
reads. Only fields visible in the code. Then state whether the consumer reads any
field the producer does not send, or vice versa. Cite chunk ids with exact quotes.
If the shapes are built dynamically and not visible, say "unknown contract".
