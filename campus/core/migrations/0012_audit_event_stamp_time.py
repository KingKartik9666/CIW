"""The database stamps the audit time (REQ-GEN-05, EC-10; owner decision K-21, S-U2 U-1).

Before each insert into audit_event, a trigger sets occurred_at to clock_timestamp(), the
time of that insert, whatever time the application sent. clock_timestamp() and not now():
now() is the start of the transaction, so every row of one request would get the same time
and the rows would lose their write order. Like 0002, this runs as the owner role, which owns
the table; the application role does not (TR-DAT-07), so it cannot drop or disable the
trigger.

Reverse: the trigger and its function are dropped; the application's time counts again.
"""

from django.db import migrations

STAMP_TIME = """
CREATE FUNCTION audit_event_stamp_time() RETURNS trigger AS $$
BEGIN
    NEW.occurred_at := clock_timestamp();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
CREATE TRIGGER audit_event_stamp_time
    BEFORE INSERT ON audit_event
    FOR EACH ROW EXECUTE FUNCTION audit_event_stamp_time();
"""

DROP_STAMP_TIME = """
DROP TRIGGER audit_event_stamp_time ON audit_event;
DROP FUNCTION audit_event_stamp_time();
"""


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0011_ai_call_provider_error"),
    ]

    operations = [
        migrations.RunSQL(sql=STAMP_TIME, reverse_sql=DROP_STAMP_TIME),
    ]
