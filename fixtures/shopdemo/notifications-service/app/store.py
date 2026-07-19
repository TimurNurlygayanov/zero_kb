"""Read customer data from the shared orders DB."""

import psycopg2

_conn = None


def conn():
    global _conn
    if _conn is None:
        _conn = psycopg2.connect(host="postgres", dbname="shop")
    return _conn


def get_customer_email(order_id: int) -> str:
    cur = conn().cursor()
    cur.execute(
        "SELECT c.email FROM customers c JOIN orders o ON o.customer_id = c.id WHERE o.id = %s",
        (order_id,),
    )
    row = cur.fetchone()
    return row[0] if row else "unknown@example.com"
