"""Daily digest job."""

from celery import Celery, shared_task
from celery.schedules import crontab

from .mailer import send_email
from .store import conn

app = Celery("notifications")
app.conf.beat_schedule = {
    "send-daily-digest": {
        "task": "app.digest.send_daily_digest",
        "schedule": crontab(hour=6, minute=0),
    },
}


@shared_task
def send_daily_digest():
    cur = conn().cursor()
    cur.execute("SELECT email FROM customers WHERE digest_enabled = true")
    for (email,) in cur.fetchall():
        send_email(email, "Your daily shop digest")
