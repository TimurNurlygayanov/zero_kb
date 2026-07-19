"""Notifications service: consumes order events, emails customers."""

import json
import os

from kafka import KafkaConsumer

from .mailer import send_email
from .store import get_customer_email

TOPIC = os.environ.get("ORDER_EVENTS_TOPIC", "order-events")


def run():
    consumer = KafkaConsumer(TOPIC, bootstrap_servers=os.environ.get("KAFKA_BROKERS", "kafka:9092"))
    for msg in consumer:
        event = json.loads(msg.value)
        handle_event(event)


def handle_event(event: dict) -> None:
    # BUG (contract mismatch): producer sends {"id": ..., "status": ...}
    # but this consumer expects "order_id" — KeyError on every event
    order_id = event["order_id"]
    status = event.get("status")
    if status == "paid":
        email = get_customer_email(order_id)
        send_email(email, f"Order {order_id} is paid")
    elif status == "shipped":
        email = get_customer_email(order_id)
        send_email(email, f"Order {order_id} is on the way")
