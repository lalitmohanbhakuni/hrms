from django.core.management.base import BaseCommand
from core.models import Company
from core.leave_utils import carry_forward_for_company


class Command(BaseCommand):
    help = "Run leave carry-forward from one year to the next"

    def add_arguments(self, parser):
        parser.add_argument('--from-year', type=int, required=True)
        parser.add_argument('--to-year', type=int, required=True)
        parser.add_argument('--company-id', type=int, default=None,
                            help="Optional: run for one company only")
        parser.add_argument('--dry-run', action='store_true')

    def handle(self, *args, **opts):
        from_y = opts['from_year']
        to_y   = opts['to_year']
        companies = (Company.objects.filter(pk=opts['company_id'])
                     if opts['company_id'] else Company.objects.all())

        for co in companies:
            self.stdout.write(f"Company: {co.name}  ({from_y} → {to_y})")
            if opts['dry_run']:
                r = carry_forward_for_company(co, from_y, to_y, dry_run=True)
                self.stdout.write("  [dry-run — no changes written]")
            else:
                r = carry_forward_for_company(co, from_y, to_y)
            self.stdout.write(
                f"  created={r['created']}  skipped={r['skipped']}  "
                f"carried={r['carried']}  expired={r['expired']}"
            )
