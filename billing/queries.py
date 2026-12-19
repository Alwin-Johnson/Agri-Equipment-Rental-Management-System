from collections import defaultdict
from decimal import Decimal

from django.db.models import DecimalField, ExpressionWrapper, F, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce

from .models import Bill, BillLine, Payment


UNPAID = (Bill.Status.ISSUED, Bill.Status.PARTLY_PAID)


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
    for bill in bills:
        total += bill.outstanding
        farmers.add(bill.farmer_id)
        villages[bill.farmer.village] += bill.outstanding
        if bill.due_date < today:
            overdue += bill.outstanding
    return {
        "total": total, "overdue": overdue, "farmer_count": len(farmers),
        "villages": sorted(villages.items(), key=lambda entry: (-entry[1], entry[0].name, entry[0].pk)),
    }
