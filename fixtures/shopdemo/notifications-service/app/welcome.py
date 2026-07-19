"""Welcome emails for newly registered users.

We do not own registration — an upstream IAM system (closed source) publishes
events; we only consume them.
"""

import json
import os

from kafka import KafkaConsumer

from .mailer import send_email

REGISTRATION_TOPIC = os.environ.get("REGISTRATION_TOPIC", "iam-user-registered")


def run():
    consumer = KafkaConsumer(
        REGISTRATION_TOPIC,
        bootstrap_servers=os.environ.get("KAFKA_BROKERS", "kafka:9092"),
    )
    for msg in consumer:
        handle_registration(json.loads(msg.value))


def handle_registration(event: dict) -> None:
    email = event["email"]
    domain = event.get("domain", "us")
    if domain == "eu":
        # EU accounts need double opt-in before any marketing content
        send_email(email, "Welcome! Please confirm your subscription")
    else:
        send_email(email, "Welcome to the shop!")
