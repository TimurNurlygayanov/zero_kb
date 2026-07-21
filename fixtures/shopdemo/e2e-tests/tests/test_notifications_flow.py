"""End-to-end tests for registration welcome emails."""

import time

import requests

MAIL_MOCK = "http://mail-api-mock:9000"


def test_welcome_email_after_registration():
    requests.post("http://iam-mock:9100/register", json={"email": "new@shop.test"})
    time.sleep(2)  # wait for the kafka consumer
    sent = requests.get(f"{MAIL_MOCK}/sent").json()
    assert any(m["to"] == "new@shop.test" for m in sent)
