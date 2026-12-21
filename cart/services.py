from products.inventory import get_reserved_quantity


def is_customer(user):
    return (user.is_authenticated and user.is_active and not user.is_staff and not user.is_superuser
            and not getattr(user, "is_admin", False) and not getattr(user, "is_blocked", False))


def get_available_stock(variant):
    return max(0, variant.stock - get_reserved_quantity(variant.pk))


def validate_variant_availability(variant):
    product = variant.product
    category = product.category
    if product.is_deleted or not product.is_active:
        return "This product is no longer available."
    if category.is_deleted or not category.is_active:
        return "This product category is unavailable."
    if not variant.is_active:
        return "This colour is no longer available."
    if get_available_stock(variant) <= 0:
        return "This item is out of stock."
    return None
