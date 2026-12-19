from django.contrib import admin

from .models import Bill, BillLine, Loan, LoanPayment, Payment, SubsidyClaim, ToolDepositRefund


class BillLineInline(admin.TabularInline):
    model = BillLine
    extra = 0
    readonly_fields = ("amount",)


class PaymentInline(admin.TabularInline):
    model = Payment
    extra = 0


@admin.register(Bill)
class BillAdmin(admin.ModelAdmin):
    list_display = ("number", "farmer", "issued_on", "due_date", "status", "pay_after_mandi")
    list_filter = ("status", "pay_after_mandi", "issued_on")
    search_fields = ("number", "farmer__name", "farmer__phone")
    readonly_fields = ("total", "amount_paid", "balance")
    inlines = (BillLineInline, PaymentInline)


@admin.register(BillLine)
class BillLineAdmin(admin.ModelAdmin):
    list_display = ("bill", "description", "quantity", "unit", "rate", "amount")
    list_filter = ("unit",)
    search_fields = ("bill__number", "description")
    readonly_fields = ("amount",)


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = ("bill", "amount", "method", "paid_at", "reference")
    list_filter = ("method", "paid_at")
    search_fields = ("bill__number", "bill__farmer__name", "reference")


@admin.register(ToolDepositRefund)
class ToolDepositRefundAdmin(admin.ModelAdmin):
    list_display = ("checkout", "amount", "method", "refunded_at", "reference")
    list_filter = ("method", "refunded_at")
    search_fields = ("checkout__tool__name", "checkout__farmer__name", "reference")


@admin.register(Loan)
class LoanAdmin(admin.ModelAdmin):
    list_display = ("machine", "lender", "principal", "emi_amount", "start_date", "tenure_months")
    list_filter = ("lender", "start_date")
    search_fields = ("machine__name", "lender")


@admin.register(LoanPayment)
class LoanPaymentAdmin(admin.ModelAdmin):
    list_display = ("loan", "paid_on", "amount")
    list_filter = ("paid_on", "loan__lender")
    search_fields = ("loan__lender", "loan__machine__name")


@admin.register(SubsidyClaim)
class SubsidyClaimAdmin(admin.ModelAdmin):
    list_display = ("machine", "scheme", "percent", "amount_claimed", "status", "submitted_on")
    list_filter = ("status", "scheme")
    search_fields = ("machine__name", "scheme")
