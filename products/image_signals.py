from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver

from categories.models import Category
from config.public_media import PublicImageStorage, cloud_public_id
from .models import ProductImage


@receiver(post_delete, sender=ProductImage)
@receiver(post_delete, sender=Category)
def cleanup_deleted_public_image(sender, instance, **kwargs):
    field = instance.image
    if field.name and isinstance(field.storage, PublicImageStorage):
        field.storage.delete(field.name)


@receiver(pre_save, sender=ProductImage)
@receiver(pre_save, sender=Category)
def remember_replaced_public_image(sender, instance, raw=False, using="default", update_fields=None, **kwargs):
    if raw or not instance.pk or (update_fields is not None and "image" not in update_fields):
        return
    instance._previous_public_image = sender.objects.using(using).filter(pk=instance.pk).values_list("image", flat=True).first()


@receiver(post_save, sender=ProductImage)
@receiver(post_save, sender=Category)
def cleanup_replaced_public_image(sender, instance, raw=False, **kwargs):
    old_name = getattr(instance, "_previous_public_image", None)
    if hasattr(instance, "_previous_public_image"):
        del instance._previous_public_image
    if not raw and old_name != instance.image.name and cloud_public_id(old_name):
        instance.image.storage.delete(old_name)
