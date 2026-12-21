from django.db import models
from config.public_media import PublicImageStorage


class Category(models.Model):

    name = models.CharField(
        max_length=255,
        unique=True
    )

    description = models.TextField(
        null=True,
        blank=True
    )

    image = models.ImageField(
        upload_to="categories/",
        storage=PublicImageStorage("categories"),
        max_length=255,
        null=True,
        blank=True
    )

    is_active = models.BooleanField(default=True)

    is_deleted = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "categories"
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return self.name
