from datetime import datetime, timezone
from copy import deepcopy
import hashlib
import re
import secrets
from urllib.parse import urlsplit

from bson import ObjectId
from flask import Blueprint, Response, jsonify, request

from ...catalog import (
    COLLECTION_HERO_LAYOUTS,
    COLLECTION_HERO_TYPES,
    PRODUCT_AVAILABILITY,
    add_product_reference,
    collection_document,
    collection_cover_source,
    collection_hero,
    collection_view,
    ensure_catalog_seed,
    managed_collections,
    product_collection_ids,
    product_view,
    remove_product_reference,
    update_product_order,
)
from ...order_fulfillment import RETURN_FULFILLMENT_STATUSES, actor_view, migrate_legacy_orders, timeline_event
from ...inventory import default_size_inventory, has_size_system, normalise_size_inventory, total_size_stock
from ...product_variants import VARIANT_STATUSES, find_variant, normalise_colour, product_with_computed_variants, sync_product_variants
from ...rbac import current_user, database, effective_permissions, requireStaff
from ...extensions import limiter
from ...time_utils import json_value as serialize_json_value
from ...product_administration import inventory_revision, configured_buckets, activation_errors, save_allocation
from ...workdrive import WorkDriveFileNotFound, WorkDriveUnavailable, download_file, file_id_from_permalink, external_share_id_from_permalink, is_supported_permalink

staff_bp = Blueprint("staff", __name__)


@staff_bp.before_request
@limiter.limit("300 per minute")
def _staff_api_rate_guard():
    return None


def _valid_collection_media_url(value: str) -> bool:
    if not value:
        return True
    if value.startswith("/"):
        return True
    parsed = urlsplit(value)
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.fragment:
        return False
    if parsed.hostname in {"workdrive.zoho.in", "workdrive.zohoexternal.in"}:
        return is_supported_permalink(value)
    return bool(parsed.hostname)


def _collection_slug(value: str) -> str:
    return re.sub(r"^-+|-+$", "", re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().casefold()))


def _validated_collection_hero(payload: dict, current: dict | None = None):
    hero = collection_hero(current or {})
    for key in ("type", "image", "video", "poster", "mobileImage", "mobileVideo", "layout", "label", "ctaLabel"):
        if key in payload:
            hero[key] = str(payload.get(key) or "").strip()
    if "images" in payload:
        if not isinstance(payload.get("images"), list) or len(payload["images"]) > 12:
            return None, "Hero images must be a list of at most 12 items."
        images = []
        for raw in payload["images"]:
            if not isinstance(raw, dict):
                return None, "Each hero image must be an object."
            image = str(raw.get("image") or "").strip()
            mobile_image = str(raw.get("mobileImage") or "").strip()
            if not image or not _valid_collection_media_url(image) or (mobile_image and not _valid_collection_media_url(mobile_image)):
                return None, "Each hero slide requires a valid desktop image and an optional valid mobile image."
            supplied_id = str(raw.get("id") or "").strip()
            slide_id = supplied_id if re.fullmatch(r"[A-Za-z0-9_-]{1,80}", supplied_id) else hashlib.sha256(f"{image}|{mobile_image}".encode()).hexdigest()[:16]
            images.append({
                "id": slide_id, "image": image, "mobileImage": mobile_image,
                "alt": str(raw.get("alt") or "").strip()[:240],
                "desktopObjectPosition": str(raw.get("desktopObjectPosition") or "center center").strip()[:80],
                "mobileObjectPosition": str(raw.get("mobileObjectPosition") or raw.get("desktopObjectPosition") or "center center").strip()[:80],
            })
        hero["images"] = images
    hero["type"] = hero["type"].lower()
    hero["layout"] = hero["layout"].lower()
    if hero["type"] not in COLLECTION_HERO_TYPES:
        return None, "Hero type must be image or video."
    if hero["layout"] not in COLLECTION_HERO_LAYOUTS:
        return None, "Choose a valid hero layout."
    for key in ("image", "video", "poster", "mobileImage", "mobileVideo"):
        if hero[key] and not _valid_collection_media_url(hero[key]):
            return None, f"Hero {key} must be an HTTPS API/public URL, a local API path, or an approved WorkDrive file/share link."
    if hero["type"] == "image" and not hero["image"] and "images" not in payload:
        return None, "An image hero requires a desktop image."
    if hero["type"] == "video" and not hero["video"]:
        return None, "A video hero requires a desktop video."
    return hero, None


def _normalize_catalog_media(items):
    """Keep legacy URL arrays while deriving safe structured catalog media."""
    structured, legacy = [], []
    for position, raw in enumerate(items or []):
        item = dict(raw) if isinstance(raw, dict) else {"url": str(raw or "").strip()}
        url = str(item.get("permalink") or item.get("url") or "").strip()
        if not url:
            continue
        parsed = urlsplit(url)
        provider = str(item.get("provider") or "").lower()
        media_type = str(item.get("type") or "image").lower()
        permalink = item.get("permalink")
        public_id = item.get("public_id")
        hostname = (parsed.hostname or "").lower()
        looks_like_workdrive = provider == "zoho_workdrive" or hostname in {"workdrive.zoho.in", "workdrive.zohoexternal.in"}
        if looks_like_workdrive:
            parts = [part for part in parsed.path.split("/") if part]
            if (parsed.scheme.lower() != "https" or hostname not in {"workdrive.zoho.in", "workdrive.zohoexternal.in"}
                    or parsed.username or parsed.password or parsed.fragment or parsed.port not in (None, 443)
                    or len(parts) != 2 or parts[0].lower() != "file"):
                raise ValueError("WorkDrive photos must use an approved HTTPS /file/<id> permalink without credentials or fragments.")
            provider, permalink = "zoho_workdrive", f"https://{hostname}/file/{parts[1]}"
            url = permalink
        elif provider == "cloudinary" or (parsed.hostname or "").endswith("res.cloudinary.com"):
            provider = "cloudinary"
            if not public_id and "/upload/" in parsed.path:
                tail = parsed.path.split("/upload/", 1)[1].split("?", 1)[0]
                parts = tail.split("/")
                if parts and parts[0].startswith("v") and parts[0][1:].isdigit():
                    parts = parts[1:]
                public_id = "/".join(parts).rsplit(".", 1)[0]
        else:
            legacy.append(url)
            continue
        supplied_media_id = str(item.get("id") or item.get("media_id") or "").strip()
        temporary_media_id = ":draft:" in supplied_media_id or ":new:" in supplied_media_id
        media_id = supplied_media_id if supplied_media_id and not temporary_media_id else hashlib.sha256(f"{provider}:{url}".encode()).hexdigest()[:32]
        structured.append({
            **item, "id": media_id, "url": url, "provider": provider, "type": media_type,
            "permalink": permalink, "public_id": public_id, "source": item.get("source") or "rk-web",
            "owner_system": item.get("owner_system") or "rk-web", "position": position,
            # An explicit false must survive a gallery save. The per-gallery
            # reconciliation below supplies the first image only when no
            # relationship was explicitly selected as primary.
            "is_primary": bool(item.get("is_primary") or item.get("is_main")),
            "is_hover": bool(item.get("is_hover", False)),
            "is_main": bool(item.get("is_primary") or item.get("is_main")),
        })
        legacy.append(url)
    if structured:
        galleries: dict[str, list[dict]] = {}
        for item in structured:
            galleries.setdefault(str(item.get("variant_id") or ""), []).append(item)
        for gallery in galleries.values():
            gallery.sort(key=lambda item: _integer(item.get("position"), 0))
            primary = next((item["id"] for item in gallery if item["is_primary"]), gallery[0]["id"])
            hover = next((item["id"] for item in gallery if item.get("is_hover")), None)
            for position, item in enumerate(gallery):
                item["position"] = position
                item["is_primary"] = item["is_main"] = item["id"] == primary
                item["is_hover"] = item["id"] == hover
    return structured, legacy


def _hydrate_created_variant_galleries(product: dict) -> dict:
    """Copy newly-created, variant-scoped relationships into variant galleries."""
    variants = [dict(item) for item in (product.get("variants") or []) if isinstance(item, dict)]
    media = [dict(item) for item in (product.get("catalogMedia") or []) if isinstance(item, dict)]
    if not variants or not any(item.get("variant_id") for item in media):
        return product
    for variant in variants:
        variant_id = str(variant.get("id") or "")
        gallery = sorted(
            (item for item in media if str(item.get("variant_id") or "") == variant_id),
            key=lambda item: _integer(item.get("position"), 0),
        )
        if not gallery:
            continue
        variant["images"] = [str(item.get("permalink") or item.get("url") or "") for item in gallery]
        variant["imageMeta"] = [
            {
                "id": item["id"],
                "permalink": item.get("permalink") or item.get("url"),
                "url": item.get("url") or item.get("permalink"),
                "alt_text": item.get("alt_text"),
                "position": position,
                "is_primary": bool(item.get("is_primary")),
                "is_hover": bool(item.get("is_hover")),
            }
            for position, item in enumerate(gallery)
        ]
    return {**product, "variants": variants}


def _variant_media_entries(variant):
    """Turn variant gallery URLs into the existing catalog media relation shape."""
    variant_id = str(variant.get("id") or "").strip()
    if not variant_id:
        return []
    raw = [{**item, "url": item.get("permalink") or item.get("url"), "variant_id": variant_id,
            "colour_slug": variant.get("colourSlug"), "colour": variant.get("colour")}
           for item in (variant.get("imageMeta") or []) if isinstance(item, dict)] or [{"url": url, "variant_id": variant_id,
            "colour_slug": variant.get("colourSlug"),
            "colour": variant.get("colour")}
           for url in variant.get("images") or [] if isinstance(url, str)]
    entries, _ = _normalize_catalog_media(raw)
    for entry in entries:
        supplied_id = str(entry.get("id") or "").strip()
        entry["id"] = supplied_id if re.fullmatch(r"[a-f0-9]{24,64}|[0-9a-f-]{36}", supplied_id, re.I) else hashlib.sha256(f"variant:{variant_id}:{supplied_id}".encode()).hexdigest()[:32]
        entry["variant_id"] = variant_id
        entry["colour_slug"] = str(variant.get("colourSlug") or "").strip()
        entry["colour"] = str(variant.get("colour") or "").strip()
    return entries


def _sync_variant_media_catalog(product, variants):
    existing = [item for item in product.get("catalogMedia") or []
                if isinstance(item, dict) and not item.get("variant_id")]
    variant_media = [entry for variant in variants for entry in _variant_media_entries(variant)]
    return existing + variant_media


def _replace_parent_catalog_media(product, parent_media):
    """Replace only unassigned product media while preserving colour galleries."""
    variant_media = [
        dict(item)
        for item in (product.get("catalogMedia") or [])
        if isinstance(item, dict) and item.get("variant_id")
    ]
    return [dict(item) for item in parent_media if isinstance(item, dict) and not item.get("variant_id")] + variant_media


def _media_relationship_id(item: dict) -> str:
    return str(item.get("media_id") or item.get("id") or "").strip()


def _remove_media_relationship(product: dict, media_id: str):
    """Remove one local relationship without touching its provider asset."""
    relationship_id = str(media_id or "").strip()
    catalog_media = [dict(item) for item in (product.get("catalogMedia") or []) if isinstance(item, dict)]
    target = next((item for item in catalog_media if _media_relationship_id(item) == relationship_id), None)
    variants = [dict(item) for item in (product.get("variants") or []) if isinstance(item, dict)]

    if target is None:
        # Older variant records may have stable imageMeta IDs but no mirrored
        # catalogMedia entry yet. Resolve only an exact ID owned by this product.
        for variant in variants:
            metadata = [dict(item) for item in (variant.get("imageMeta") or []) if isinstance(item, dict)]
            matched = next((item for item in metadata if _media_relationship_id(item) == relationship_id), None)
            if matched is not None:
                generated = _variant_media_entries({**variant, "imageMeta": [matched], "images": []})
                target = generated[0] if generated else {**matched, "variant_id": variant.get("id")}
                break
    if target is None:
        return None

    target_variant_id = str(target.get("variant_id") or "").strip()
    target_url = str(target.get("permalink") or target.get("url") or "").strip()
    updates: dict = {}
    if target_variant_id:
        selected_index = next((index for index, item in enumerate(variants) if str(item.get("id") or "") == target_variant_id), None)
        if selected_index is None:
            return None
        selected = dict(variants[selected_index])
        metadata = [dict(item) for item in (selected.get("imageMeta") or []) if isinstance(item, dict)]
        remove_index = None
        for index, item in enumerate(metadata):
            generated = _variant_media_entries({**selected, "imageMeta": [item], "images": []})
            generated_id = _media_relationship_id(generated[0]) if generated else ""
            if relationship_id in {_media_relationship_id(item), generated_id}:
                remove_index = index
                break
        if remove_index is None and target_url:
            remove_index = next((index for index, item in enumerate(metadata) if str(item.get("permalink") or item.get("url") or "").strip() == target_url), None)
        images = [str(item).strip() for item in (selected.get("images") or []) if isinstance(item, str) and str(item).strip()]
        if remove_index is None and target_url:
            remove_index = next((index for index, value in enumerate(images) if value == target_url), None)
        if remove_index is None:
            return None
        if remove_index < len(metadata):
            metadata.pop(remove_index)
        if remove_index < len(images):
            images.pop(remove_index)
        for position, item in enumerate(metadata):
            item["position"] = position
        selected["imageMeta"] = metadata
        selected["images"] = images
        variants[selected_index] = selected
        updates["variants"] = variants
        updates["catalogMedia"] = _sync_variant_media_catalog(product, variants)
    else:
        remaining_catalog = [item for item in catalog_media if _media_relationship_id(item) != relationship_id]
        if len(remaining_catalog) == len(catalog_media):
            return None
        updates["catalogMedia"] = remaining_catalog
        remaining_urls = {
            str(item.get("permalink") or item.get("url") or "").strip()
            for item in remaining_catalog
            if not item.get("variant_id")
        }
        parent_media = [str(item).strip() for item in (product.get("media") or []) if isinstance(item, str) and str(item).strip()]
        updates["media"] = [value for value in parent_media if value != target_url or value in remaining_urls]
    return updates


RESOURCE_PERMISSIONS = {
    "products": "products:manage",
    "inventory": "inventory:manage",
    "quotes": "quotes:manage",
    "orders": "orders:manage",
    "customers": "customers:manage",
}
RESOURCE_COLLECTIONS = {
    "products": "products",
    "inventory": "products",
    "quotes": "quotes",
    "orders": "orders",
    "customers": "users",
}
PRODUCT_STATUSES = {"draft", "active", "archived"}
ORDER_STATUSES = {"pending", "order_placed"}
QUOTE_STATUSES = {"draft", "sent", "accepted", "rejected", "converted"}


def _number(value: object, default: float = -1) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _integer(value: object, default: int = -1) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _json_value(value):
    return serialize_json_value(value)


def _document_view(document: dict, resource: str | None = None) -> dict:
    if resource == "inventory":
        return {
            "id": str(document.get("_id")),
            "name": _json_value(document.get("name")),
            "styleCode": _json_value(document.get("styleCode")),
            "style": _json_value(document.get("style")),
            "sku": _json_value(document.get("sku")),
            "stock": _json_value(document.get("stock")),
            "inventoryRevision": inventory_revision(document),
            "inventoryAllocationMode": document.get("inventoryAllocationMode"),
            "inventoryBuckets": configured_buckets(document),
            "availability": _json_value(document.get("availability")),
            "status": _json_value(document.get("status")),
        }
    if resource == "products":
        variants = []
        for variant in document.get("variants") or []:
            if not isinstance(variant, dict):
                continue
            images = variant.get("images") if isinstance(variant.get("images"), list) else []
            variants.append({
                "id": _json_value(variant.get("id")),
                "sku": _json_value(variant.get("sku")),
                "colour": _json_value(variant.get("colour")),
                "colorHex": variant.get("colorHex"),
                "colourRevision": variant.get("colourRevision", 0),
                "status": _json_value(variant.get("status")),
                "availabilityStatus": _json_value(variant.get("availabilityStatus")),
                "stock": _json_value(variant.get("stock")),
                "sizeInventory": _json_value(variant.get("sizeInventory") or []),
                # The listing only needs a lazy thumbnail. Full image arrays
                # are fetched by the Manage images action on demand.
                "images": [_json_value(images[0])] if images else [],
                "imageMeta": _json_value(variant.get("imageMeta") or []),
            })
        attributes = document.get("attributes") if isinstance(document.get("attributes"), dict) else {}
        media = document.get("media") if isinstance(document.get("media"), list) else []
        catalog_media = document.get("catalogMedia") if isinstance(document.get("catalogMedia"), list) else []
        editable_media = [str(item.get("permalink") or item.get("secure_url") or item.get("url") or "").strip() for item in sorted((item for item in catalog_media if isinstance(item, dict)), key=lambda item: _integer(item.get("position"), 0))]
        editable_media = [value for value in editable_media if value] or [str(value) for value in media if isinstance(value, str) and value]
        return {
            "id": str(document.get("_id")),
            "name": _json_value(document.get("name")),
            "styleCode": _json_value(document.get("styleCode")),
            "style": _json_value(document.get("style")),
            "productCode": _json_value(document.get("productCode") or document.get("sku")),
            "parentSku": _json_value(document.get("sku")),
            "sku": _json_value(document.get("sku")),
            "price": _json_value(document.get("price")),
            "currency": _json_value(document.get("currency") or "INR"),
            "stock": _json_value(document.get("stock")),
            "inventoryRevision": inventory_revision(document),
            "inventoryAllocationMode": document.get("inventoryAllocationMode"),
            "inventoryBuckets": configured_buckets(document),
            "status": _json_value(document.get("status")),
            "availability": _json_value(document.get("availability")),
            "aiTryonEnabled": bool(document.get("aiTryonEnabled", False)),
            "category": _json_value(document.get("category")),
            "shortDescription": _json_value(document.get("shortDescription")),
            "description": _json_value(document.get("description")),
            "sizeInventory": _json_value(document.get("sizeInventory") or []),
            "sizeInventoryConfigured": bool(document.get("sizeInventoryConfigured")),
            "sizeSystemEnabled": bool(document.get("sizeSystemEnabled")),
            "attributes": _json_value(attributes),
            "media": [_json_value(value) for value in editable_media[:12]],
            "catalogMedia": _json_value(catalog_media),
            "variants": variants,
            "createdAt": _json_value(document.get("createdAt")),
            "updatedAt": _json_value(document.get("updatedAt")),
        }
    hidden = {"passwordHash", "otpHash", "otpExpiresAt", "otpAttempts"}
    return {
        ("id" if key == "_id" else key): _json_value(value)
        for key, value in document.items()
        if key not in hidden
    }


def _permission_error(resource: str):
    permission = RESOURCE_PERMISSIONS.get(resource)
    if not permission:
        return jsonify({"error": "Unsupported staff resource."}), 404
    if permission not in effective_permissions(current_user()):
        return jsonify({"error": "You do not have permission to perform this action."}), 403
    return None


def _collection_permission_error(*required: str):
    permissions = set(effective_permissions(current_user()))
    if not permissions.intersection(required):
        return jsonify({"error": "You do not have permission to manage collections."}), 403
    return None


def _valid_id(value: str):
    return ObjectId(value) if ObjectId.is_valid(value) else None


def _requested_product_collections(db, payload: dict):
    raw_ids = payload.get("collectionIds")
    if raw_ids is None:
        legacy_id = str(payload.get("collectionId") or "").strip()
        raw_ids = [legacy_id] if legacy_id else []
    if not isinstance(raw_ids, list) or len(raw_ids) > 50:
        return None, (jsonify({"error": "Collections must be a list of valid collection IDs."}), 400)
    collection_ids = []
    for value in raw_ids:
        object_id = _valid_id(str(value or "").strip())
        if not object_id or object_id in collection_ids:
            if object_id in collection_ids:
                continue
            return None, (jsonify({"error": "Choose valid collections."}), 400)
        collection_ids.append(object_id)
    collections = list(db.collections.find({"_id": {"$in": collection_ids}})) if collection_ids else []
    if len(collections) != len(collection_ids):
        return None, (jsonify({"error": "Choose valid collections."}), 400)
    if any(collection.get("status") == "archived" or collection.get("isActive") is False for collection in collections):
        return None, (jsonify({"error": "Archived collections cannot receive new product assignments."}), 400)
    by_id = {collection["_id"]: collection for collection in collections}
    return [by_id[collection_id] for collection_id in collection_ids], None


def _set_product_collections(db, product_id: ObjectId, selected_collections: list[dict]) -> None:
    selected_ids = {collection["_id"] for collection in selected_collections}
    current = list(db.collections.find({"productRefs.productId": product_id}))
    current_ids = {collection["_id"] for collection in current}
    for collection in current:
        if collection["_id"] not in selected_ids:
            remove_product_reference(db, collection, product_id)
    for collection in selected_collections:
        if collection["_id"] not in current_ids:
            add_product_reference(db, collection, product_id)


def _customer_scope(user: dict) -> dict:
    if user.get("role") == "admin":
        return {"role": "customer"}
    return {"role": "customer", "assignedStaffId": user["_id"]}


def _customer_access(customer_id: ObjectId, user: dict) -> dict:
    return {"_id": customer_id, **_customer_scope(user)}


def _management_collection_payload(db, collection: dict) -> dict:
    detail = collection_view(db, collection)
    detail["heroSource"] = collection_hero(collection)
    detail["coverImageSource"] = collection_cover_source(collection)
    assigned_ids = {product["id"] for product in detail["products"]}
    all_products = list(db.products.find({}).sort("createdAt", -1).limit(200))
    available_products = [product_view(product) for product in all_products if str(product["_id"]) not in assigned_ids]
    managed_products = []
    for product in detail["products"]:
        product_id = ObjectId(product["id"])
        document = db.products.find_one({"_id": product_id})
        managed = _document_view(document, "products") if document else dict(product)
        managed["displayOrder"] = product.get("displayOrder")
        managed["collectionIds"] = product_collection_ids(db, product_id)
        managed_products.append(managed)
    detail["products"] = managed_products
    return {
        "collection": detail,
        "availableProducts": available_products,
        "allCollections": [collection_view(db, item, include_products=False) for item in managed_collections(db)],
        "permissions": effective_permissions(current_user()),
    }


@staff_bp.get("/collections")
@requireStaff
def list_collections():
    denied = _collection_permission_error("products:manage", "inventory:manage")
    if denied:
        return denied
    db = database()
    return jsonify({
        "collections": [collection_view(db, collection, include_products=False) for collection in managed_collections(db)],
        "permissions": effective_permissions(current_user()),
    }), 200


@staff_bp.post("/collections")
@requireStaff
def create_collection():
    denied = _collection_permission_error("products:manage")
    if denied:
        return denied
    payload = request.get_json(silent=True) or {}
    name = str(payload.get("name") or "").strip()
    slug = _collection_slug(payload.get("slug") or name)
    description = str(payload.get("description") or "").strip()
    status = str(payload.get("status") or "draft").strip().lower()
    if not name:
        return jsonify({"error": "Collection name is required."}), 400
    if not slug:
        return jsonify({"error": "Enter a valid collection slug."}), 400
    if status not in {"collection", "draft", "active"}:
        return jsonify({"error": "Choose a valid collection status."}), 400
    hero_payload = payload.get("hero")
    if not isinstance(hero_payload, dict):
        return jsonify({"error": "Hero configuration must be an object."}), 400
    hero, hero_error = _validated_collection_hero(hero_payload)
    if hero_error:
        return jsonify({"error": hero_error}), 400
    db = database()
    if db.collections.find_one({"slug": slug}):
        return jsonify({"error": "A collection with this slug already exists."}), 409
    now = datetime.now(timezone.utc)
    document = {
        "name": name, "slug": slug, "description": description, "status": status,
        "isActive": status != "draft", "hero": hero, "heroImage": hero["image"] or hero["poster"],
        "productRefs": [], "createdAt": now, "updatedAt": now, "createdBy": current_user()["_id"], "updatedBy": current_user()["_id"],
    }
    result = db.collections.insert_one(document)
    document["_id"] = result.inserted_id
    return jsonify(_management_collection_payload(db, db.collections.find_one({"_id": result.inserted_id}) or document)), 201


@staff_bp.post("/collections/image-preview")
@requireStaff
def preview_collection_image():
    denied = _collection_permission_error("products:manage")
    if denied:
        return denied
    source = str((request.get_json(silent=True) or {}).get("url") or "").strip()
    if not is_supported_permalink(source):
        return jsonify({"error": "Choose an approved WorkDrive file/share link."}), 400
    try:
        downloaded = download_file(source, database(), prefer_preview=request.args.get("original") != "1")
    except WorkDriveFileNotFound:
        return jsonify({"error": "The WorkDrive image was not found."}), 404
    except WorkDriveUnavailable as error:
        return jsonify({"error": "The WorkDrive image is unavailable.", "category": error.category}), 503
    response = Response(downloaded.response.content, status=200, content_type=downloaded.response.headers.get("Content-Type", "application/octet-stream"))
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@staff_bp.get("/collections/<slug>")
@requireStaff
def get_collection(slug: str):
    denied = _collection_permission_error("products:manage", "inventory:manage")
    if denied:
        return denied
    db = database()
    collection = collection_document(db, slug)
    if not collection:
        return jsonify({"error": "Collection not found."}), 404
    return jsonify(_management_collection_payload(db, collection)), 200


@staff_bp.patch("/collections/<slug>")
@requireStaff
def update_collection(slug: str):
    denied = _collection_permission_error("products:manage")
    if denied:
        return denied
    db = database()
    ensure_catalog_seed(db)
    collection = collection_document(db, slug)
    if not collection:
        return jsonify({"error": "Collection not found."}), 404
    payload = request.get_json(silent=True) or {}
    updates = {"updatedAt": datetime.now(timezone.utc), "updatedBy": current_user()["_id"]}
    if "name" in payload:
        name = str(payload.get("name") or "").strip()
        if not name:
            return jsonify({"error": "Collection name is required."}), 400
        updates["name"] = name
    if "status" in payload:
        status = str(payload.get("status") or "").strip().lower()
        if status not in {"collection", "draft", "active", "archived"}:
            return jsonify({"error": "Choose a valid collection status."}), 400
        updates["status"] = status
    if "collectionType" in payload:
        collection_type = str(payload.get("collectionType") or "standard").strip().lower()
        if collection_type not in {"standard", "runway"}:
            return jsonify({"error": "Collection type must be standard or runway."}), 400
        updates["collectionType"] = collection_type
    if "taxInclusive" in payload:
        updates["taxInclusive"] = bool(payload.get("taxInclusive"))
    for key in ("description", "heroImage", "coverImage"):
        if key in payload:
            value = str(payload.get(key) or "").strip()
            if key in {"heroImage", "coverImage"} and value and not _valid_collection_media_url(value):
                return jsonify({"error": f"{key} must be an HTTPS API/public image URL, a local API path, or an approved WorkDrive file/share link."}), 400
            updates[key] = value
    if "hero" in payload:
        hero_payload = payload.get("hero")
        if not isinstance(hero_payload, dict):
            return jsonify({"error": "Hero configuration must be an object."}), 400
        hero, hero_error = _validated_collection_hero(hero_payload, collection)
        if hero_error:
            return jsonify({"error": hero_error}), 400
        updates["hero"] = hero
    for key in ("season", "designerNote", "collectionNumber", "location", "campaignInformation"):
        if key in payload:
            updates[key] = str(payload.get(key) or "").strip()
    if "year" in payload:
        year = _integer(payload.get("year"), 0) if payload.get("year") not in (None, "") else None
        if year is not None and (year < 1900 or year > 2200):
            return jsonify({"error": "Enter a valid four-digit collection year."}), 400
        updates["year"] = year
    if "expectedUpdatedAt" in payload and payload["expectedUpdatedAt"] != _json_value(collection.get("updatedAt")):
        return jsonify({"error": "Collection changed since it was loaded. Reload before saving."}), 409
    selector = {"_id": collection["_id"], "updatedAt": collection.get("updatedAt")}
    result = db.collections.update_one(selector, {"$set": updates})
    if result.matched_count != 1:
        exists = db.collections.find_one({"_id": collection["_id"]}, {"_id": 1})
        return jsonify({"error": "Collection changed during save. Reload before saving." if exists else "Collection not found."}), 409 if exists else 404
    updated_collection = db.collections.find_one({"_id": collection["_id"]})
    if not updated_collection:
        return jsonify({"error": "Collection not found after save."}), 404
    if any(updated_collection.get(key) != value for key, value in updates.items() if key != "updatedAt"):
        return jsonify({"error": "Collection update did not persist. Reload before saving."}), 409
    response = _management_collection_payload(db, updated_collection)
    persisted = db.collections.find_one({"_id": collection["_id"]})
    if not persisted or ("name" in updates and persisted.get("name") != updates["name"]):
        return jsonify({"error": "Collection name changed during read-back. Reload before saving."}), 409
    return jsonify(response), 200


@staff_bp.post("/collections/<slug>/archive")
@requireStaff
def archive_collection(slug: str):
    denied = _collection_permission_error("products:manage")
    if denied:
        return denied
    db = database()
    collection = collection_document(db, slug)
    if not collection:
        return jsonify({"error": "Collection not found."}), 404
    if collection.get("status") == "archived":
        return jsonify(_management_collection_payload(db, collection)), 200
    previous_status = str(collection.get("status") or "collection").strip().lower()
    now = datetime.now(timezone.utc)
    db.collections.update_one(
        {"_id": collection["_id"]},
        {"$set": {"status": "archived", "isActive": False, "statusBeforeArchive": previous_status, "updatedAt": now, "updatedBy": current_user()["_id"]}},
    )
    updated = db.collections.find_one({"_id": collection["_id"]})
    return jsonify(_management_collection_payload(db, updated)), 200


@staff_bp.post("/collections/<slug>/restore")
@requireStaff
def restore_collection(slug: str):
    denied = _collection_permission_error("products:manage")
    if denied:
        return denied
    db = database()
    collection = collection_document(db, slug)
    if not collection:
        return jsonify({"error": "Collection not found."}), 404
    if collection.get("status") != "archived":
        return jsonify(_management_collection_payload(db, collection)), 200
    restored_status = str(collection.get("statusBeforeArchive") or "collection").strip().lower()
    if restored_status not in {"collection", "draft", "active"}:
        restored_status = "collection"
    now = datetime.now(timezone.utc)
    db.collections.update_one(
        {"_id": collection["_id"]},
        {"$set": {"status": restored_status, "isActive": True, "updatedAt": now, "updatedBy": current_user()["_id"]}, "$unset": {"statusBeforeArchive": ""}},
    )
    updated = db.collections.find_one({"_id": collection["_id"]})
    return jsonify(_management_collection_payload(db, updated)), 200


@staff_bp.delete("/collections/<slug>")
@requireStaff
def delete_archived_collection(slug: str):
    denied = _collection_permission_error("products:manage")
    if denied:
        return denied
    db = database()
    collection = collection_document(db, slug)
    if not collection:
        return jsonify({"error": "Collection not found."}), 404
    if collection.get("status") != "archived":
        return jsonify({"error": "Only archived collections can be deleted. Archive the collection first."}), 409
    # Product documents and provider media are independent records. Removing
    # this collection document removes only its membership relationship.
    removed = db.collections.delete_one({"_id": collection["_id"]})
    if not removed.deleted_count:
        return jsonify({"error": "The archived collection could not be deleted."}), 409
    return jsonify({"deleted": True, "slug": slug}), 200


@staff_bp.post("/collections/<slug>/products")
@requireStaff
def assign_collection_product(slug: str):
    denied = _collection_permission_error("products:manage")
    if denied:
        return denied
    db = database()
    ensure_catalog_seed(db)
    collection = collection_document(db, slug)
    product_id = _valid_id(str((request.get_json(silent=True) or {}).get("productId") or ""))
    if not collection:
        return jsonify({"error": "Collection not found."}), 404
    if collection.get("status") == "archived" or collection.get("isActive") is False:
        return jsonify({"error": "Archived collections cannot receive new product assignments."}), 409
    product = db.products.find_one({"_id": product_id}) if product_id else None
    if not product_id or not product:
        return jsonify({"error": "Product not found."}), 404
    add_product_reference(db, collection, product_id)
    sync_product_variants(db, product_id, force=True)
    return jsonify(_management_collection_payload(db, db.collections.find_one({"_id": collection["_id"]}))), 200


@staff_bp.delete("/collections/<slug>/products/<product_id>")
@requireStaff
def unassign_collection_product(slug: str, product_id: str):
    denied = _collection_permission_error("products:manage")
    if denied:
        return denied
    db = database()
    collection = collection_document(db, slug)
    object_id = _valid_id(product_id)
    if not collection:
        return jsonify({"error": "Collection not found."}), 404
    if not object_id:
        return jsonify({"error": "Invalid product id."}), 400
    remove_product_reference(db, collection, object_id)
    product = db.products.find_one({"_id": object_id})
    return jsonify(_management_collection_payload(db, db.collections.find_one({"_id": collection["_id"]}))), 200


@staff_bp.patch("/collections/<slug>/products/<product_id>")
@requireStaff
def reorder_collection_product(slug: str, product_id: str):
    denied = _collection_permission_error("products:manage")
    if denied:
        return denied
    db = database()
    collection = collection_document(db, slug)
    object_id = _valid_id(product_id)
    display_order = _integer((request.get_json(silent=True) or {}).get("displayOrder"), -1)
    if not collection:
        return jsonify({"error": "Collection not found."}), 404
    if not object_id or display_order < 0:
        return jsonify({"error": "A valid product and non-negative display order are required."}), 400
    if not update_product_order(db, collection, object_id, display_order):
        return jsonify({"error": "Product is not assigned to this collection."}), 404
    product = db.products.find_one({"_id": object_id})
    return jsonify(_management_collection_payload(db, db.collections.find_one({"_id": collection["_id"]}))), 200


@staff_bp.get("/dashboard")
@requireStaff
def dashboard():
    user = current_user()
    permissions = effective_permissions(user)
    db = database()
    counts = {}
    if "products:manage" in permissions:
        counts["products"] = db.products.count_documents({})
    if "inventory:manage" in permissions:
        counts["lowStock"] = db.products.count_documents({"stock": {"$lte": 5}})
    if "quotes:manage" in permissions:
        counts["quotes"] = db.quotes.count_documents({"status": {"$ne": "converted"}})
    if "orders:manage" in permissions:
        fulfillment_counts = {
            status: db.orders.count_documents({"fulfillment.status": status})
            for status in ("order_placed", "confirmed", "processing", "packed", "shipped", "out_for_delivery", "delivered", "return_requested", "returned", "refunded")
        }
        fulfillment_counts["returns"] = sum(fulfillment_counts.get(status, 0) for status in RETURN_FULFILLMENT_STATUSES)
        counts["orders"] = sum(fulfillment_counts.get(status, 0) for status in ("order_placed", "confirmed", "processing", "packed", "shipped", "out_for_delivery"))
        counts["fulfillment"] = fulfillment_counts
    if "customers:manage" in permissions:
        counts["customers"] = db.users.count_documents(_customer_scope(user))
    return jsonify({"dashboard": "staff", "permissions": permissions, "counts": counts}), 200


@staff_bp.get("/resources/<resource>")
@requireStaff
def list_resources(resource: str):
    denied = _permission_error(resource)
    if denied:
        return denied
    db = database()
    query = _customer_scope(current_user()) if resource == "customers" else {}
    # Archived products are the persisted form of a dashboard deletion. They
    # remain available for historical references, but must not repopulate the
    # active Products or Inventory workspaces after a reload.
    if resource in {"products", "inventory"}:
        query["status"] = {"$ne": "archived"}
    search = str(request.args.get("q") or "").strip()
    if search:
        escaped = re.escape(search[:80])
        fields = ["displayName", "email", "username"] if resource == "customers" else ["name", "styleCode", "style", "sku", "variants.sku", "variants.colour", "orderNumber", "quoteNumber", "customerName", "email"]
        query = {**query, "$or": [{field: {"$regex": escaped, "$options": "i"}} for field in fields]}
    page = max(1, _integer(request.args.get("page"), 1))
    page_size = min(100, max(1, _integer(request.args.get("limit"), 100)))
    if resource == "inventory":
        projection = {"_id": 1, "name": 1, "sku": 1, "stock": 1, "availability": 1, "status": 1, "createdAt": 1}
    elif resource == "products":
        projection = {
            "_id": 1, "name": 1, "styleCode": 1, "style": 1, "sku": 1, "price": 1, "stock": 1, "status": 1, "availability": 1,
            "category": 1, "description": 1, "sizeInventory": 1, "sizeInventoryConfigured": 1,
            "sizeSystemEnabled": 1, "attributes.sizes": 1, "attributes.colors": 1, "attributes.color": 1,
            "media": {"$slice": 1}, "variants.id": 1, "variants.sku": 1, "variants.colour": 1,
            "variants.status": 1, "variants.availabilityStatus": 1, "variants.stock": 1,
            "variants.sizeInventory": 1, "variants.images": {"$slice": 1}, "createdAt": 1,
        }
    else:
        projection = {"passwordHash": 0, "otpHash": 0, "otpExpiresAt": 0, "otpAttempts": 0}
    collection = db[RESOURCE_COLLECTIONS[resource]]
    total = collection.count_documents(query)
    documents = list(collection.find(query, projection).sort("createdAt", -1).skip((page - 1) * page_size).limit(page_size))
    if resource in {"products", "inventory"} and documents:
        product_ids = [document["_id"] for document in documents]
        collection_names: dict[ObjectId, list[str]] = {product_id: [] for product_id in product_ids}
        collection_ids: dict[ObjectId, list[str]] = {product_id: [] for product_id in product_ids}
        for collection in db.collections.find({"productRefs.productId": {"$in": product_ids}}, {"name": 1, "productRefs": 1}):
            name = str(collection.get("name") or "").strip()
            if not name:
                continue
            for reference in collection.get("productRefs") or []:
                if isinstance(reference, dict) and reference.get("productId") in collection_names:
                    collection_names[reference["productId"]].append(name)
                    collection_ids[reference["productId"]].append(str(collection["_id"]))
        viewed = []
        for document in documents:
            names = sorted(set(collection_names.get(document["_id"], [])), key=str.casefold)
            item = _document_view(document, resource)
            item["collectionIds"] = collection_ids.get(document["_id"], [])
            item["collections"] = names
            item["collection"] = ", ".join(names)
            viewed.append(item)
        return jsonify({"items": viewed, "page": page, "pageSize": page_size, "total": total, "hasMore": page * page_size < total}), 200
    return jsonify({"items": [_document_view(document, resource) for document in documents], "page": page, "pageSize": page_size, "total": total, "hasMore": page * page_size < total}), 200


@staff_bp.post("/resources/<resource>")
@requireStaff
def create_resource(resource: str):
    denied = _permission_error(resource)
    if denied:
        return denied
    payload = request.get_json(silent=True) or {}
    db = database()
    actor = current_user()
    now = datetime.now(timezone.utc)
    common = {"createdAt": now, "updatedAt": now, "createdBy": actor["_id"], "updatedBy": actor["_id"]}

    if resource == "products":
        requested_collections, collection_error = _requested_product_collections(db, payload)
        if collection_error:
            return collection_error
        name = str(payload.get("name") or "").strip()
        sku = str(payload.get("sku") or "").strip().upper()
        price = _number(payload.get("price"))
        stock = _integer(payload.get("stock"), 0)
        status = str(payload.get("status") or "draft").lower()
        # Selling state is explicit. A zero opening quantity must not silently
        # create an INACTIVE/SOLD OUT colour variant.
        availability = str(payload.get("availability") or "in_stock").lower()
        if not name or not sku or price < 0 or stock < 0 or status not in PRODUCT_STATUSES:
            return jsonify({"error": "Product name, unique SKU, non-negative price and stock, and a valid status are required."}), 400
        if availability not in PRODUCT_AVAILABILITY:
            return jsonify({"error": "Choose In Stock, Custom Order, or Sold Out availability."}), 400
        raw_size_inventory = payload.get("sizeInventory")
        try:
            size_inventory = normalise_size_inventory(raw_size_inventory) if raw_size_inventory is not None else []
        except ValueError as error:
            return jsonify({"error": str(error)}), 400
        size_enabled = bool(payload.get("sizeInventoryConfigured")) or bool(payload.get("sizeSystemEnabled")) or bool(size_inventory)
        if size_enabled and not size_inventory:
            size_inventory = default_size_inventory()
        allocated_stock = total_size_stock({"sizeInventory": size_inventory, "sizeInventoryConfigured": True}) if size_enabled else 0
        if size_enabled:
            # Configured stock is derived from the size quantities. The old
            # product-level stock is only used by legacy products.
            if "stock" in payload and stock != allocated_stock:
                return jsonify({"error": "For size-managed products, total stock must equal the size allocation."}), 400
            total_stock = allocated_stock
            unallocated_stock = 0
        else:
            total_stock = stock
            unallocated_stock = stock
        existing_sku_product = db.products.find_one({"sku": sku}, {"_id": 1, "name": 1, "sku": 1, "attributes.colors": 1, "variants.id": 1, "variants.colour": 1})
        if existing_sku_product:
            existing_colours = [normalise_colour(item.get("colour")) for item in existing_sku_product.get("variants", []) if isinstance(item, dict)]
            if not existing_colours:
                attributes = existing_sku_product.get("attributes") if isinstance(existing_sku_product.get("attributes"), dict) else {}
                existing_colours = [normalise_colour(item) for item in attributes.get("colors", []) if normalise_colour(item)]
            requested_colours = payload.get("attributes", {}).get("colors", []) if isinstance(payload.get("attributes"), dict) else []
            new_colours = [normalise_colour(item) for item in requested_colours if normalise_colour(item) and normalise_colour(item) not in existing_colours]
            return jsonify({"error": "That SKU already exists.", "code": "SKU_COLOUR_CONFLICT", "existingProduct": {"id": str(existing_sku_product["_id"]), "name": existing_sku_product.get("name"), "sku": existing_sku_product.get("sku")}, "existingColours": existing_colours, "newColours": new_colours}), 409
        raw_media = payload.get("media") if isinstance(payload.get("media"), list) else []
        try:
            catalog_media, media = _normalize_catalog_media(raw_media)
        except ValueError as error:
            return jsonify({"error": str(error)}), 400
        attributes = payload.get("attributes") if isinstance(payload.get("attributes"), dict) else {}
        colour_options = payload.get("colourOptions", [])
        if not isinstance(colour_options, list) or len(colour_options) > 100:
            return jsonify(error="Invalid product colour options."), 400
        import re
        for option in colour_options:
            if not isinstance(option, dict) or normalise_colour(option.get("colour")) not in [normalise_colour(c) for c in attributes.get("colors", [])] or not re.fullmatch(r"#[0-9a-fA-F]{6}", str(option.get("colorHex") or "")):
                return jsonify(error="Invalid product colour HEX."), 400
        tax_inclusive = bool(payload.get("taxInclusive") or payload.get("mrpIncludesGst"))
        document = {**common, "name": name, "styleCode": str(payload.get("styleCode") or "").strip().upper(), "style": str(payload.get("style") or "").strip(), "sku": sku, "price": price, "taxInclusive": tax_inclusive, "mrpIncludesGst": tax_inclusive, "stock": total_stock, "unallocatedStock": unallocated_stock, "sizeInventoryConfigured": size_enabled, "sizeSystemEnabled": size_enabled, "sizeInventory": size_inventory, "status": status, "availability": availability, "currency": "INR", "category": str(payload.get("category") or "").strip(), "shortDescription": str(payload.get("shortDescription") or "").strip(), "description": str(payload.get("description") or "").strip(), "media": media[:12], "catalogMedia": catalog_media[:12], "attributes": attributes, "aiTryonEnabled": bool(payload.get("aiTryonEnabled", False)), "isActive": status != "archived"}
        if isinstance(payload.get("customSizeConfig"), dict):
            document["customSizeConfig"] = payload["customSizeConfig"]
        collection = db.products
    elif resource == "orders":
        customer_name = str(payload.get("customerName") or "").strip()
        email = str(payload.get("email") or "").strip().lower()
        total = _number(payload.get("total"))
        status = str(payload.get("status") or "order_placed").lower()
        if not customer_name or "@" not in email or total < 0 or status not in ORDER_STATUSES:
            return jsonify({"error": "Customer name, valid email, non-negative total, and a valid status are required."}), 400
        order_number = str(payload.get("orderNumber") or "").strip().upper() or f"RK-{now:%Y%m%d}-{secrets.token_hex(2).upper()}"
        if db.orders.find_one({"orderNumber": order_number}):
            return jsonify({"error": "That order number already exists."}), 409
        document = {
            **common,
            "orderNumber": order_number,
            "customerName": customer_name,
            "email": email,
            "total": total,
            "currency": "INR",
            "status": "order_placed",
            "paymentStatus": "pending",
            "payment": {"status": "pending", "gateway": "manual"},
            "fulfillmentStatus": "order_placed",
            "fulfillment": {"status": "order_placed", "courier": "", "trackingNumber": "", "trackingUrl": "", "shippedAt": None, "deliveredAt": None},
            "timeline": [timeline_event("order_placed", now, actor_view("staff", actor), "Order created by the RK team.")],
            "items": payload.get("items") if isinstance(payload.get("items"), list) else [],
        }
        collection = db.orders
    elif resource == "quotes":
        customer_name = str(payload.get("customerName") or "").strip()
        email = str(payload.get("email") or "").strip().lower()
        total = _number(payload.get("total"))
        status = str(payload.get("status") or "draft").lower()
        if not customer_name or "@" not in email or total < 0 or status not in QUOTE_STATUSES - {"converted"}:
            return jsonify({"error": "Customer name, valid email, non-negative total, and a valid quote status are required."}), 400
        quote_number = str(payload.get("quoteNumber") or "").strip().upper() or f"Q-{now:%Y%m%d}-{secrets.token_hex(2).upper()}"
        if db.quotes.find_one({"quoteNumber": quote_number}):
            return jsonify({"error": "That quote number already exists."}), 409
        document = {**common, "quoteNumber": quote_number, "customerName": customer_name, "email": email, "total": total, "currency": "INR", "status": status, "items": payload.get("items") if isinstance(payload.get("items"), list) else [], "notes": str(payload.get("notes") or "").strip()}
        collection = db.quotes
    elif resource == "customers":
        display_name = str(payload.get("displayName") or payload.get("fullName") or "").strip()
        email = str(payload.get("email") or "").strip().lower()
        phone = str(payload.get("phone") or "").strip()
        if not display_name or "@" not in email or not re.fullmatch(r"\+?[0-9\s().-]{7,20}", phone):
            return jsonify({"error": "Customer name, valid email, and phone number are required."}), 400
        if db.users.find_one({"email": email}):
            return jsonify({"error": "That email is already registered."}), 409
        first_name, _, last_name = display_name.partition(" ")
        assigned_staff_id = actor["_id"] if actor.get("role") == "staff" else None
        document = {**common, "displayName": display_name, "firstName": first_name, "lastName": last_name, "email": email, "phone": phone, "role": "customer", "isActive": True, "emailVerified": False, "invitePending": True, "assignedStaffId": assigned_staff_id}
        collection = db.users
    else:
        return jsonify({"error": "Inventory records are adjusted from an existing product."}), 400

    result = collection.insert_one(document)
    document["_id"] = result.inserted_id
    if resource == "products":
        _set_product_collections(db, document["_id"], requested_collections)
        document = sync_product_variants(db, document) or document
        for variant in document.get("variants", []):
            label = next((c for c in attributes.get("colors", []) if normalise_colour(c) == normalise_colour(variant.get("colour"))), variant.get("colour"))
            variant["colour"] = label
            option = next((c for c in colour_options if normalise_colour(c["colour"]) == normalise_colour(label)), None)
            if option:
                variant["colorHex"] = option["colorHex"].upper()
        db.products.update_one({"_id": document["_id"]}, {"$set": {"variants": document["variants"]}})
        hydrated = _hydrate_created_variant_galleries(document)
        if hydrated.get("variants") != document.get("variants"):
            db.products.update_one({"_id": document["_id"]}, {"$set": {"variants": hydrated["variants"], "updatedAt": now}})
            document = hydrated
    item = _document_view(document, "products" if resource == "products" else resource)
    if resource == "products":
        names = [str(collection.get("name") or "").strip() for collection in requested_collections]
        item.update({"collectionIds": [str(collection["_id"]) for collection in requested_collections], "collections": names, "collection": ", ".join(names)})
    return jsonify({"item": item}), 201


@staff_bp.patch("/resources/<resource>/<resource_id>")
@requireStaff
def update_resource(resource: str, resource_id: str):
    denied = _permission_error(resource)
    if denied:
        return denied
    object_id = _valid_id(resource_id)
    if not object_id:
        return jsonify({"error": "Invalid resource id."}), 400
    payload = request.get_json(silent=True) or {}
    db = database()
    actor = current_user()
    now = datetime.now(timezone.utc)
    collection = db[RESOURCE_COLLECTIONS[resource]]
    query = _customer_access(object_id, actor) if resource == "customers" else {"_id": object_id}
    current = collection.find_one(query)
    if not current:
        return jsonify({"error": "Resource not found."}), 404
    updates = {"updatedAt": now, "updatedBy": actor["_id"]}

    if resource == "products":
        if current.get('inventoryAllocationMode') and any(k in payload for k in ('stock','sizeInventory','sizeInventoryConfigured','sizeSystemEnabled')):
            return jsonify(error='Use the audited size allocation editor for this product.'),400
        requested_collections = None
        previous_collection_ids = set()
        if "collectionIds" in payload or "collectionId" in payload:
            requested_collections, collection_error = _requested_product_collections(db, payload)
            if collection_error:
                return collection_error
            previous_collection_ids = {collection["_id"] for collection in db.collections.find({"productRefs.productId": object_id})}
        for key in ("name", "shortDescription", "description"):
            if key in payload:
                updates[key] = str(payload.get(key) or "").strip()
        if "styleCode" in payload:
            updates["styleCode"] = str(payload.get("styleCode") or "").strip().upper()
        if "style" in payload:
            updates["style"] = str(payload.get("style") or "").strip()
        if "sku" in payload:
            sku = str(payload.get("sku") or "").strip().upper()
            if sku and db.products.find_one({"sku": sku, "_id": {"$ne": object_id}}):
                return jsonify({"error": "That SKU already exists."}), 409
            updates["sku"] = sku
        if "price" in payload:
            raw_price = payload.get("price")
            price = None if raw_price is None or str(raw_price).strip() == "" else _number(raw_price)
            if price is not None and price < 0:
                return jsonify({"error": "Price cannot be negative."}), 400
            updates["price"] = price
        if "taxInclusive" in payload or "mrpIncludesGst" in payload:
            raw_tax_inclusive = payload.get("taxInclusive") if "taxInclusive" in payload else payload.get("mrpIncludesGst")
            tax_inclusive = bool(raw_tax_inclusive)
            updates.update({"taxInclusive": tax_inclusive, "mrpIncludesGst": tax_inclusive})
        if "status" in payload:
            status = str(payload.get("status") or "").lower()
            if status not in PRODUCT_STATUSES:
                return jsonify({"error": "Invalid product status."}), 400
            updates.update({"status": status, "isActive": status != "archived"})
        if "availability" in payload:
            availability = str(payload.get("availability") or "").lower()
            if availability not in PRODUCT_AVAILABILITY:
                return jsonify({"error": "Choose In Stock, Custom Order, or Sold Out availability."}), 400
            updates["availability"] = availability
        if "aiTryonEnabled" in payload:
            updates["aiTryonEnabled"] = bool(payload.get("aiTryonEnabled"))
        stock_changed = False
        size_inventory_changed = False
        before_stock = _integer(current.get("stock"), 0)
        after_stock = before_stock
        current_configured = has_size_system(current)
        current_size_inventory = normalise_size_inventory(current.get("sizeInventory"))
        size_inventory = current_size_inventory
        configured = current_configured

        if "sizeInventoryConfigured" in payload:
            configured = bool(payload.get("sizeInventoryConfigured"))
        elif "sizeSystemEnabled" in payload:
            configured = bool(payload.get("sizeSystemEnabled"))
        elif "sizeInventory" in payload:
            configured = bool(payload.get("sizeInventory"))

        if any(key in payload for key in ("sizeInventory", "sizeInventoryConfigured", "sizeSystemEnabled")):
            try:
                size_inventory = normalise_size_inventory(payload.get("sizeInventory")) if configured else []
            except ValueError as error:
                return jsonify({"error": str(error)}), 400
            if configured and not size_inventory:
                size_inventory = default_size_inventory()
            allocated = total_size_stock({"sizeInventory": size_inventory, "sizeInventoryConfigured": configured}) if configured else 0
            if configured and not current_configured and before_stock > 0 and allocated != before_stock:
                return jsonify({"error": f"Allocate all {before_stock} legacy units before saving size inventory."}), 400
            size_inventory_changed = size_inventory != current_size_inventory or configured != current_configured
            updates.update({
                "sizeInventory": size_inventory,
                "sizeInventoryConfigured": configured,
                "sizeSystemEnabled": configured,
                "unallocatedStock": 0 if configured else before_stock,
                "stock": allocated if configured else before_stock,
            })
            after_stock = allocated if configured else before_stock
            stock_changed = after_stock != before_stock

        if "stock" in payload:
            raw_stock = payload.get("stock")
            requested_stock = before_stock if raw_stock is None or str(raw_stock).strip() == "" else _integer(raw_stock)
            if requested_stock < 0:
                return jsonify({"error": "Stock cannot be negative."}), 400
            if configured:
                allocated = total_size_stock({"sizeInventory": size_inventory, "sizeInventoryConfigured": True})
                if requested_stock != allocated:
                    return jsonify({"error": "For size-managed products, total stock is derived from the size allocation."}), 400
                after_stock = allocated
                updates["unallocatedStock"] = 0
            else:
                after_stock = requested_stock
                updates["unallocatedStock"] = after_stock
            updates["stock"] = after_stock
            stock_changed = stock_changed or after_stock != before_stock

        availability_changed = "availability" in updates and updates["availability"] != current.get("availability")
        # Changing a merchandising state must not erase valid stock. A
        # product can be marked sold out/custom order temporarily and later
        # returned to stock without losing its legacy or size allocation.
        reason = str(payload.get("reason") or payload.get("changeReason") or "").strip()[:240]
        if stock_changed and not reason:
            return jsonify({"error": "Enter a reason for changing inventory quantities."}), 400
        if stock_changed or size_inventory_changed:
            db.inventory_adjustments.insert_one({
                "productId": object_id,
                "before": before_stock,
                "after": after_stock,
                "adjustment": after_stock - before_stock,
                "beforeAvailability": current.get("availability"),
                "afterAvailability": updates.get("availability", current.get("availability")),
                "beforeSizeInventory": current_size_inventory,
                "afterSizeInventory": size_inventory,
                "reason": reason or "Product size options updated.",
                "changeType": "size_inventory" if size_inventory_changed else "availability_and_stock" if availability_changed else "stock",
                "createdAt": now,
                "createdBy": actor["_id"],
            })
        if "category" in payload:
            updates["category"] = str(payload.get("category") or "").strip()
        if "media" in payload:
            media = payload.get("media")
            if not isinstance(media, list) or len(media) > 12 or any(not isinstance(item, (str, dict)) for item in media):
                return jsonify({"error": "Product media must contain up to 12 valid URLs or media records."}), 400
            try:
                catalog_media, legacy_media = _normalize_catalog_media(media)
            except ValueError as error:
                return jsonify({"error": str(error)}), 400
            # This resource endpoint manages only the parent/product gallery.
            # Colour galleries have their own variant endpoint and must survive
            # ordinary product edits and guarded parent-media cleanup.
            updates["media"] = legacy_media[:12]
            updates["catalogMedia"] = _replace_parent_catalog_media(current, catalog_media[:12])
        if "attributes" in payload:
            if not isinstance(payload.get("attributes"), dict):
                return jsonify({"error": "Product attributes must be an object."}), 400
            updates["attributes"] = payload["attributes"]
        if "customSizeConfig" in payload:
            if payload["customSizeConfig"] is not None and not isinstance(payload["customSizeConfig"], dict):
                return jsonify({"error": "Custom size configuration must be an object."}), 400
            updates["customSizeConfig"] = payload["customSizeConfig"] or {}
    elif resource == "inventory":
        if current.get('inventoryAllocationMode'):
            return jsonify(error='Use the audited size allocation editor for this product.'),400
        if has_size_system(current):
            return jsonify({"error": "This product uses size inventory. Update the XS–XL quantities from the product editor."}), 400
        before = _integer(current.get("stock"), 0)
        if "adjustment" in payload and _integer(payload.get("adjustment"), 0) == 0:
            return jsonify({"error": "A non-zero inventory adjustment is required."}), 400
        after = _integer(payload.get("stock")) if "stock" in payload else before + _integer(payload.get("adjustment"), 0)
        if after < 0:
            return jsonify(error="Stock cannot be negative."),400
        reason = str(payload.get("reason") or "").strip()[:240]
        if not reason:
            return jsonify({"error": "Enter a reason for the inventory change."}), 400
        updates["stock"] = after
        db.inventory_adjustments.insert_one({"productId": object_id, "before": before, "after": after, "adjustment": after - before, "reason": reason, "createdAt": now, "createdBy": actor["_id"]})
    elif resource == "orders":
        if "status" in payload:
            return jsonify({"error": "Use the fulfillment actions to change order status."}), 400
        for key in ("customerName", "email"):
            if key in payload:
                updates[key] = str(payload.get(key) or "").strip().lower() if key == "email" else str(payload.get(key) or "").strip()
        if "total" in payload:
            total = _number(payload.get("total"))
            if total < 0:
                return jsonify({"error": "Order total cannot be negative."}), 400
            updates["total"] = total
    elif resource == "quotes":
        if current.get("status") == "converted":
            return jsonify({"error": "Converted quotes cannot be edited."}), 409
        if "status" in payload:
            status = str(payload.get("status") or "").lower()
            if status not in QUOTE_STATUSES - {"converted"}:
                return jsonify({"error": "Invalid quote status."}), 400
            updates["status"] = status
        for key in ("customerName", "email", "notes"):
            if key in payload:
                updates[key] = str(payload.get(key) or "").strip().lower() if key == "email" else str(payload.get(key) or "").strip()
        if "total" in payload:
            total = _number(payload.get("total"))
            if total < 0:
                return jsonify({"error": "Quote total cannot be negative."}), 400
            updates["total"] = total
    elif resource == "customers":
        if "displayName" in payload:
            display_name = str(payload.get("displayName") or "").strip()
            if not display_name:
                return jsonify({"error": "Customer name is required."}), 400
            first_name, _, last_name = display_name.partition(" ")
            updates.update({"displayName": display_name, "firstName": first_name, "lastName": last_name})
        if "phone" in payload:
            phone = str(payload.get("phone") or "").strip()
            if not re.fullmatch(r"\+?[0-9\s().-]{7,20}", phone):
                return jsonify({"error": "Enter a valid phone number."}), 400
            updates["phone"] = phone
        if "region" in payload:
            region = str(payload.get("region") or "").strip().lower()
            if region not in {"asia-india", "us", "europe", "anywhere-else"}:
                return jsonify({"error": "Choose a valid region."}), 400
            updates["region"] = region
        if "gender" in payload:
            gender = str(payload.get("gender") or "").strip().lower()
            if gender not in {"male", "female", "prefer-not-to-say"}:
                return jsonify({"error": "Choose a valid gender option."}), 400
            updates["gender"] = gender
        if "dob" in payload:
            try:
                dob = datetime.strptime(str(payload.get("dob") or ""), "%Y-%m-%d").date()
            except ValueError:
                return jsonify({"error": "Enter a valid date of birth."}), 400
            today = now.date()
            if dob >= today or dob.year < today.year - 120:
                return jsonify({"error": "Enter a valid date of birth."}), 400
            updates["dob"] = dob.isoformat()
        if "email" in payload:
            email = str(payload.get("email") or "").strip().lower()
            if "@" not in email or db.users.find_one({"email": email, "_id": {"$ne": object_id}}):
                return jsonify({"error": "A unique valid email is required."}), 409
            updates["email"] = email

    collection.update_one(query, {"$set": updates})
    updated_document = collection.find_one({"_id": object_id}, {"passwordHash": 0})
    if resource == "products":
        if requested_collections is not None:
            _set_product_collections(db, object_id, requested_collections)
        updated_document = sync_product_variants(db, updated_document, force=any(key in updates for key in {"name", "sku", "attributes", "media", "price"})) or updated_document
    item = _document_view(updated_document, "products" if resource == "products" else resource)
    if resource == "products":
        assigned = list(db.collections.find({"productRefs.productId": object_id}, {"_id": 1, "name": 1}))
        names = sorted({str(entry.get("name") or "").strip() for entry in assigned if str(entry.get("name") or "").strip()}, key=str.casefold)
        item.update({"collectionIds": [str(entry["_id"]) for entry in assigned], "collections": names, "collection": ", ".join(names)})
    return jsonify({"item": item}), 200


@staff_bp.get("/products/<product_id>/variants/<path:variant_id>")
@requireStaff
def get_product_variant(product_id: str, variant_id: str):
    """Load full image metadata only when an administrator opens Manage images."""
    denied = _permission_error("products")
    if denied:
        return denied
    object_id = _valid_id(product_id)
    if not object_id:
        return jsonify({"error": "Invalid product id."}), 400
    product = database().products.find_one({"_id": object_id})
    if not product:
        return jsonify({"error": "Product not found."}), 404
    selected = find_variant(product, variant_id)
    if not selected:
        product = product_with_computed_variants(database(), product) or product
        selected = find_variant(product, variant_id)
    if not selected:
        return jsonify({"error": "Variant not found."}), 404
    return jsonify(_variant_gallery_payload(product, selected, variant_id)), 200


def _variant_gallery_payload(product, selected, requested_id):
    selected_id = str(selected.get("id") or requested_id)
    images = [str(image).strip() for image in (selected.get("images") or []) if str(image).strip()]
    image_meta = [dict(item) for item in (selected.get("imageMeta") or []) if isinstance(item, dict)]
    if not image_meta:
        image_meta = [
            dict(item)
            for item in sorted(
                (item for item in (product.get("catalogMedia") or [])
                 if isinstance(item, dict) and str(item.get("variant_id") or "") == selected_id),
                key=lambda item: _integer(item.get("position"), 0),
            )
        ]
    if not images:
        images = [str(item.get("permalink") or item.get("url") or "").strip() for item in image_meta]
        images = [image for image in images if image]
    catalog_by_url = {
        str(item.get("permalink") or item.get("url") or "").strip(): item
        for item in (product.get("catalogMedia") or [])
        if isinstance(item, dict) and str(item.get("variant_id") or "") == selected_id
    }
    for index, item in enumerate(image_meta):
        url = str(item.get("permalink") or item.get("url") or (images[index] if index < len(images) else "")).strip()
        relationship = catalog_by_url.get(url)
        if relationship:
            relationship_id = _media_relationship_id(relationship)
            item["id"] = relationship_id
            item["media_id"] = relationship_id
            if product.get("_id"):
                item["renderUrl"] = f"/api/staff/products/{product['_id']}/media/{relationship_id}"
    return {"id": selected_id, "sku": selected.get("sku"), "colour": selected.get("colour"), "colorHex": selected.get("colorHex"), "colourRevision": selected.get("colourRevision", 0), "images": images, "imageMeta": image_meta}


@staff_bp.post("/products/<product_id>/variants")
@requireStaff
def create_product_variant(product_id: str):
    denied = _permission_error("products")
    if denied:
        return denied
    object_id = _valid_id(product_id)
    if not object_id:
        return jsonify({"error": "Invalid product id."}), 400
    payload = request.get_json(silent=True) or {}
    colour = normalise_colour(payload.get("colour"))
    colour_label = str(payload.get("colour") or "")
    hex_value = payload.get("colorHex")
    if hex_value is not None:
        import re
        if not isinstance(hex_value, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", hex_value):
            return jsonify(error="HEX must use #RRGGBB."), 400
    if not colour:
        return jsonify({"error": "Enter a colour name."}), 400
    db = database()
    product = sync_product_variants(db, db.products.find_one({"_id": object_id}))
    if not product:
        return jsonify({"error": "Product not found."}), 404
    variants = [dict(item) for item in product.get("variants", []) if isinstance(item, dict)]
    existing = next((item for item in variants if normalise_colour(item.get("colour") or item.get("color")) == colour), None)
    if existing:
        if str(existing.get("status") or "").strip().lower() == "remove":
            # Reuse the product-specific variant instead of creating a second
            # record. Its existing gallery remains attached to that variant.
            reactivated = [dict(item) for item in variants]
            existing_id = str(existing.get("id") or "")
            existing_index = next(
                index for index, item in enumerate(reactivated)
                if str(item.get("id") or "") == existing_id
            )
            reactivated[existing_index]["status"] = "active"
            if hex_value is not None:
                reactivated[existing_index]["colorHex"] = hex_value.upper()
                reactivated[existing_index]["colourRevision"] = existing.get("colourRevision", 0) + 1
            attributes = dict(product.get("attributes") or {})
            raw_colours = attributes.get("colors") if isinstance(attributes.get("colors"), list) else [attributes.get("color")]
            colours = [normalise_colour(value) for value in raw_colours if normalise_colour(value)]
            if colour.casefold() not in {value.casefold() for value in colours}:
                colours.append(colour)
            attributes["colors"] = colours
            actor = current_user()
            db.products.update_one({"_id": object_id}, {"$set": {"attributes": attributes, "variants": reactivated, "updatedAt": datetime.now(timezone.utc), "updatedBy": actor["_id"]}})
            updated = sync_product_variants(db, db.products.find_one({"_id": object_id}), force=True)
            restored = next((item for item in updated.get("variants", []) if normalise_colour(item.get("colour")) == colour), None)
            return jsonify({"item": _document_view(updated, "products"), "variant": restored, "reactivated": True}), 200
        return jsonify({
            "error": "That colour already exists.",
            "variantId": str(existing.get("id") or ""),
            "existingColour": str(existing.get("colour") or existing.get("color") or colour).strip(),
            "existingSku": str(existing.get("sku") or product.get("sku") or "").strip(),
        }), 409
    attributes = dict(product.get("attributes") or {})
    colours = [normalise_colour(value) for value in (attributes.get("colors") if isinstance(attributes.get("colors"), list) else [attributes.get("color")]) if normalise_colour(value)]
    attributes["colors"] = [*colours, colour_label]
    db.products.update_one({"_id": object_id}, {"$set": {"attributes": attributes}})
    updated = sync_product_variants(db, db.products.find_one({"_id": object_id}), force=True)
    created = next((item for item in updated.get("variants", []) if normalise_colour(item.get("colour")) == colour), None)
    if created:
        created["colour"] = colour_label
        if hex_value is not None:
            created["colorHex"] = hex_value.upper()
        db.products.update_one({"_id": object_id}, {"$set": {"variants": updated["variants"]}})
    return jsonify({"item": _document_view(updated, "products"), "variant": created}), 201


@staff_bp.patch("/products/<product_id>/variants/<path:variant_id>")
@requireStaff
def update_product_variant(product_id: str, variant_id: str):
    denied = _permission_error("products")
    if denied:
        return denied
    object_id = _valid_id(product_id)
    if not object_id:
        return jsonify({"error": "Invalid product id."}), 400
    db = database()
    product = db.products.find_one({"_id": object_id})
    if not product:
        return jsonify({"error": "Product not found."}), 404
    payload = request.get_json(silent=True) or {}
    if "colorHex" not in payload:
        product = sync_product_variants(db, product) or product
    selected = find_variant(product, variant_id)
    if not selected:
        return jsonify({"error": "Variant not found."}), 404

    variants = [dict(item) for item in product.get("variants", []) if isinstance(item, dict)]
    selected_id = str(selected.get("id") or variant_id)
    index = next((position for position, item in enumerate(variants) if str(item.get("id") or "") == selected_id), None)
    if index is None:
        return jsonify({"error": "Variant is no longer available. Reload the product and try again."}), 404
    original_variant = dict(variants[index])
    updated_variant = dict(original_variant)
    if "colorHex" in payload:
        if set(payload) - {"colorHex", "colour", "colourRevision"}:
            return jsonify(error="Save colour details separately from gallery and inventory changes."), 400
        import re
        hex_value = str(payload.get("colorHex") or "").strip()
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", hex_value):
            return jsonify(error="HEX must use #RRGGBB."), 400
        if payload.get("colourRevision") != selected.get("colourRevision", 0):
            return jsonify(error="Colour changed. Reload before saving."), 409
        updated_variant["metadata"] = {**updated_variant.get("metadata", {}), "colourIdentitySku": original_variant.get("sku")}
        updated_variant["colorHex"] = hex_value.upper()
        updated_variant["colourRevision"] = selected.get("colourRevision", 0) + 1

    if "colour" in payload:
        label = str(payload.get("colour") or "")
        if not label.strip() or len(label) > 100:
            return jsonify(error="Enter a colour name up to 100 characters."), 400
        if any(v.get("id") != selected_id and normalise_colour(v.get("colour")) == normalise_colour(label) for v in variants):
            return jsonify(error="That colour already exists on this product."), 409
        if "colorHex" not in payload:
            return jsonify(error="Save the colour name with a valid HEX and revision."), 400
        updated_variant["colour"] = label
        updated_variant["metadata"] = {**updated_variant.get("metadata", {}), "colourIdentitySku": original_variant.get("sku")}
    if "status" in payload:
        status = str(payload.get("status") or "").strip().lower()
        if status not in VARIANT_STATUSES:
            return jsonify({"error": "Choose ACTIVE, INACTIVE, or REMOVE."}), 400
        updated_variant["status"] = status
    if "availabilityStatus" in payload:
        availability_status = str(payload.get("availabilityStatus") or "").strip().upper()
        if availability_status not in {"IN_STOCK", "NO_STOCK"}:
            return jsonify({"error": "Choose IN_STOCK or NO_STOCK availability."}), 400
        updated_variant["status"] = "active" if availability_status == "IN_STOCK" else "inactive"
    if product.get('inventoryAllocationMode') and updated_variant.get('status') == 'remove' and int(updated_variant.get('stock') or 0):
        return jsonify(error='Record an audited allocation to zero before removing a colour that has stock.'),400
    if "images" in payload:
        images = payload.get("images")
        if not isinstance(images, list) or len(images) > 12 or any(not isinstance(item, str) or len(item) > 2048 for item in images):
            return jsonify({"error": "Variant images must contain up to 12 valid URLs."}), 400
        updated_variant["images"] = [item.strip() for item in images if item.strip()]
        if len(set(updated_variant["images"])) != len(updated_variant["images"]):
            return jsonify({"error": "A colour gallery cannot contain duplicate image links."}), 400
    if "imageMeta" in payload:
        image_meta = payload.get("imageMeta")
        if not isinstance(image_meta, list) or len(image_meta) > 12 or any(not isinstance(item, dict) for item in image_meta):
            return jsonify({"error": "Variant image metadata is invalid."}), 400
        if "images" in payload and len(image_meta) != len(updated_variant.get("images") or []):
            return jsonify({"error": "Variant images and image metadata must have the same order and count."}), 400
        if sum(item.get("is_primary") is True for item in image_meta) > 1 or sum(item.get("is_hover") is True for item in image_meta) > 1:
            return jsonify({"error": "A colour gallery may have only one primary and one hover image."}), 400
        metadata_ids = [str(item.get("id") or item.get("media_id") or "").strip() for item in image_meta]
        if any(not item for item in metadata_ids) or len(set(metadata_ids)) != len(metadata_ids):
            return jsonify({"error": "Every colour-gallery image must have a unique stable media id."}), 400
        metadata_urls = [str(item.get("permalink") or item.get("url") or "").strip() for item in image_meta]
        if "images" in payload and metadata_urls != updated_variant.get("images"):
            return jsonify({"error": "Variant image metadata must match the image order exactly."}), 400
        updated_variant["imageMeta"] = [dict(item, is_primary=bool(item.get("is_primary", False)), is_hover=bool(item.get("is_hover", False)), position=meta_index) for meta_index, item in enumerate(image_meta)]
        try:
            canonical = _variant_media_entries(updated_variant)
        except ValueError as error:
            return jsonify({"error": str(error)}), 400
        for meta_index, relationship in enumerate(canonical):
            relationship_id = _media_relationship_id(relationship)
            updated_variant["imageMeta"][meta_index]["id"] = relationship_id
            updated_variant["imageMeta"][meta_index]["media_id"] = relationship_id
    if "price" in payload:
        price = _number(payload.get("price"))
        if price < 0:
            return jsonify({"error": "Variant price cannot be negative."}), 400
        updated_variant["price"] = price
        updated_variant["priceMode"] = "override"
    if "sizeInventory" in payload and product.get('inventoryAllocationMode'):
        return jsonify(error='Use the audited size allocation editor for colour quantities.'),400
    if "sizeInventory" in payload:
        try:
            updated_variant["sizeInventory"] = normalise_size_inventory(payload.get("sizeInventory"))
        except ValueError as error:
            return jsonify({"error": str(error)}), 400

    if updated_variant == original_variant:
        return jsonify({"item": _document_view(product, "products")}), 200
    before_product = dict(product)
    before_product["variants"] = [dict(item) for item in variants]
    variants[index] = updated_variant
    now = datetime.now(timezone.utc)
    actor = current_user()
    after_product = dict(product)
    after_product["variants"] = variants
    attributes = dict(product.get("attributes") or {})
    removed_colour = normalise_colour(updated_variant.get("colour") or updated_variant.get("color"))
    if updated_variant.get("status") == "remove" and not any(
        normalise_colour(item.get("colour") or item.get("color")) == removed_colour
        and str(item.get("status") or "active").strip().lower() != "remove"
        for item in variants
    ):
        raw_colours = attributes.get("colors") if isinstance(attributes.get("colors"), list) else [attributes.get("color")]
        attributes["colors"] = [
            normalise_colour(value)
            for value in raw_colours
            if normalise_colour(value) and normalise_colour(value).casefold() != removed_colour.casefold()
        ]
        if normalise_colour(attributes.get("color")).casefold() == removed_colour.casefold():
            attributes.pop("color", None)
    if updated_variant.get("colour") != original_variant.get("colour"):
        attributes["colors"] = [v.get("colour") for v in variants if v.get("status") != "remove"]
        if normalise_colour(attributes.get("color")) == normalise_colour(original_variant.get("colour")):
            attributes["color"] = updated_variant["colour"]
    before_product["catalogMedia"] = list(product.get("catalogMedia") or [])
    after_product["catalogMedia"] = list(product.get("catalogMedia") or []) if "colorHex" in payload else _sync_variant_media_catalog(product, variants)
    update = {"variants": variants, "catalogMedia": after_product["catalogMedia"], "updatedAt": now, "updatedBy": actor["_id"]}
    if updated_variant.get("status") == "remove" or updated_variant.get("colour") != original_variant.get("colour"):
        update["attributes"] = attributes
    result = db.products.update_one({"_id": object_id, "variants": product.get("variants", []), "updatedAt": product.get("updatedAt")}, {"$set": update})
    if not result.matched_count:
        return jsonify(error="Product changed. Reload before saving."), 409
    if updated_variant.get("status") != selected.get("status"):
        db.variant_status_history.insert_one({
            "productId": object_id,
            "variantId": str(selected.get("id") or ""),
            "sku": str(selected.get("sku") or ""),
            "before": selected.get("status"),
            "after": updated_variant.get("status"),
            "createdAt": now,
            "createdBy": actor["_id"],
        })
    if "colorHex" in payload:
        db.product_colour_history.insert_one({"productId": object_id, "variantId": selected_id, "before": {"colour": selected.get("colour"), "colorHex": selected.get("colorHex")}, "after": {"colour": updated_variant.get("colour"), "colorHex": updated_variant["colorHex"]}, "createdAt": now, "createdBy": actor["_id"]})
        current = db.products.find_one({"_id": object_id})
    else:
        current = sync_product_variants(db, db.products.find_one({"_id": object_id}), force=True)
    return jsonify({"item": _document_view(current, "products"), "variant": next((v for v in current["variants"] if v["id"] == selected_id), None)}), 200


@staff_bp.get("/products/<product_id>/media/<media_id>")
@requireStaff
def staff_product_media(product_id: str, media_id: str):
    denied = _permission_error("products")
    if denied:
        return denied
    object_id = _valid_id(product_id)
    if not object_id:
        return jsonify({"error": "Invalid product id."}), 400
    db = database()
    product = db.products.find_one({"_id": object_id})
    sampling = request.args.get("sampling") == "1"
    records = list((product or {}).get("catalogMedia") or [])
    if sampling:
        # Legacy variant records can predate catalogMedia relationships. Resolve
        # only an identifier already attached to this product, never a caller URL.
        for variant in (product or {}).get("variants") or []:
            records.extend(variant.get("imageMeta") or [])
            records.extend({"permalink": url} for url in variant.get("images") or [])
    media = next((item for item in records if isinstance(item, dict)
                 and (_media_relationship_id(item) == media_id or
                      (sampling and file_id_from_permalink(str(item.get("permalink") or item.get("url") or "")) == media_id))
                 and is_supported_permalink(str(item.get("permalink") or item.get("url") or ""))), None)
    if not media:
        return jsonify({"error": "Product media not found."}), 404
    source = str(media.get("permalink") or media.get("url") or "")
    resolution = "original" if (sampling or request.args.get("original") == "1") and not external_share_id_from_permalink(source) else "provider-preview"
    try:
        try:
            downloaded = download_file(source, db, prefer_preview=resolution != "original")
        except (WorkDriveUnavailable, WorkDriveFileNotFound):
            if not sampling:
                raise
            # Same saved asset and same provider permissions as the visible gallery.
            downloaded = download_file(source, db, prefer_preview=True)
            resolution = "provider-preview"
        if sampling and resolution == "original" and downloaded.response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() in {"", "application/octet-stream", "application/binary", "binary/octet-stream"}:
            downloaded.response.close()
            downloaded = download_file(source, db, prefer_preview=True)
            resolution = "provider-preview"
    except WorkDriveFileNotFound:
        return jsonify({"error": "WorkDrive image was not found. The saved gallery is unchanged."}), 404
    except WorkDriveUnavailable as error:
        return jsonify({"error": f"WorkDrive image retrieval failed ({error.category}). The saved gallery is unchanged.", "category": error.category}), 503
    if sampling:
        limit = 32 * 1024 * 1024
        provider_response = downloaded.response
        try:
            content_type = provider_response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type not in {"image/jpeg", "image/png", "image/webp", "image/gif", "image/avif", "image/bmp", "image/svg+xml"}:
                return jsonify(error="WorkDrive source is not a supported photograph."), 422
            declared_size = provider_response.headers.get("Content-Length")
            if declared_size and int(declared_size) > limit:
                return jsonify(error="WorkDrive photograph exceeds the 32 MB sampling limit."), 413
            chunks = []
            total = 0
            for chunk in provider_response.iter_content(chunk_size=65536):
                total += len(chunk)
                if total > limit:
                    return jsonify(error="WorkDrive photograph exceeds the 32 MB sampling limit."), 413
                chunks.append(chunk)
            response = Response(b"".join(chunks), content_type=content_type)
            response.headers["Cache-Control"] = "private, no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-RK-Image-Resolution"] = resolution
            return response
        except (ValueError, OSError):
            return jsonify(error="WorkDrive image bytes could not be read."), 503
        finally:
            provider_response.close()
    content_type = downloaded.response.headers.get("Content-Type", "application/octet-stream").split(";", 1)[0].strip()
    if not content_type.startswith("image/"):
        return jsonify({"error": "Product media is not an image."}), 422
    response = Response(downloaded.response.content, status=200, content_type=content_type)
    response.headers["Cache-Control"] = "private, max-age=300"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@staff_bp.delete("/products/<product_id>/media/<media_id>")
@requireStaff
def delete_product_media_relationship(product_id: str, media_id: str):
    denied = _permission_error("products")
    if denied:
        return denied
    object_id = _valid_id(product_id)
    if not object_id:
        return jsonify({"error": "Invalid product id."}), 400
    relationship_id = str(media_id or "").strip()
    if not relationship_id or len(relationship_id) > 160:
        return jsonify({"error": "Invalid media relationship id."}), 400

    db = database()
    product = db.products.find_one({"_id": object_id})
    if not product:
        return jsonify({"error": "Product not found."}), 404
    before_product = deepcopy(product)
    updates = _remove_media_relationship(product, relationship_id)
    if updates is None:
        return jsonify({"error": "Media relationship not found for this product."}), 404

    now = datetime.now(timezone.utc)
    actor = current_user()
    updates.update({"updatedAt": now, "updatedBy": actor["_id"]})
    result = db.products.update_one(
        {"_id": object_id, "$or": [
            {"catalogMedia": {"$elemMatch": {"$or": [{"id": relationship_id}, {"media_id": relationship_id}]}}},
            {"variants.imageMeta": {"$elemMatch": {"$or": [{"id": relationship_id}, {"media_id": relationship_id}]}}},
        ]},
        {"$set": updates},
    )
    if getattr(result, "matched_count", 1) != 1:
        return jsonify({"error": "Media relationship changed before it could be removed. Reload and try again."}), 409

    updated = db.products.find_one({"_id": object_id})
    return jsonify({
        "item": _document_view(updated, "products"),
        "removedMediaId": relationship_id,
    }), 200


@staff_bp.delete("/resources/products/<product_id>")
@requireStaff
def delete_product(product_id: str):
    """Permanently remove a product while preserving historical order snapshots."""
    denied = _permission_error("products")
    if denied:
        return denied
    object_id = _valid_id(product_id)
    if not object_id:
        return jsonify({"error": "Invalid product id."}), 400
    db = database()
    product = db.products.find_one({"_id": object_id}, {"name": 1, "sku": 1, "seedKey": 1})
    if not product:
        return jsonify({"error": "Product not found."}), 404

    db.catalog_deletions.update_one(
        {"_id": f"product:{object_id}"},
        {"$set": {
            "productId": object_id,
            "seedKey": product.get("seedKey"),
            "sku": product.get("sku"),
            "deletedAt": datetime.now(timezone.utc),
            "deletedBy": current_user()["_id"],
        }},
        upsert=True,
    )
    db.products.delete_one({"_id": object_id})
    # Remove catalogue references and product-specific operational history.
    # Order documents intentionally remain untouched because they contain
    # immutable product/SKU snapshots for customer and finance records.
    db.collections.update_many(
        {"productRefs.productId": object_id},
        {"$pull": {"productRefs": {"productId": object_id}}},
    )
    db.inventory_adjustments.delete_many({"productId": object_id})
    db.variant_status_history.delete_many({"productId": object_id})
    return jsonify({"message": "Product permanently deleted.", "productId": str(object_id)}), 200


@staff_bp.post("/quotes/<quote_id>/convert")
@requireStaff
def convert_quote(quote_id: str):
    denied = _permission_error("quotes") or _permission_error("orders")
    if denied:
        return denied
    object_id = _valid_id(quote_id)
    if not object_id:
        return jsonify({"error": "Invalid quote id."}), 400
    db = database()
    quote = db.quotes.find_one({"_id": object_id})
    if not quote:
        return jsonify({"error": "Quote not found."}), 404
    if quote.get("status") == "converted":
        return jsonify({"error": "This quote has already been converted."}), 409
    actor = current_user()
    now = datetime.now(timezone.utc)
    order_number = f"RK-{now:%Y%m%d}-{secrets.token_hex(2).upper()}"
    order = {
        "orderNumber": order_number,
        "customerName": quote.get("customerName"),
        "email": quote.get("email"),
        "total": quote.get("total", 0),
        "currency": quote.get("currency", "INR"),
        "status": "order_placed",
        "paymentStatus": "pending",
        "payment": {"status": "pending", "gateway": "manual"},
        "fulfillmentStatus": "order_placed",
        "fulfillment": {"status": "order_placed", "courier": "", "trackingNumber": "", "trackingUrl": "", "shippedAt": None, "deliveredAt": None},
        "timeline": [timeline_event("order_placed", now, actor_view("staff", actor), "Order created from an accepted quote.")],
        "items": quote.get("items", []),
        "quoteId": object_id,
        "createdAt": now,
        "updatedAt": now,
        "createdBy": actor["_id"],
        "updatedBy": actor["_id"],
    }
    order_id = db.orders.insert_one(order).inserted_id
    db.quotes.update_one({"_id": object_id}, {"$set": {"status": "converted", "orderId": order_id, "convertedAt": now, "updatedAt": now, "updatedBy": actor["_id"]}})
    order["_id"] = order_id
    return jsonify({"item": _document_view(order)}), 201


@staff_bp.patch('/products/<product_id>/lifecycle')
@requireStaff
def product_lifecycle(product_id):
    denied = _permission_error('products')
    if denied: return denied
    db = database()
    product = db.products.find_one({'_id':ObjectId(product_id)}) if ObjectId.is_valid(product_id) else None
    if not product: return jsonify(error='Product not found.'),404
    payload = request.get_json(silent=True) or {}
    status = payload.get('status')
    if status not in ('active','draft'): return jsonify(error='Choose Activate or Deactivate.'),400
    if status == 'active':
        errors = activation_errors(product)
        if errors: return jsonify(error=' '.join(errors)),400
    now = datetime.now(timezone.utc)
    query = {'_id':product['_id'], 'updatedAt':product.get('updatedAt',{'$exists':False}), 'status':product.get('status',{'$exists':False})}
    result = db.products.update_one(query, {'$set':{'status':status,'isActive':True,'updatedAt':now,'updatedBy':current_user()['_id']},
        '$push':{'lifecycleHistory':{'at':now,'by':current_user()['_id'],'before':product.get('status'),'after':status}}})
    if not result.matched_count: return jsonify(error='Product changed. Reload before changing lifecycle.'),409
    return jsonify(item=_document_view(db.products.find_one({'_id':product['_id']}),'products'))


@staff_bp.patch('/products/<product_id>/stock-allocation')
@requireStaff
def product_stock_allocation(product_id):
    denied = _permission_error('inventory')
    if denied: return denied
    db = database()
    product = db.products.find_one({'_id':ObjectId(product_id)}) if ObjectId.is_valid(product_id) else None
    if not product: return jsonify(error='Product not found.'),404
    try:
        saved = save_allocation(db, product, request.get_json(silent=True) or {}, current_user())
    except ValueError as error: return jsonify(error=str(error)),400
    except RuntimeError as error: return jsonify(error=str(error)),409
    return jsonify(item=_document_view(saved,'products'))
