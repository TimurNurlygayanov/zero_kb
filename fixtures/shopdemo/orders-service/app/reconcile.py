"""Periodic reconciler: re-publishes events for orders stuck in 'new'."""

from apscheduler.schedulers.background import BackgroundScheduler

from .db import conn
from .events import publish_order_event

scheduler = BackgroundScheduler()


@scheduler.scheduled_job("interval", seconds=300)
def republish_stuck_orders():
    cur = conn().cursor()
    cur.execute("SELECT id, status FROM orders WHERE status = 'new'")
    for oid, status in cur.fetchall():
        publish_order_event({"id": oid, "status": status})
