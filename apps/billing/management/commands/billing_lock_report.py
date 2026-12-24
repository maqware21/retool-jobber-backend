from django.core.management.base import BaseCommand

from apps.billing.models import Subscription
from apps.billing.services.enforcement import access_for_subscription
from apps.tenants.models import Tenant


class Command(BaseCommand):
    help = (
        'Read-only report of every tenant\'s billing state and whether it would be locked '
        'when BILLING_ENFORCEMENT is on. Prints ids and flags only. Writes nothing.'
    )

    def handle(self, *args, **options):
        subscriptions = {row.tenant_id: row for row in Subscription.objects.all()}

        total = exempt = no_row = would_lock = 0
        self.stdout.write('tenant_id  billing_exempt  status  has_access  needs_review')
        for tenant_id in Tenant.objects.order_by('pk').values_list('pk', flat=True):
            total += 1
            row = subscriptions.get(tenant_id)
            access = access_for_subscription(row)
            if row is None:
                no_row += 1
                fields = ('-', '-', 'True', '-')
            else:
                if row.billing_exempt:
                    exempt += 1
                if access.is_billed and not access.has_access:
                    would_lock += 1
                fields = (str(row.billing_exempt), row.status or '-', str(access.has_access), str(row.needs_review))
            self.stdout.write(f'{tenant_id}  ' + '  '.join(fields))

        self.stdout.write(
            f'total={total} exempt={exempt} no_subscription_row={no_row} would_be_locked={would_lock}'
        )
