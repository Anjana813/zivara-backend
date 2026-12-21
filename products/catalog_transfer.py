"""Catalog-only transfer. No customer data or historical movements are serialized."""
import hashlib
import json
import os
from pathlib import Path

from django.conf import settings
from django.core import serializers
from django.core.management.color import no_style
from django.db import connection, transaction
from django.db.models import Sum

from categories.models import Category
from products.models import Product, ProductImage, ProductVariant, StockMovement

MODELS = (Category, Product, ProductVariant, ProductImage)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()).hexdigest()


def database_fingerprint():
    config = connection.settings_dict
    return digest([str(config.get(key, "")) for key in ("ENGINE", "HOST", "PORT", "NAME")])


def require_postgres():
    if connection.vendor != "postgresql":
        raise ValueError("PostgreSQL is required.")


def external_path(filename):
    path = Path(filename).expanduser().resolve()
    # The project root contains both repositories. Also reject paths in other Git trees.
    if path.is_relative_to(Path(settings.BASE_DIR).resolve().parent):
        raise ValueError("Use an export path outside the project repositories.")
    if any((parent / ".git").exists() for parent in (path.parent, *path.parent.parents)):
        raise ValueError("Use a path outside Git repositories.")
    return path


def catalog_rows():
    return json.loads(serializers.serialize(
        "json", (obj for model in MODELS for obj in model.objects.order_by("pk")),
    ))


def make_export():
    require_postgres()
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        rows = catalog_rows()
        reservations = dict(StockMovement.objects.values("variant_id").annotate(
            total=Sum("reserved_quantity_delta")).values_list("variant_id", "total"))
        stock = {}
        for row in rows:
            if row["model"] != "products.productvariant":
                continue
            physical = row["fields"]["stock"]
            reserved = reservations.get(row["pk"], 0) or 0
            if not 0 <= reserved <= physical:
                raise ValueError(f"Invalid stock or reservations for variant {row['pk']}.")
            stock[str(row["pk"])] = {"physical": physical, "reserved": reserved,
                                     "opening": physical - reserved}
            row["fields"]["stock"] = physical - reserved
        payload = {"version": 1, "source": database_fingerprint(), "rows": rows, "stock": stock}
        validate_payload(payload)
        return {**payload, "sha256": digest(payload)}


def validate_payload(payload):
    if payload.get("version") != 1:
        raise ValueError("Unsupported catalog version.")
    allowed = {model._meta.label_lower: model for model in MODELS}
    ids = {label: set() for label in allowed}
    by_label = {label: [] for label in allowed}
    for row in payload["rows"]:
        label, pk = row["model"], row["pk"]
        if label not in allowed or type(pk) is not int or pk <= 0 or pk in ids[label]:
            raise ValueError("Invalid catalog model or duplicate ID.")
        expected = {field.name for field in allowed[label]._meta.concrete_fields if not field.primary_key}
        if set(row["fields"]) != expected:
            raise ValueError("Catalog fields do not match this application version.")
        ids[label].add(pk)
        by_label[label].append(row)
    for row in by_label["products.product"]:
        if row["fields"]["category"] not in ids["categories.category"]:
            raise ValueError("Missing category.")
    variants = {r["pk"]: r["fields"] for r in by_label["products.productvariant"]}
    for pk, fields in variants.items():
        entry = payload["stock"].get(str(pk), {})
        if (fields["product"] not in ids["products.product"]
                or any(type(entry.get(k)) is not int or entry[k] < 0 for k in ("physical", "reserved", "opening"))
                or entry["physical"] - entry["reserved"] != entry["opening"]
                or fields["stock"] != entry["opening"]):
            raise ValueError(f"Invalid variant or opening stock: {pk}.")
    if set(payload["stock"]) != {str(pk) for pk in variants}:
        raise ValueError("Unexpected stock entries.")
    for row in by_label["products.productimage"]:
        f = row["fields"]
        if f["product"] not in ids["products.product"]:
            raise ValueError("Missing image product.")
        if f["variant"] is not None and (
            f["variant"] not in variants or variants[f["variant"]]["product"] != f["product"]
        ):
            raise ValueError("Image variant belongs to a different product.")


def read_export(filename):
    data = json.loads(external_path(filename).read_text(encoding="utf-8"))
    checksum = data.pop("sha256", None)
    if checksum != digest(data):
        raise ValueError("Export checksum mismatch.")
    validate_payload(data)
    return data


def write_export(filename):
    path = external_path(filename)
    data = make_export()
    # Never overwrite an existing export.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    return data


@transaction.atomic
def import_catalog(data):
    require_postgres()
    validate_payload(data)
    if database_fingerprint() == data["source"]:
        raise ValueError("Refusing to import into the source database.")
    # Serialize imports and exclude concurrent catalog writes until commit.
    with connection.cursor() as cursor:
        tables = ", ".join(connection.ops.quote_name(m._meta.db_table) for m in (*MODELS, StockMovement))
        cursor.execute(f"LOCK TABLE {tables} IN EXCLUSIVE MODE NOWAIT")
    if any(model.objects.exists() for model in (*MODELS, StockMovement)):
        raise ValueError("Target catalog and stock ledger must be empty.")
    for item in serializers.deserialize("json", json.dumps(data["rows"])):
        item.save()
    for variant in ProductVariant.objects.order_by("pk"):
        StockMovement.objects.create(
            variant=variant, previous_quantity=0, changed_quantity=variant.stock,
            updated_quantity=variant.stock, movement_type="opening",
            reason="Catalog import opening balance",
            operation_reference=f"catalog-import-opening:{variant.pk}",
        )
    with connection.cursor() as cursor:
        for sql in connection.ops.sequence_reset_sql(no_style(), [*MODELS, StockMovement]):
            cursor.execute(sql)
    verify_catalog(data)


def verify_catalog(data):
    validate_payload(data)
    expected = {(r["model"], r["pk"]): r["fields"] for r in data["rows"]}
    actual = {(r["model"], r["pk"]): r["fields"] for r in catalog_rows()}
    if expected != actual:
        raise ValueError("Catalog differs from the export.")
    for pk, quantities in data["stock"].items():
        movement = StockMovement.objects.filter(operation_reference=f"catalog-import-opening:{pk}").first()
        if not movement or (movement.variant_id, movement.movement_type, movement.previous_quantity,
                            movement.changed_quantity, movement.updated_quantity,
                            movement.reserved_quantity_delta) != (
                                int(pk), "opening", 0, quantities["opening"], quantities["opening"], 0):
            raise ValueError(f"Opening ledger mismatch for variant {pk}.")
