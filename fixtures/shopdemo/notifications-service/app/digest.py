"""Daily digest job."""

from celery import shared_task

from .mailer import send_email
from .store import conn


@shared_task
def send_daily_digest():
    cur = conn().cursor()
    cur.execute("SELECT email FROM customers WHERE digest_enabled = true")
    for (email,) in cur.fetchall():
        send_email(email, "Your daily shop digest")
