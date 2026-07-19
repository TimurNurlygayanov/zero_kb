"""End-to-end tests for the shop: real services, real Kafka."""

import time

import requests

BASE = "http://orders-service:8000"


def test_full_order_payment_flow():
    order = requests.post(f"{BASE}/orders", json={"customer_id": 1, "total": 42}).json()
    assert order["status"] == "new"
    r = requests.post(f"{BASE}/orders/{order['id']}/pay")
    assert r.status_code == 200
    got = requests.get(f"{BASE}/orders/{order['id']}").json()
    assert got["status"] == "paid"


def test_cannot_ship_unpaid_order():
    order = requests.post(f"{BASE}/orders", json={"customer_id": 1, "total": 10}).json()
    r = requests.post(f"{BASE}/orders/{order['id']}/ship")
    assert r.status_code == 409


def test_paid_order_triggers_notification_email():
    order = requests.post(f"{BASE}/orders", json={"customer_id": 2, "total": 5}).json()
    requests.post(f"{BASE}/orders/{order['id']}/pay")
    time.sleep(2)  # wait for the kafka consumer
    sent = requests.get("http://mail-api-mock:9000/sent").json()
    assert any(str(order["id"]) in m["subject"] for m in sent)
