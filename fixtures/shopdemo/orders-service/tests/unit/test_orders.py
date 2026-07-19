from unittest.mock import patch

from app.main import create_order


def test_create_order_publishes_event():
    with patch("app.main.insert_order") as ins, patch("app.main.publish_order_event") as pub:
        ins.return_value = {"id": 1, "status": "new"}
        import asyncio

        asyncio.run(create_order({"customer_id": 5, "total": 10}))
        pub.assert_called_once()
