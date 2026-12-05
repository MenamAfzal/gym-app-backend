from django.db import models
from core_models.mixins.tenant_mixin import TenantMixin
from core_models.mixins.uuid_mixin import UUIDMixin
from core_models.mixins.timestamps import TimestampMixin
from apps.scheduling.models import Location
from apps.users.models import User

class Product(UUIDMixin, TimestampMixin, TenantMixin):
    name = models.CharField(max_length=255)
    sku = models.CharField(max_length=100, unique=True, db_index=True)
    price = models.DecimalField(max_digits=10, decimal_places=2)
    location = models.ForeignKey(Location, on_delete=models.CASCADE, related_name='products')
    product_group = models.CharField(max_length=100, blank=True, default='', help_text="Product category/group for sales reporting")
    nominal_code = models.CharField(max_length=50, blank=True, default='', help_text="Accounting nominal/GL code")
    warning_level = models.PositiveIntegerField(default=5, help_text="Low-stock warning threshold")

    @property
    def current_stock(self):
        # Calculate current stock by aggregating all transactions
        from apps.core.tenants.context import bypass_tenant_isolation
        with bypass_tenant_isolation():
            stock = self.transactions.aggregate(models.Sum('quantity'))['quantity__sum']
            return stock or 0

    def __str__(self):
        return f"{self.name} ({self.sku})"


class StockTransaction(UUIDMixin, TimestampMixin, TenantMixin):
    TRANSACTION_TYPES = [
        ('restock', 'Restock'),
        ('sale', 'Sale'),
        ('shrinkage', 'Shrinkage')
    ]
    PAYMENT_METHOD_CHOICES = [
        ('card', 'Card'),
        ('cash', 'Cash'),
        ('direct_debit', 'Direct Debit'),
        ('bank_transfer', 'Bank Transfer'),
        ('other', 'Other'),
    ]
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='transactions')
    quantity = models.IntegerField(help_text="Positive for restock, negative for sale/shrinkage")
    transaction_type = models.CharField(max_length=20, choices=TRANSACTION_TYPES)
    handled_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='stock_transactions')
    client = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='product_purchases')
    unit_price = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    total_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    payment_method = models.CharField(max_length=20, choices=PAYMENT_METHOD_CHOICES, default='card')
    notes = models.TextField(blank=True)

    def save(self, *args, **kwargs):
        if self.transaction_type == 'sale' and self.product_id:
            if self.unit_price is None:
                self.unit_price = self.product.price
            if self.total_amount is None and self.unit_price is not None:
                self.total_amount = abs(self.quantity) * self.unit_price
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.transaction_type} of {self.quantity} for {self.product.name}"
