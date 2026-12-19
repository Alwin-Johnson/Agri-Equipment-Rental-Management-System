from collections import defaultdict
from decimal import Decimal

from django.db.models import DecimalField, Exists, ExpressionWrapper, F, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce

from operations.models import Job
from .models import Bill, BillLine, Payment


UNPAID = (Bill.Status.ISSUED, Bill.Status.PARTLY_PAID)


def in_dispute():
    """Bills whose farmer tapped "Nahi" on a job and the office hasn't settled it yet."""
    disputed = BillLine.objects.filter(bill_id=OuterRef("pk"), job__farmer_confirmation=Job.FarmerConfirmation.DISPUTED)
    return Q(Exists(disputed), dispute_resolved_at__isnull=True)


def with_balances(queryset):
    money = DecimalField(max_digits=14, decimal_places=2)

    def amount_sum(model):
        amounts = model.objects.filter(bill_id=OuterRef("pk")).order_by().values("bill_id")
        amounts = amounts.annotate(result=Sum("amount")).values("result")
        return Coalesce(Subquery(amounts, output_field=money), Value(Decimal("0.00")), output_field=money)

    return queryset.annotate(
        total_amount=amount_sum(BillLine), paid_amount=amount_sum(Payment),
    ).annotate(
        outstanding=ExpressionWrapper(F("total_amount") - F("paid_amount"), output_field=money),
    )


def collection_summary(bills, today):
    total = overdue = Decimal(0)
    farmers = set()
    villages = defaultdict(Decimal)
    rows = defaultdict(lambda: {"farmers": set(), "bills": 0, "overdue": Decimal(0), "total": Decimal(0)})
    for bill in bills:
        row = rows[bill.farmer.village]
        total += bill.outstanding
        farmers.add(bill.farmer_id)
        villages[bill.farmer.village] += bill.outstanding
        row["farmers"].add(bill.farmer_id)
        row["bills"] += 1
        row["total"] += bill.outstanding
        if bill.due_date < today:
            overdue += bill.outstanding
            row["overdue"] += bill.outstanding
    order = sorted(villages, key=lambda village: (-villages[village], village.name, village.pk))
    return {
        "total": total, "overdue": overdue, "farmer_count": len(farmers),
        "bill_count": sum(row["bills"] for row in rows.values()),
        "villages": [(village, villages[village]) for village in order],
        "village_rows": [{"village": village, **rows[village], "farmers": len(rows[village]["farmers"])} for village in order],
    }
