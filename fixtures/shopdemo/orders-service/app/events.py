"""Kafka event publishing."""

import json
import os

from kafka import KafkaProducer

ORDER_EVENTS_TOPIC = os.environ.get("ORDER_EVENTS_TOPIC", "order-events")

_producer = None


def producer() -> KafkaProducer:
    global _producer
    if _producer is None:
        _producer = KafkaProducer(bootstrap_servers=os.environ.get("KAFKA_BROKERS", "kafka:9092"))
    return _producer


def publish_order_event(event: dict) -> None:
    producer().send(ORDER_EVENTS_TOPIC, json.dumps(event).encode())
