"""Orders service: REST API for orders, publishes order events to Kafka."""

import os

import httpx
from fastapi import FastAPI, HTTPException

from .db import get_order, insert_order, update_status
from .events import publish_order_event

app = FastAPI()

BILLING_URL = os.environ.get("BILLING_URL", "http://billing-api:8080")


@app.post("/orders")
async def create_order(payload: dict):
    order = insert_order(payload)
    publish_order_event({"id": order["id"], "status": "new"})
    return order


@app.post("/orders/{order_id}/pay")
async def pay_order(order_id: int):
    order = get_order(order_id)
    if order is None:
        raise HTTPException(404)
    # NOTE: check-then-act race — two concurrent pays both pass this check
    if order["status"] != "new":
        raise HTTPException(409, "already paid")
    resp = httpx.post(f"{BILLING_URL}/charge", json={"order_id": order_id})
    if resp.status_code == 200:
        update_status(order_id, "paid")
        publish_order_event({"id": order_id, "status": "paid"})
        return {"ok": True}
    elif resp.status_code == 402:
        update_status(order_id, "payment_failed")
        return {"ok": False, "reason": "declined"}
    else:
        raise HTTPException(502, "billing unavailable")


@app.post("/orders/{order_id}/ship")
async def ship_order(order_id: int):
    order = get_order(order_id)
    if order is None:
        raise HTTPException(404)
    if order["status"] != "paid":
        raise HTTPException(409, "not paid yet")
    update_status(order_id, "shipped")
    publish_order_event({"id": order_id, "status": "shipped"})
    return {"ok": True}


@app.get("/orders/{order_id}")
async def read_order(order_id: int):
    order = get_order(order_id)
    if order is None:
        raise HTTPException(404)
    return order
