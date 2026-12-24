from rest_framework.test import APITestCase

from .models import Category


class CustomerCategoryListTests(APITestCase):
    def test_active_categories_include_descriptions_in_creation_order(self):
        first = Category.objects.create(name="First collection", description="First description")
        second = Category.objects.create(name="Second collection", description="Second description")
        Category.objects.create(name="Inactive collection", is_active=False)
        Category.objects.create(name="Deleted collection", is_deleted=True)

        response = self.client.get("/api/categories/shop/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["id"] for item in response.data], [first.id, second.id])
        self.assertEqual(response.data[0]["description"], "First description")

    def test_newly_created_active_category_is_returned(self):
        existing = Category.objects.create(name="Existing")
        created = Category.objects.create(name="Admin added", description="Just added")

        response = self.client.get("/api/categories/shop/")

        self.assertEqual([item["id"] for item in response.data], [existing.id, created.id])
        self.assertEqual(response.data[-1]["name"], "Admin added")

    def test_edit_and_deactivate_reflect_in_public_list(self):
        category = Category.objects.create(name="Editable", description="Before")
        category.description = "After"
        category.save(update_fields=["description"])
        response = self.client.get("/api/categories/shop/")
        self.assertEqual(response.data[0]["description"], "After")

        category.is_active = False
        category.save(update_fields=["is_active"])
        response = self.client.get("/api/categories/shop/")
        self.assertEqual(response.data, [])
