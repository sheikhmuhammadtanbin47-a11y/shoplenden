"""No customer Accept step any more: old Pending entries become
confirmed immediately (customers have no time to Accept)."""
from django.db import migrations
from django.utils import timezone


def auto_confirm(apps, schema_editor):
    LedgerEntry = apps.get_model("core", "LedgerEntry")
    LedgerEntry.objects.filter(status="pending").update(
        status="accepted", status_at=timezone.now())


class Migration(migrations.Migration):
    dependencies = [("core", "0001_initial")]
    operations = [migrations.RunPython(auto_confirm,
                                       migrations.RunPython.noop)]
