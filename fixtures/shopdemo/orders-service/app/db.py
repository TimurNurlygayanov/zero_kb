"""Postgres access for orders."""

import psycopg2

_conn = None


def conn():
    global _conn
    if _conn is None:
        _conn = psycopg2.connect(host="postgres", dbname="shop")
    return _conn


def insert_order(payload: dict) -> dict:
    cur = conn().cursor()
    cur.execute(
        "INSERT INTO orders (customer_id, total, status) VALUES (%s, %s, 'new') RETURNING id",
        (payload["customer_id"], payload["total"]),
    )
    oid = cur.fetchone()[0]
    conn().commit()
    return {"id": oid, "status": "new"}


def get_order(order_id: int):
    cur = conn().cursor()
    cur.execute("SELECT id, customer_id, total, status FROM orders WHERE id = %s", (order_id,))
    row = cur.fetchone()
    if row is None:
        return None
    return {"id": row[0], "customer_id": row[1], "total": row[2], "status": row[3]}


def update_status(order_id: int, status: str) -> None:
    cur = conn().cursor()
    cur.execute("UPDATE orders SET status = %s WHERE id = %s", (status, order_id))
    conn().commit()
