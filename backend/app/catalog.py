"""Central collection/product catalogue helpers.

Collections contain only product references plus display order. Product data
always lives in the products collection so Admin, Staff, inventory, orders,
quotes, and the storefront resolve the same record.
"""
from datetime import datetime, timezone
from hashlib import sha256
import re
from threading import Lock
from urllib.parse import urlparse

from bson import ObjectId
from pymongo.errors import OperationFailure

from .inventory import DEFAULT_CUSTOM_SIZE_FIELDS, STANDARD_SIZES, has_size_system, product_size_inventory, total_size_stock
from .product_variants import (
    VARIANT_SCHEMA_VERSION,
    build_product_variants,
    product_has_visible_variants,
    public_variant_view,
    normalise_colour,
    sync_product_variants,
    visible_variants,
)


def natural_product_sort_key(product: dict):
    # Shop cards display the product name; sort that canonical display field
    # before falling back to identifiers for incomplete legacy records.
    value = str(product.get("name") or product.get("styleCode") or product.get("productCode") or product.get("sku") or "").strip().casefold()
    return tuple((1, int(part)) if part.isdigit() else (0, part) for part in re.split(r"(\d+)", value) if part), str(product.get("_id") or product.get("id") or "")
from .time_utils import json_value as serialize_json_value


EXCLUDED_COLLECTION_SLUGS = {"aakaar-insights", "collections-of-aakaar"}
PRODUCT_AVAILABILITY = {"in_stock", "custom_order", "sold_out"}
VARIANT_STATUS_MIGRATION = "all-current-variants-active-v1"
COLLECTION_HERO_TYPES = {"image", "video"}
COLLECTION_HERO_LAYOUTS = {"full_bleed", "editorial_split", "media_dominant"}
FX_BUFFER_PERCENT = 5

_catalog_seed_lock = Lock()
_catalog_seeded_database_keys: set[tuple[int, str]] = set()
_catalog_indexes_lock = Lock()
_catalog_indexed_database_keys: set[tuple[int, str]] = set()


def ensure_catalog_indexes(db) -> None:
    """Create only indexes used by public catalog and admin catalog lookups."""
    database_key = (id(db), str(getattr(db, "name", "")))
    if database_key in _catalog_indexed_database_keys:
        return
    with _catalog_indexes_lock:
        if database_key in _catalog_indexed_database_keys:
            return
        _ensure_compatible_index(db.collections, "slug", "catalog_collection_slug")
        _ensure_compatible_index(db.collections, "productRefs.productId", "catalog_collection_product_ref")
        _ensure_compatible_index(db.products, [("status", 1), ("isActive", 1)], "catalog_product_visibility")
        _ensure_compatible_index(db.products, "slug", "catalog_product_slug")
        _ensure_compatible_index(db.products, "seedKey", "catalog_product_seed_key")
        _ensure_compatible_index(db.products, "sku", "catalog_product_sku")
        _ensure_compatible_index(db.catalog_deletions, "seedKey", "catalog_deletion_seed_key")
        _ensure_compatible_index(db.catalog_deletions, "sku", "catalog_deletion_sku")
        _catalog_indexed_database_keys.add(database_key)


def _index_keys(keys) -> list[tuple[str, int]]:
    if isinstance(keys, str):
        return [(keys, 1)]
    return [(str(key), int(direction)) for key, direction in keys]


def _ensure_compatible_index(collection, keys, name: str, **options) -> str:
    """Reuse an equivalent index even when an older deployment named it differently."""
    expected_keys = _index_keys(keys)
    for existing_name, metadata in collection.index_information().items():
        if _index_keys(metadata.get("key") or []) != expected_keys:
            continue
        if all(bool(metadata.get(option)) == bool(value) for option, value in options.items() if option in {"unique", "sparse"}):
            return existing_name
    return collection.create_index(keys, name=name, **options)

STOREFRONT_COLLECTION_PROJECTION = {
    "_id": 1,
    "name": 1,
    "slug": 1,
    "status": 1,
    "collectionType": 1,
    "taxInclusive": 1,
    "description": 1,
    "heroImage": 1,
    "coverImage": 1,
    "hero": 1,
    "season": 1,
    "year": 1,
    "designerNote": 1,
    "collectionNumber": 1,
    "location": 1,
    "campaignInformation": 1,
    "createdAt": 1,
    "updatedAt": 1,
    "productRefs": 1,
}

STOREFRONT_PRODUCT_PROJECTION = {
    "_id": 1,
    "name": 1,
    "styleCode": 1,
    "style": 1,
    "sku": 1,
    "slug": 1,
    "status": 1,
    "availability": 1,
    "price": 1,
    "taxInclusive": 1,
    "mrpIncludesGst": 1,
    "stock": 1,
    "sizeSystemEnabled": 1,
    "sizeInventoryConfigured": 1,
    "sizeInventory": 1,
    "unallocatedStock": 1,
    "category": 1,
    "media": {"$slice": 2},
    # Card serialization selects media per variant; a product-wide slice can
    # omit every relationship belonging to colours added later.
    "catalogMedia": 1,
    "attributes.sizes": 1,
    "attributes.colors": 1,
    "attributes.color": 1,
    "productCode": 1,
    "skuPrefix": 1,
    "variantSchemaVersion": 1,
    "variants": 1,
    "isDummy": 1,
    "isActive": 1,
}

NORMAL_COLLECTION_ORDER = ("Aakaar", "Hastakala", "Inaara", "Anamika", "Naqab", "Sandook")
_NORMAL_COLLECTION_RANK = {name.lower(): index for index, name in enumerate(NORMAL_COLLECTION_ORDER)}


def collection_display_sort_key(collection: dict) -> tuple:
    """Return the established deterministic storefront collection order."""
    name = str(collection.get("name") or "").strip().lower()
    rank = _NORMAL_COLLECTION_RANK.get(name, len(NORMAL_COLLECTION_ORDER))
    return (rank, int(collection.get("displayOrder", 9999)), str(collection.get("createdAt") or ""), str(collection.get("_id")))


def collection_product_ref_order(ref: dict) -> tuple[bool, int]:
    value = ref.get("displayOrder")
    try:
        has_order = value is not None and str(value).strip() != ""
        return has_order, int(value) if has_order else 0
    except (TypeError, ValueError):
        return False, 0


def collection_product_ref_sort_key(ref: dict) -> tuple:
    """Sort collection references by their persisted order without rewriting it.

    Legacy references may omit or contain an invalid display order. Those are
    placed after explicitly ordered references and use the stable product ID
    as the deterministic tie-breaker.
    """
    has_order, order = collection_product_ref_order(ref)
    return (0 if has_order else 1, order, str(ref.get("productId")))

_NORMAL_COLLECTIONS = (
    {
        "name": "Anamika",
        "slug": "collections-of-anamika",
        "description": "A refined story shaped by movement, texture, and modern occasion dressing.",
        "heroImage": "https://res.cloudinary.com/fm1bwbrd/image/upload/v1785305156/Rashi_Kapoor3092_stukqt.jpg",
        "heroLayout": "full_bleed",
        "taxInclusive": True,
        "dummyPrice": 120000,
        "dummyStock": 5,
        "dummyAvailability": "in_stock",
    },
    {
        "name": "Hastakala",
        "slug": "collections-of-hasthkala",
        "description": "Craft-led silhouettes with a more artisanal, hand-finished mood.",
        "heroImage": "https://res.cloudinary.com/fm1bwbrd/image/upload/v1785304857/Hasthkalare_hhljut.jpg",
        "heroLayout": "editorial_split",
        "dummyPrice": 95000,
        "dummyStock": 0,
        "dummyAvailability": "sold_out",
    },
    {
        "name": "Inaara",
        "slug": "collections-of-inaara",
        "description": "A luminous edit with fluid lines and softer, celebratory energy.",
        "heroImage": "https://res.cloudinary.com/fm1bwbrd/image/upload/v1785305219/RASHI_KAPOOR_-_27-3-240879_xr10ue.jpg",
        "heroLayout": "media_dominant",
        "dummyPrice": 150000,
        "dummyStock": 0,
        "dummyAvailability": "custom_order",
    },
    {
        "name": "Naqab",
        "slug": "collections-of-naqab",
        "description": "A dramatic chapter built around veiled layers and evening presence.",
        "heroImage": "https://res.cloudinary.com/fm1bwbrd/image/upload/v1785304902/Naqab_2_re_qdu1xs.jpg",
        "heroLayout": "full_bleed",
        "dummyPrice": 110000,
        "dummyStock": 3,
        "dummyAvailability": "in_stock",
    },
    {
        "name": "Sandook",
        "slug": "collections-of-sandook",
        "description": "A heritage-leaning story with a treasured, heirloom-like mood.",
        "heroImage": "https://res.cloudinary.com/fm1bwbrd/image/upload/v1785305276/Rashi_Kapoor_22-03-20220063_nwo7of.jpg",
        "heroLayout": "editorial_split",
        "dummyPrice": 125000,
        "dummyStock": 1,
        "dummyAvailability": "in_stock",
    },
)

NORMAL_COLLECTIONS = tuple(sorted(_NORMAL_COLLECTIONS, key=lambda collection: _NORMAL_COLLECTION_RANK.get(collection["name"].lower(), len(NORMAL_COLLECTION_ORDER))))

RUNWAY_COLLECTION_SEED = {
    "name": "Lakme",
    "slug": "lakme",
    "description": "The Lakme runway edit from Espiritu Libre, presented through six considered looks.",
    "heroImage": "https://res.cloudinary.com/fm1bwbrd/image/upload/v1785861902/Espi_bbvgfh.png",
}

AAKAAR_COLLECTION_SEED = {
    "name": "Aakaar",
    "slug": "aakaar",
    "description": "The debut AAKAAR collection by Rashi Kapoor.",
    "heroImage": "https://res.cloudinary.com/fm1bwbrd/image/upload/v1785305719/BG_xsyd8f.png",
}

AAKAAR_PRODUCT_NAMES = (
    "Aarohi",
    "Ananya",
    "Avani",
    "Charvi",
    "Devika",
    "Eshani",
    "Ira",
    "Kavya",
    "Lavanya",
    "Malvika",
    "Mrinalini",
    "Nandini",
    "Padma",
    "Rajeshwari",
    "Ruhika",
    "Sharanya",
    "Tarini",
    "Vaidehi",
    "Vasanti",
    "Yamini",
)

AAKAAR_PRODUCT_PREVIEW_MEDIA = (
    "https://res.cloudinary.com/fm1bwbrd/image/upload/v1785488046/Rashi_Kapoor474_compressed_8000kb_pqcair.jpg",
    "https://res.cloudinary.com/fm1bwbrd/image/upload/v1785487885/Rashi_Kapoor1358_compressed_8000kb_1_iblkxd.jpg",
    "https://res.cloudinary.com/fm1bwbrd/image/upload/v1785487994/Rashi_Kapoor2418_compressed_8000kb_qkke56.jpg",
)

AAKAAR_PRODUCT_SEEDS = tuple(
    {
        "seedKey": f"rk:aakaar:ind-{index:02d}",
        "collectionSlug": "aakaar",
        "displayOrder": index,
        "name": name,
        "styleCode": f"IND-{index:02d}",
        "style": "Indian",
        "sku": f"AA-IND-{index:02d}",
        "slug": name.lower(),
        "colors": [],
        "price": None,
        "stock": 0,
        "availability": "in_stock",
        "category": "AAKAAR",
        "description": "",
        "media": [AAKAAR_PRODUCT_PREVIEW_MEDIA[index - 1]] if index <= len(AAKAAR_PRODUCT_PREVIEW_MEDIA) else [],
    }
    for index, name in enumerate(AAKAAR_PRODUCT_NAMES, start=1)
)

# These are real storefront records, not frontend-only fixtures.  The
# deliberately blank commercial fields are editable later from Admin/Staff;
# custom_order keeps an unknown inventory quantity from being presented as
# available stock while still allowing a request to be added to the bag.
CORE_PRODUCT_SEEDS = (
    {
        "seedKey": "rk:product:173-hot-pink",
        "collectionSlug": "collections-of-hasthkala",
        "name": "173 - Hot Pink",
        "color": "Hot Pink",
        "sku": "HK-173-HP",
        "price": 125000,
        "media": [
            "https://res.cloudinary.com/fm1bwbrd/image/upload/v1786797342/H17_2259_l1kc3d.jpg",
            "https://res.cloudinary.com/fm1bwbrd/image/upload/v1786797342/H17_2247_yxjefq.jpg",
            "https://res.cloudinary.com/fm1bwbrd/image/upload/v1786797338/H17_2262_olhyyp.jpg",
            "https://res.cloudinary.com/fm1bwbrd/image/upload/v1786797337/H17_2252_wion4m.jpg",
            "https://res.cloudinary.com/fm1bwbrd/image/upload/v1786797336/H17_2255_ajqtxo.jpg",
        ],
    },
    {
        "seedKey": "rk:product:186-ivory",
        "collectionSlug": "collections-of-inaara",
        "name": "186 - Ivory",
        "color": "Ivory",
        "sku": "IA-186-IV",
        "price": 140000,
        "media": [
            "https://res.cloudinary.com/fm1bwbrd/image/upload/v1786797999/RASHI_KAPOOR_-_27-3-249931_compressed_hzbntg.jpg",
            "https://res.cloudinary.com/fm1bwbrd/image/upload/v1786797975/RASHI_KAPOOR_-_27-3-249893_compressed_rfwr3p.jpg",
        ],
    },
)

# Product data transcribed from the supplied Hastakala line sheet. These
# products intentionally have no media yet; images are added later through
# the existing Manage Images workflow.
HASTAKALA_PRODUCT_SEEDS = (
    {
        "seedKey": "rk:hastakala:ck-155-a",
        "collectionSlug": "collections-of-hasthkala",
        "displayOrder": 1,
        "name": "CK-155-A",
        "sku": "CK-155-A",
        "slug": "ck-155-a",
        "colors": ["HOT PINK", "PURPLE", "ROYAL BLUE"],
        "price": 135000,
    },
    {
        "seedKey": "rk:hastakala:ck-155",
        "collectionSlug": "collections-of-hasthkala",
        "displayOrder": 2,
        "name": "CK-155",
        "sku": "CK-155",
        "slug": "ck-155",
        "colors": ["RED"],
        "price": 135000,
    },
    {
        "seedKey": "rk:hastakala:ck-171",
        "collectionSlug": "collections-of-hasthkala",
        "displayOrder": 3,
        "name": "CK-171",
        "sku": "CK-171",
        "slug": "ck-171",
        "colors": ["BOTTLE GREEN", "HOT PINK", "PURPLE", "RED", "ROYAL BLUE"],
        "price": 118684,
    },
    {
        "seedKey": "rk:hastakala:ck-172",
        "collectionSlug": "collections-of-hasthkala",
        "displayOrder": 4,
        "name": "CK-172",
        "sku": "CK-172",
        "slug": "ck-172",
        "colors": ["BOTTLE GREEN", "HOT PINK", "PURPLE", "RED", "ROYAL BLUE"],
        "price": 161004,
    },
    {
        "seedKey": "rk:hastakala:ck-173",
        "collectionSlug": "collections-of-hasthkala",
        "displayOrder": 5,
        "name": "CK-173",
        "sku": "CK-173",
        "slug": "ck-173",
        "colors": ["HOT PINK", "PURPLE", "RED", "ROYAL BLUE"],
        "price": 150424,
    },
    {
        "seedKey": "rk:hastakala:ck-184",
        "collectionSlug": "collections-of-hasthkala",
        "displayOrder": 6,
        "name": "CK-184",
        "sku": "CK-184",
        "slug": "ck-184",
        "colors": ["BOTTLE GREEN", "RED"],
        "price": 103684,
    },
    {
        "seedKey": "rk:hastakala:ck-186",
        "collectionSlug": "collections-of-hasthkala",
        "displayOrder": 7,
        "name": "CK-186",
        "sku": "CK-186",
        "slug": "ck-186",
        "colors": ["BOTTLE GREEN", "HOT PINK", "PURPLE", "ROYAL BLUE"],
        "price": 108104,
    },
)

HASTAKALA_PRODUCT_SEEDS = tuple(
    {
        **seed,
        "sizes": list(STANDARD_SIZES),
        "stock": 0,
        "availability": "in_stock",
        "taxInclusive": True,
        "mrpIncludesGst": True,
        "category": "Couture",
        "media": [],
        "customSizeConfig": {
            "enabled": True,
            "fields": list(DEFAULT_CUSTOM_SIZE_FIELDS),
            "label": "Want a custom size?",
            "unit": "in",
        },
    }
    for seed in HASTAKALA_PRODUCT_SEEDS
)

# Product data transcribed from the supplied Anamika line sheets. CK-42 is
# intentionally omitted at the owner's request. The CK-56 A description is
# deliberately the visible source fragment so it can be replaced in the
# product record when the final copy is available.
ANAMIKA_PRODUCT_SEEDS = (
    {
        "seedKey": "rk:anamika:ck-45",
        "collectionSlug": "collections-of-anamika",
        "displayOrder": 1,
        "name": "CK-45",
        "sku": "CK-45",
        "slug": "ck-45",
        "description": "DRAPED SARI WITH A UNIQUE FLOWERS APPLIQUE BORDER SHEDDED IN CRYSTALS GLASS BEADS WITH OVERLAY CAPE TEAMED A HEAVY BLOUSE TO MATCH BORDER AND PANT SET",
        "colors": ["BLACK", "IVORY"],
        "price": 85000,
    },
    {
        "seedKey": "rk:anamika:ck-05",
        "collectionSlug": "collections-of-anamika",
        "displayOrder": 2,
        "name": "CK-05",
        "sku": "CK-05",
        "slug": "ck-05",
        "description": "DRAPED SAREE WITH HEAVY CRYSTAL AND BEADED EMBROIDERED BLOUSE TEAMED WITH LACEY PANTS",
        "colors": ["BLACK", "BERRY"],
        "price": 78000,
    },
    {
        "seedKey": "rk:anamika:ck-55",
        "collectionSlug": "collections-of-anamika",
        "displayOrder": 3,
        "name": "CK-55",
        "sku": "CK-55",
        "slug": "ck-55",
        "description": "DRAPE SAREE WITH HEAVY BORDER TEAMED WITH HEAVY EMBROIDERY BLOUSE ALONG WITH SHEER OVERLAY CAPE.",
        "colors": ["IVORY"],
        "price": 98000,
    },
    {
        "seedKey": "rk:anamika:ck-56-a",
        "collectionSlug": "collections-of-anamika",
        "displayOrder": 4,
        "name": "CK-56 A",
        "sku": "CK-56 A",
        "slug": "ck-56-a",
        "description": "ana work, box pleat detailing on p",
        "colors": ["BLACK", "ASH GREY"],
        "price": 78000,
    },
    {
        "seedKey": "rk:anamika:ck-44",
        "collectionSlug": "collections-of-anamika",
        "displayOrder": 5,
        "name": "CK-44",
        "sku": "CK-44",
        "slug": "ck-44",
        "description": "DRAPE SAREE WITH HEAVY CRYSTAL AND SEQUINS BORDER WITH HEAVY BLOUSE WITH PANTS SET",
        "colors": ["BLACK", "DUSTY IVORY", "TEAL"],
        "price": 88000,
    },
    {
        "seedKey": "rk:anamika:ck-27",
        "collectionSlug": "collections-of-anamika",
        "displayOrder": 6,
        "name": "CK-27",
        "sku": "CK-27",
        "slug": "ck-27",
        "description": "DRAPE SAREE WITH HEAVY CRYSTAL BORDER WITH HEAVILY EMBLISHED BUSTIER TEAMED WITH PANTS",
        "colors": ["IVORY", "ASH GREY"],
        "price": 78000,
    },
    {
        "seedKey": "rk:anamika:ck-36",
        "collectionSlug": "collections-of-anamika",
        "displayOrder": 7,
        "name": "CK-36",
        "sku": "CK-36",
        "slug": "ck-36",
        "description": "DRAPED SARI WITH A GLASS BEADS,CRYSTALS AND OSTRICH FEATHER BORDER TEAMED WITH A HEAVILY EMBROIDERED BLOUSE AND PANT SET",
        "colors": ["DUSTY IVORY", "BLACK", "ASH BLUE"],
        "price": 78000,
    },
    {
        "seedKey": "rk:anamika:ck-17",
        "collectionSlug": "collections-of-anamika",
        "displayOrder": 8,
        "name": "CK-17",
        "sku": "CK-17",
        "slug": "ck-17",
        "description": "HEAVY EMBROIDERED VICTORIAN LONG JACKET WITH DRAPPED SAREE WITH A MATCHING BORDER AND BUSTIER",
        "colors": ["LILAC"],
        "price": 158000,
    },
    {
        "seedKey": "rk:anamika:ck-49",
        "collectionSlug": "collections-of-anamika",
        "displayOrder": 9,
        "name": "CK-49",
        "sku": "CK-49",
        "slug": "ck-49",
        "description": "HEAVY EMBROIDERED BUSTIER TEAMED WITH CUTDANA EMBROIDERY SHARARA WITH FREE FLOWING LONG CAPE",
        "colors": ["IVORY"],
        "price": 88000,
    },
    {
        "seedKey": "rk:anamika:ck-50",
        "collectionSlug": "collections-of-anamika",
        "displayOrder": 10,
        "name": "CK-50",
        "sku": "CK-50",
        "slug": "ck-50",
        "description": "HEAVY EMBROIDERED SLEEVELESS KURTA WITH EMBROIDERED SHARARA WITH DUPPATTA",
        "colors": ["POWDER PINK"],
        "price": 128000,
    },
    {
        "seedKey": "rk:anamika:ck-51",
        "collectionSlug": "collections-of-anamika",
        "displayOrder": 11,
        "name": "CK-51",
        "sku": "CK-51",
        "slug": "ck-51",
        "description": "HEAVY EMBROIDERED SLEEVELESS KURTA WITH EMBROIDERED SHARARA WITH DUPPATTA",
        "colors": ["ASH BLUE"],
        "price": 138000,
    },
    {
        "seedKey": "rk:anamika:ck-53",
        "collectionSlug": "collections-of-anamika",
        "displayOrder": 12,
        "name": "CK-53",
        "sku": "CK-53",
        "slug": "ck-53",
        "description": "DRAPED GOWN ALONG WITH A HEAVY EMBROIDEY CAPE AND PEARL BORDER ALL AROUND",
        "colors": ["DUSTY IVORY", "ASH BLUE", "BLACK"],
        "price": 68000,
    },
    {
        "seedKey": "rk:anamika:ck-10a",
        "collectionSlug": "collections-of-anamika",
        "displayOrder": 13,
        "name": "CK-10A",
        "sku": "CK-10A",
        "slug": "ck-10a",
        "description": "HEAVY PEARL SHARARA WITH A HEAVILY BORDER TEAMED WITH HEAVY JACKET WITH FLOWER EMBROIDERY AND BRATTLE TO GO",
        "colors": ["LILAC"],
        "price": 148000,
    },
    {
        "seedKey": "rk:anamika:ck-64",
        "collectionSlug": "collections-of-anamika",
        "displayOrder": 14,
        "name": "CK-64",
        "sku": "CK-64",
        "slug": "ck-64",
        "description": "TAUPE HEAVILY EMBROIDERED JACKET WITH BRALETTE TEAMED WITH BOX PLEAT PALLAZO",
        "colors": ["Taupe", "Ash grey"],
        "price": 85000,
    },
    {
        "seedKey": "rk:anamika:ck-63",
        "collectionSlug": "collections-of-anamika",
        "displayOrder": 15,
        "name": "CK-63",
        "sku": "CK-63",
        "slug": "ck-63",
        "description": "HEAVY EMBROIDERED JACKET WITH INTRICATE FLORAL PATTERNS WITH DELICATE WORK ON BRALETTE TEAMED UP WITH GRACEFUL PLEATED PALLAZO",
        "colors": ["Ivory"],
        "price": 98000,
    },
    {
        "seedKey": "rk:anamika:ck-62",
        "collectionSlug": "collections-of-anamika",
        "displayOrder": 16,
        "name": "CK-62",
        "sku": "CK-62",
        "slug": "ck-62",
        "description": "A HEAVILY EMBROIDERED JACKET WITH INTRICATE WORK PAIRED WITH EMBLISED BRALETTE WITH STATEMENT DRAPE SKIRT",
        "colors": ["Ivory"],
        "price": 85000,
    },
)

ANAMIKA_PRODUCT_SEEDS = tuple(
    {
        **seed,
        "sizes": list(STANDARD_SIZES),
        "stock": 0,
        "availability": "sold_out",
        "taxInclusive": True,
        "mrpIncludesGst": True,
        "category": "Couture",
        "media": [],
        "customSizeConfig": {
            "enabled": True,
            "fields": list(DEFAULT_CUSTOM_SIZE_FIELDS),
            "label": "Want a custom size?",
            "unit": "in",
        },
    }
    for seed in ANAMIKA_PRODUCT_SEEDS
)

RUNWAY_PRODUCT_SEEDS = (
    {
        "seedKey": "rk:runway:lfw:01",
        "collectionSlug": "lakme",
        "displayOrder": 1,
        "name": "Espiritu Libre — Look 01",
        "sku": "RW-LFW-01",
        "slug": "espiritu-libre-lfw-01",
        "price": None,
        "availability": "custom_order",
        "category": "Runway",
        "description": "Espiritu Libre / Lakme runway collection.",
        "media": [
            "https://res.cloudinary.com/fm1bwbrd/image/upload/v1786697015/_1S34432_compressed_ulz3dr.jpg",
            "https://res.cloudinary.com/fm1bwbrd/image/upload/v1786697039/_1S34516_compressed_xskfsm.jpg",
        ],
    },
    {
        "seedKey": "rk:runway:lfw:02",
        "collectionSlug": "lakme",
        "displayOrder": 2,
        "name": "Espiritu Libre — Look 02",
        "sku": "RW-LFW-02",
        "slug": "espiritu-libre-lfw-02",
        "price": None,
        "availability": "custom_order",
        "category": "Runway",
        "description": "Espiritu Libre / Lakme runway collection.",
        "media": [
            "https://res.cloudinary.com/fm1bwbrd/image/upload/v1786697021/_1S33855_compressed_lr3gwx.jpg",
            "https://res.cloudinary.com/fm1bwbrd/image/upload/v1786697076/_1S33878_compressed_bzddji.jpg",
        ],
    },
    {
        "seedKey": "rk:runway:lfw:03",
        "collectionSlug": "lakme",
        "displayOrder": 3,
        "name": "Espiritu Libre — Look 03",
        "sku": "RW-LFW-03",
        "slug": "espiritu-libre-lfw-03",
        "price": None,
        "availability": "custom_order",
        "category": "Runway",
        "description": "Espiritu Libre / Lakme runway collection.",
        "media": [
            "https://res.cloudinary.com/fm1bwbrd/image/upload/v1786697024/_1S34221_compressed_wvzmtz.jpg",
            "https://res.cloudinary.com/fm1bwbrd/image/upload/v1786697079/_1S34233_compressed_ukmkk9.jpg",
        ],
    },
    {
        "seedKey": "rk:runway:lfw:04",
        "collectionSlug": "lakme",
        "displayOrder": 4,
        "name": "Espiritu Libre — Look 04",
        "sku": "RW-LFW-04",
        "slug": "espiritu-libre-lfw-04",
        "price": None,
        "availability": "custom_order",
        "category": "Runway",
        "description": "Espiritu Libre / Lakme runway collection.",
        "media": [
            "https://res.cloudinary.com/fm1bwbrd/image/upload/v1786697056/_1S34337_compressed_ajwtau.jpg",
            "https://res.cloudinary.com/fm1bwbrd/image/upload/v1786697076/_1S34348_compressed_x8pbfd.jpg",
        ],
    },
    {
        "seedKey": "rk:runway:lfw:05",
        "collectionSlug": "lakme",
        "displayOrder": 5,
        "name": "Espiritu Libre — Look 05",
        "sku": "RW-LFW-05",
        "slug": "espiritu-libre-lfw-05",
        "price": None,
        "availability": "custom_order",
        "category": "Runway",
        "description": "Espiritu Libre / Lakme runway collection.",
        "media": [
            "https://res.cloudinary.com/fm1bwbrd/image/upload/v1786697046/_1S33962_compressed_x9grdb.jpg",
            "https://res.cloudinary.com/fm1bwbrd/image/upload/v1786696579/_1S33936_orsreo.jpg",
        ],
    },
    {
        "seedKey": "rk:runway:lfw:06",
        "collectionSlug": "lakme",
        "displayOrder": 6,
        "name": "Espiritu Libre — Look 06",
        "sku": "RW-LFW-06",
        "slug": "espiritu-libre-lfw-06",
        "price": None,
        "availability": "custom_order",
        "category": "Runway",
        "description": "Espiritu Libre / Lakme runway collection.",
        "media": [
            "https://res.cloudinary.com/fm1bwbrd/image/upload/v1786696587/_1S33978_qiktw7.jpg",
            "https://res.cloudinary.com/fm1bwbrd/image/upload/v1786696587/_1S33978_qiktw7.jpg",
        ],
    },
)

PRODUCT_SEEDS = CORE_PRODUCT_SEEDS + HASTAKALA_PRODUCT_SEEDS + ANAMIKA_PRODUCT_SEEDS + RUNWAY_PRODUCT_SEEDS + AAKAAR_PRODUCT_SEEDS


def _product_seed_document(seed: dict, now: datetime) -> dict:
    """Build one canonical product document from a catalogue seed."""
    sizes = [str(size).strip().upper() for size in seed.get("sizes", []) if str(size).strip()]
    colors = [str(color).strip() for color in seed.get("colors", []) if str(color).strip()]
    if not colors and str(seed.get("color") or "").strip():
        colors = [str(seed["color"]).strip()]
    size_inventory = [{"size": size, "stock": 0, "enabled": True} for size in sizes]
    size_configured = bool(size_inventory)
    stock = max(0, int(seed.get("stock") or 0))
    tax_inclusive = bool(seed.get("taxInclusive") or seed.get("mrpIncludesGst"))
    document = {
        "name": seed["name"],
        "styleCode": str(seed.get("styleCode") or "").strip(),
        "style": str(seed.get("style") or "").strip(),
        "sku": seed["sku"],
        "price": seed["price"],
        "currency": "INR",
        "stock": sum(item["stock"] for item in size_inventory) if size_configured else stock,
        "unallocatedStock": 0 if size_configured else stock,
        "sizeInventoryConfigured": size_configured,
        "sizeSystemEnabled": size_configured,
        "sizeInventory": size_inventory,
        "availability": str(seed.get("availability") or "custom_order"),
        "status": "active",
        "description": str(seed.get("description") or ""),
        "category": str(seed.get("category") or ""),
        "media": list(seed.get("media") or []),
        "attributes": {
            "sizes": sizes,
            "colors": colors,
            "fabric": "",
            "occasion": "",
            "gender": "",
            "material": "",
            "customizationInformation": "",
        },
        "seedKey": seed["seedKey"],
        "taxInclusive": tax_inclusive,
        "mrpIncludesGst": tax_inclusive,
        "isDummy": False,
        "isActive": True,
        "createdAt": now,
        "updatedAt": now,
    }
    if str(seed.get("slug") or "").strip():
        document["slug"] = str(seed["slug"]).strip()
    if isinstance(seed.get("customSizeConfig"), dict):
        document["customSizeConfig"] = {
            **seed["customSizeConfig"],
            "fields": list(seed["customSizeConfig"].get("fields") or []),
        }
    if seed.get("collectionSlug") == "collections-of-anamika":
        document["anamikaSeedVersion"] = 1
    if seed.get("collectionSlug") == "collections-of-hasthkala":
        document["hastakalaSeedVersion"] = 1
    if seed.get("collectionSlug") == AAKAAR_COLLECTION_SEED["slug"]:
        document["aakaarSeedVersion"] = 1
    collection_hint = {"slug": seed.get("collectionSlug"), "name": str(seed.get("collectionSlug") or "").removeprefix("collections-of-")}
    document.update(build_product_variants(document, [collection_hint]))
    return document


def _json_value(value):
    return serialize_json_value(value)


def is_excluded_collection(collection: dict | None = None, slug: str = "") -> bool:
    collection = collection or {}
    candidate_slug = str(slug or collection.get("slug") or "").strip().lower()
    return candidate_slug in EXCLUDED_COLLECTION_SLUGS


def is_runway_collection(collection: dict | None) -> bool:
    """Return whether a collection is explicitly identified as Runway."""
    collection = collection or {}
    for value in (collection.get("collectionType"), collection.get("name"), collection.get("slug"), collection.get("status")):
        tokens = str(value or "").strip().lower().replace("_", "-").replace(" ", "-").split("-")
        if "runway" in tokens or "lfw" in tokens:
            return True
    identity = "-".join(str(collection.get(key) or "").strip().lower().replace("_", "-").replace(" ", "-") for key in ("name", "slug"))
    if "espiritu" in identity.split("-") and "libre" in identity.split("-"):
        return True
    return False


def collection_hero(collection: dict) -> dict:
    """Return a normalized, backwards-compatible hero configuration."""
    configured = collection.get("hero") if isinstance(collection.get("hero"), dict) else {}
    fallback_image = str((configured["image"] if "image" in configured else collection.get("heroImage")) or "").strip()
    hero_type = str(configured.get("type") or "image").lower()
    layout = str(configured.get("layout") or "media_dominant").lower()
    images = []
    for position, raw in enumerate(configured.get("images") or []):
        if not isinstance(raw, dict):
            continue
        image = str(raw.get("image") or "").strip()
        if not image:
            continue
        mobile_image = str(raw.get("mobileImage") or "").strip()
        supplied_id = str(raw.get("id") or "").strip()
        slide_id = supplied_id if re.fullmatch(r"[A-Za-z0-9_-]{1,80}", supplied_id) else sha256(f"{image}|{mobile_image}".encode()).hexdigest()[:16]
        images.append({
            "id": slide_id,
            "image": image,
            "mobileImage": mobile_image,
            "alt": str(raw.get("alt") or "").strip()[:240],
            "desktopObjectPosition": str(raw.get("desktopObjectPosition") or "center center").strip(),
            "mobileObjectPosition": str(raw.get("mobileObjectPosition") or raw.get("desktopObjectPosition") or "center center").strip(),
            "position": position,
        })
    return {
        "type": hero_type if hero_type in COLLECTION_HERO_TYPES else "image",
        "image": fallback_image,
        "video": str(configured.get("video") or "").strip(),
        "poster": str((configured["poster"] if "poster" in configured else fallback_image) or "").strip(),
        "mobileImage": str(configured.get("mobileImage") or "").strip(),
        "mobileVideo": str(configured.get("mobileVideo") or "").strip(),
        "layout": layout if layout in COLLECTION_HERO_LAYOUTS else "media_dominant",
        "label": str(configured.get("label") or "The Collection").strip(),
        "ctaLabel": str(configured.get("ctaLabel") or "Explore Collection").strip(),
        "images": images,
    }


def collection_image_url(collection: dict, source: str, slot: str = "desktop") -> str:
    """Return a browser-safe collection image URL without exposing WorkDrive links."""
    value = str(source or "").strip()
    parsed = urlparse(value)
    if parsed.hostname in {"workdrive.zoho.in", "workdrive.zohoexternal.in"}:
        slug = str(collection.get("slug") or "").strip()
        version = sha256(value.encode()).hexdigest()[:12]
        return f"/api/catalog/collections/{slug}/hero-image/{slot}?v={version}" if slug else ""
    return value


def collection_cover_image_url(collection: dict, source: str) -> str:
    """Return a browser-safe cover URL without coupling it to hero media."""
    value = str(source or "").strip()
    parsed = urlparse(value)
    if parsed.hostname in {"workdrive.zoho.in", "workdrive.zohoexternal.in"}:
        slug = str(collection.get("slug") or "").strip()
        version = sha256(value.encode()).hexdigest()[:12]
        return f"/api/catalog/collections/{slug}/cover-image?v={version}" if slug else ""
    return value


def collection_cover_source(collection: dict) -> str:
    """Use a dedicated cover when configured, otherwise preserve legacy records."""
    if "coverImage" in collection:
        return str(collection.get("coverImage") or "").strip()
    return str(collection.get("heroImage") or collection_hero(collection)["image"] or "").strip()


def public_collection_hero(collection: dict) -> dict:
    hero = collection_hero(collection)
    hero["image"] = collection_image_url(collection, hero["image"], "desktop")
    hero["poster"] = collection_image_url(collection, hero["poster"], "poster")
    hero["mobileImage"] = collection_image_url(collection, hero["mobileImage"], "mobile")
    slug = str(collection.get("slug") or "").strip()
    for slide in hero["images"]:
        if urlparse(slide["image"]).hostname in {"workdrive.zoho.in", "workdrive.zohoexternal.in"}:
            version = sha256(slide["image"].encode()).hexdigest()[:12]
            slide["image"] = f"/api/catalog/collections/{slug}/hero-images/{slide['id']}/desktop?v={version}"
        if urlparse(slide["mobileImage"]).hostname in {"workdrive.zoho.in", "workdrive.zohoexternal.in"}:
            version = sha256(slide["mobileImage"].encode()).hexdigest()[:12]
            slide["mobileImage"] = f"/api/catalog/collections/{slug}/hero-images/{slide['id']}/mobile?v={version}"
    return hero


def ensure_catalog_seed(db) -> None:
    """Run catalog compatibility migrations and ensure catalog collections exist.

    Product fixtures are intentionally not created during application startup.
    Products must enter the catalog through an explicit product/import workflow
    or the catalog.sync.v1 receiver.
    """
    now = datetime.now(timezone.utc)
    ensure_catalog_indexes(db)
    try:
        db.products.create_index("variants.sku", unique=True, sparse=True)
    except OperationFailure:
        # Existing catalogues are reconciled below. A conflicting historical
        # index or duplicate should not prevent the storefront from starting.
        pass
    try:
        db.products.create_index("seedKey", unique=True, sparse=True)
    except OperationFailure as error:
        # Older deployments can already have this key indexed with different
        # options. Seeding remains idempotent via seedKey even without changing
        # that existing index in place.
        if error.code not in {85, 86}:
            raise

    # Preserve the legacy numeric stock as explicitly unallocated stock. Do
    # not invent per-size quantities during migration; staff can allocate the
    # quantity to XS/S/M/L/XL when the product is ready for size inventory.
    # The explicit configuration flag is backfilled from the old flag only;
    # missing size data always remains legacy inventory.
    for product in db.products.find({}, {"stock": 1, "sizeInventory": 1, "sizeSystemEnabled": 1, "sizeInventoryConfigured": 1, "unallocatedStock": 1}):
        try:
            legacy_stock = max(0, int(product.get("stock") or 0))
        except (TypeError, ValueError):
            legacy_stock = 0
        size_inventory = product.get("sizeInventory") if isinstance(product.get("sizeInventory"), list) else []
        allocated = sum(max(0, int(item.get("stock") or 0)) for item in size_inventory if isinstance(item, dict))
        configured = bool(product.get("sizeInventoryConfigured")) if "sizeInventoryConfigured" in product else bool(product.get("sizeSystemEnabled")) if "sizeSystemEnabled" in product else bool(size_inventory)
        updates = {
            "sizeInventoryConfigured": configured,
            "sizeSystemEnabled": configured,
        }
        if configured:
            # Configured stock is derived from the size quantities. Never
            # overwrite the existing product stock during migration; only
            # preserve the remainder for the admin to allocate explicitly.
            updates["unallocatedStock"] = max(0, legacy_stock - allocated) if "unallocatedStock" not in product else max(0, int(product.get("unallocatedStock") or 0))
        else:
            updates["unallocatedStock"] = legacy_stock
        if all(product.get(key) == value for key, value in updates.items()):
            continue
        db.products.update_one(
            {"_id": product["_id"]},
            {"$set": updates},
        )

    # Collection entries are references, not a second product store. Convert
    # older string references to ObjectIds and remove only references whose
    # product was actually deleted. This prevents a stale collection entry
    # from producing a product URL that can never resolve.
    for collection in db.collections.find({}, {"productRefs": 1}):
        refs = collection.get("productRefs") or []
        normalized_refs = []
        changed = False
        for ref in refs:
            if not isinstance(ref, dict):
                changed = True
                continue
            raw_product_id = ref.get("productId")
            product_id = raw_product_id if isinstance(raw_product_id, ObjectId) else ObjectId(str(raw_product_id)) if ObjectId.is_valid(str(raw_product_id or "")) else None
            if not product_id or not db.products.find_one({"_id": product_id}, {"_id": 1}):
                changed = True
                continue
            if product_id != raw_product_id:
                changed = True
            normalized_refs.append({**ref, "productId": product_id})
        if changed:
            db.collections.update_one({"_id": collection["_id"]}, {"$set": {"productRefs": normalized_refs}})

    for position, seed in enumerate(NORMAL_COLLECTIONS, start=1):
        collection = db.collections.find_one({"slug": seed["slug"]})
        if not collection:
            hero = {
                "type": "image",
                "image": seed["heroImage"],
                "video": "",
                "poster": seed["heroImage"],
                "mobileImage": "",
                "mobileVideo": "",
                "layout": seed["heroLayout"],
                "label": "The Collection",
                "ctaLabel": "Explore Collection",
            }
            result = db.collections.insert_one({
                "name": seed["name"],
                "slug": seed["slug"],
                "status": "collection",
                "taxInclusive": bool(seed.get("taxInclusive")),
                "description": seed["description"],
                "heroImage": seed["heroImage"],
                "hero": hero,
                "displayOrder": position,
                "productRefs": [],
                "createdAt": now,
                "updatedAt": now,
                "isActive": True,
                "seeded": True,
            })
            collection = db.collections.find_one({"_id": result.inserted_id})
        else:
            collection_updates = {}
            if collection.get("displayOrder") != position:
                collection_updates["displayOrder"] = position
            if "taxInclusive" in seed and collection.get("taxInclusive") != bool(seed["taxInclusive"]):
                collection_updates["taxInclusive"] = bool(seed["taxInclusive"])
            if not isinstance(collection.get("hero"), dict):
                collection_updates["hero"] = {
                    "type": "image",
                    "image": collection.get("heroImage") or seed["heroImage"],
                    "video": "",
                    "poster": collection.get("heroImage") or seed["heroImage"],
                    "mobileImage": "",
                    "mobileVideo": "",
                    "layout": seed["heroLayout"],
                    "label": "The Collection",
                    "ctaLabel": "Explore Collection",
                }
            if collection_updates:
                db.collections.update_one({"_id": collection["_id"]}, {"$set": collection_updates})
                collection.update(collection_updates)
    aakaar_collection = db.collections.find_one({"slug": AAKAAR_COLLECTION_SEED["slug"]})
    if not aakaar_collection:
        aakaar_hero = {
            "type": "image",
            "image": AAKAAR_COLLECTION_SEED["heroImage"],
            "video": "",
            "poster": AAKAAR_COLLECTION_SEED["heroImage"],
            "mobileImage": "",
            "mobileVideo": "",
            "layout": "full_bleed",
            "label": "AAKAAR",
            "ctaLabel": "View more",
        }
        result = db.collections.insert_one({
            **AAKAAR_COLLECTION_SEED,
            "status": "collection",
            "collectionType": "standard",
            "taxInclusive": False,
            "hero": aakaar_hero,
            "displayOrder": 1,
            "productRefs": [],
            "createdAt": now,
            "updatedAt": now,
            "isActive": True,
            "seeded": True,
        })
        aakaar_collection = db.collections.find_one({"_id": result.inserted_id})
    else:
        collection_updates = {}
        if not str(aakaar_collection.get("name") or "").strip():
            collection_updates["name"] = AAKAAR_COLLECTION_SEED["name"]
        if aakaar_collection.get("collectionType") != "standard":
            collection_updates["collectionType"] = "standard"
        if collection_updates:
            collection_updates["updatedAt"] = now
            db.collections.update_one({"_id": aakaar_collection["_id"]}, {"$set": collection_updates})
            aakaar_collection.update(collection_updates)

    runway_collection = db.collections.find_one({"slug": RUNWAY_COLLECTION_SEED["slug"]})
    if not runway_collection:
        # Migrate databases created before Lakme became the persisted
        # collection name. Keeping the existing document preserves its
        # product references and editorial fields.
        legacy_runway_collection = db.collections.find_one({"slug": "espiritu-libre-lfw"})
        if legacy_runway_collection:
            db.collections.update_one(
                {"_id": legacy_runway_collection["_id"]},
                {
                    "$set": {
                        "name": RUNWAY_COLLECTION_SEED["name"],
                        "slug": RUNWAY_COLLECTION_SEED["slug"],
                        "collectionType": "runway",
                        "updatedAt": now,
                    }
                },
            )
            runway_collection = db.collections.find_one({"_id": legacy_runway_collection["_id"]})
    if not runway_collection:
        runway_hero = {
            "type": "image",
            "image": RUNWAY_COLLECTION_SEED["heroImage"],
            "video": "",
            "poster": RUNWAY_COLLECTION_SEED["heroImage"],
            "mobileImage": "",
            "mobileVideo": "",
            "layout": "full_bleed",
            "label": "Runway collection",
            "ctaLabel": "Explore runway collection",
        }
        result = db.collections.insert_one({
            **RUNWAY_COLLECTION_SEED,
            "status": "collection",
            "collectionType": "runway",
            "hero": runway_hero,
            "displayOrder": len(NORMAL_COLLECTIONS) + 1,
            "productRefs": [],
            "createdAt": now,
            "updatedAt": now,
            "isActive": True,
            "seeded": True,
        })
        runway_collection = db.collections.find_one({"_id": result.inserted_id})
    else:
        collection_updates = {}
        if runway_collection.get("name") != RUNWAY_COLLECTION_SEED["name"]:
            collection_updates["name"] = RUNWAY_COLLECTION_SEED["name"]
        if runway_collection.get("collectionType") != "runway":
            collection_updates["collectionType"] = "runway"
        if collection_updates:
            collection_updates["updatedAt"] = now
            db.collections.update_one({"_id": runway_collection["_id"]}, {"$set": collection_updates})
            runway_collection.update(collection_updates)

    # Backfill the nested colour-SKU architecture once for every existing
    # product. Subsequent Admin/Staff changes reconcile an individual product.
    for product in db.products.find({
        "status": {"$ne": "archived"},
        "$or": [
            {"variantSchemaVersion": {"$ne": VARIANT_SCHEMA_VERSION}},
            {"variants": {"$exists": False}},
        ],
    }):
        sync_product_variants(db, product)

    # One-time correction for the current catalogue: legacy zero-inventory
    # records were previously represented as sold_out. Preserve every stock
    # quantity, but make the explicit variant status ACTIVE unless an Admin
    # had already marked that variant REMOVE. The marker prevents this
    # compatibility migration from undoing future Admin INACTIVE changes.
    if not db.catalog_migrations.find_one({"_id": VARIANT_STATUS_MIGRATION}):
        for product in db.products.find({"status": {"$ne": "archived"}}):
            variants = [dict(item) for item in product.get("variants", []) if isinstance(item, dict)]
            if not variants:
                continue
            changed = False
            has_visible_variant = False
            for variant in variants:
                if str(variant.get("status") or "").lower() != "remove":
                    has_visible_variant = True
                    if variant.get("status") != "active":
                        variant["status"] = "active"
                        changed = True
            if has_visible_variant and product.get("availability") != "in_stock":
                changed = True
            if changed:
                db.products.update_one(
                    {"_id": product["_id"]},
                    {"$set": {"variants": variants, "availability": "in_stock", "updatedAt": now}},
                )
        db.catalog_migrations.update_one(
            {"_id": VARIANT_STATUS_MIGRATION},
            {"$set": {"completedAt": now}},
            upsert=True,
        )


def ensure_catalog_seed_once(db) -> None:
    """Run the compatibility seed at most once for each live DB handle.

    The seed is retained for older deployments and local databases, but it is
    not request work. PyMongo already reuses the application-level client;
    this guard keeps the public collection endpoint from recreating indexes,
    scanning products, and normalising references on every visit.
    """
    database_key = (id(getattr(db, "client", db)), str(getattr(db, "name", "")))
    if database_key in _catalog_seeded_database_keys:
        return
    with _catalog_seed_lock:
        if database_key in _catalog_seeded_database_keys:
            return
        ensure_catalog_seed(db)
        _catalog_seeded_database_keys.add(database_key)


def collection_document(db, slug: str, projection: dict | None = None) -> dict | None:
    collection = db.collections.find_one({"slug": slug}, projection) if projection is not None else db.collections.find_one({"slug": slug})
    return None if is_excluded_collection(collection, slug) else collection


def product_document(db, identifier: str) -> dict | None:
    """Resolve the canonical public product id, with slug compatibility."""
    filters = {"status": {"$ne": "archived"}, "isActive": {"$ne": False}}
    if ObjectId.is_valid(identifier):
        product = db.products.find_one({"_id": ObjectId(identifier), **filters})
        if product:
            return product
    return db.products.find_one({"slug": str(identifier).strip(), **filters})


def product_is_runway(db, product_id: ObjectId) -> bool:
    """Resolve Runway eligibility from collection membership, never product copy."""
    collections = db.collections.find(
        {"productRefs.productId": product_id},
        {"collectionType": 1, "name": 1, "slug": 1, "status": 1},
    )
    return any(is_runway_collection(collection) for collection in collections)


def _product_matches_collection_filters(product: dict, *, style: str = "", colour: str = "") -> bool:
    if style and str(product.get("style") or "").strip().casefold() != style.strip().casefold():
        return False
    if colour:
        attributes = product.get("attributes") if isinstance(product.get("attributes"), dict) else {}
        values = attributes.get("colors") if isinstance(attributes.get("colors"), list) else [attributes.get("color")]
        if not any(str(value or "").strip().casefold() == colour.strip().casefold() for value in values):
            return False
    return True


def collection_product_documents(
    db,
    collection: dict,
    projection: dict | None = None,
    limit: int | None = None,
    offset: int = 0,
    *,
    style: str = "",
    colour: str = "",
) -> list[tuple[dict, int]]:
    refs = []
    for reference in collection.get("productRefs") or []:
        if not isinstance(reference, dict):
            continue
        raw_id = reference.get("productId")
        if ObjectId.is_valid(str(raw_id or "")):
            refs.append({**reference, "productId": ObjectId(str(raw_id))})
    refs.sort(key=collection_product_ref_sort_key)
    # Read legacy string identities without requiring a seed/migration write.
    # Keep the first canonical occurrence in collection display order.
    seen = set()
    unique_refs = []
    for ref in refs:
        if ref["productId"] not in seen:
            seen.add(ref["productId"])
            unique_refs.append(ref)
    refs = unique_refs
    product_ids = [ref["productId"] for ref in refs]
    products = {product["_id"]: product for product in db.products.find({"_id": {"$in": product_ids}}, projection)} if product_ids else {}
    matched = [
        (products[ref["productId"]], collection_product_ref_order(ref)[1])
        for ref in refs
        if ref["productId"] in products and _product_matches_collection_filters(products[ref["productId"]], style=style, colour=colour)
    ]
    matched = matched[max(0, offset):]
    if limit is not None:
        matched = matched[:max(0, limit)]
    return matched


def collection_product_count(db, collection: dict, *, style: str = "", colour: str = "") -> int:
    """Count only products the storefront can actually render for this collection."""
    return sum(
        1
        for product, _order in collection_product_documents(db, collection, style=style, colour=colour)
        if product.get("status") != "archived"
        and product.get("isActive") is not False
        and product_has_visible_variants(product)
    )


def _safe_public_image_url(value: object) -> str | None:
    """Return browser-renderable image URLs without exposing WorkDrive permalinks."""
    url = str(value or "").strip()
    if not url:
        return None
    if url.startswith("/") and not url.startswith("//"):
        return url
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return None
    if parsed.hostname in {"workdrive.zoho.in", "workdrive.zohoexternal.in"}:
        return None
    return url


def public_media_version(product_id: object, media_id: object, media: dict) -> str:
    """Version a safe proxy URL from relationship identity and provider source."""
    source = str(media.get("permalink") or media.get("secure_url") or media.get("url") or media.get("public_id") or "")
    value = f"{product_id}:{media_id}:{source}".encode("utf-8")
    return sha256(value).hexdigest()[:16]


def public_catalog_media(product: dict) -> list[dict]:
    """Expose structured media identity while resolving only safe display URLs."""
    product_id = str(product.get("_id") or "")
    records = []
    for item in product.get("catalogMedia") or []:
        if not isinstance(item, dict):
            continue
        media_id = str(item.get("media_id") or item.get("id") or "").strip()
        provider = str(item.get("provider") or "").strip().lower()
        if not media_id or provider not in {"cloudinary", "zoho_workdrive"}:
            continue
        record = {
            key: _json_value(item[key])
            for key in (
                "media_id", "id", "provider", "owner_system", "public_id", "position", "variant_id", "colour_slug", "colour",
                "is_primary", "is_hover", "alt_text", "description", "asset_folder", "view", "type",
                "variant_id", "colour_slug", "colour",
            )
            if item.get(key) is not None
        }
        record["media_id"] = media_id
        if item.get("is_primary") is not None or item.get("is_main") is not None:
            record["is_primary"] = bool(item.get("is_primary") or item.get("is_main"))
        if item.get("is_hover") is not None:
            record["is_hover"] = bool(item.get("is_hover"))
        if provider == "cloudinary":
            render_url = _safe_public_image_url(item.get("secure_url") or item.get("url"))
        else:
            permalink = str(item.get("permalink") or "")
            parsed = urlparse(permalink)
            render_url = (
                f"/api/catalog/products/{product_id}/media/{media_id}?v={public_media_version(product_id, media_id, item)}"
                if product_id
                and parsed.scheme == "https"
                and parsed.hostname in {"workdrive.zoho.in", "workdrive.zohoexternal.in"}
                and parsed.path.startswith("/file/")
                and not parsed.username
                and not parsed.password
                and not parsed.fragment
                else None
            )
        if render_url:
            record["renderUrl"] = render_url
        records.append(record)
    def media_position(item: dict) -> int:
        try:
            return int(item.get("position") or 0)
        except (TypeError, ValueError):
            return 0

    # Position is gallery order; primary is an independent selection and is
    # resolved by the storefront, never by reordering the gallery.
    records.sort(key=lambda item: (media_position(item), item["media_id"]))
    return records


def public_product_media(product: dict, *, selected_variant: dict | None = None, media_limit: int | None = None) -> list[str]:
    """Resolve only the selected gallery, with safe legacy fallback."""
    candidates = []
    selected_id = str((selected_variant or {}).get("id") or "")
    if selected_variant:
        candidates.extend(selected_variant.get("images") or [])
    structured = public_catalog_media(product)
    selected_structured = [item for item in structured if str(item.get("variant_id") or "") == selected_id]
    has_selected_gallery = bool(selected_structured or (selected_variant and selected_variant.get("images")))
    has_any_variant_gallery = any(item.get("variant_id") for item in structured) or any(
        (variant.get("images") or variant.get("imageMeta"))
        for variant in product.get("variants") or []
        if isinstance(variant, dict)
    )
    if not selected_variant or (not has_selected_gallery and not has_any_variant_gallery):
        candidates.extend(product.get("media") or [])
    candidates.extend(
        item.get("renderUrl")
        for item in structured
        if str(item.get("variant_id") or "") == selected_id
        or (not selected_variant and not item.get("variant_id"))
        or (selected_variant and not has_any_variant_gallery and not item.get("variant_id"))
    )
    resolved = []
    for candidate in candidates:
        url = _safe_public_image_url(candidate)
        if url and url not in resolved:
            resolved.append(url)
    return resolved[:media_limit] if media_limit is not None else resolved


def _attach_public_variant_media(variants: list[dict], structured: list[dict]) -> list[dict]:
    """Attach only each variant's browser-safe structured media to that variant."""
    by_variant = {}
    for item in structured:
        variant_id = str(item.get("variant_id") or "")
        render_url = item.get("renderUrl")
        if variant_id and render_url:
            by_variant.setdefault(variant_id, []).append(item)
    for variant in variants:
        items = by_variant.get(str(variant.get("id") or ""), [])
        if items:
            variant["images"] = [item["renderUrl"] for item in items]
            variant["imageMeta"] = [
                {**dict(item), "renderUrl": item["renderUrl"]}
                for item in items
            ]
        else:
            variant["images"] = [url for url in (_safe_public_image_url(value) for value in variant.get("images") or []) if url]
            variant["imageMeta"] = []
    return variants


def product_view(product: dict, *, display_order: int | None = None, media_limit: int | None = None) -> dict:
    public_variants = [public_variant_view(variant, parent_price=product.get("price"), media_limit=media_limit) for variant in visible_variants(product)]
    structured_media = public_catalog_media(product)
    _attach_public_variant_media(public_variants, structured_media)
    selected_variant = next((variant for variant in public_variants if variant["status"] == "active"), None) or (public_variants[0] if public_variants else None)
    configured = bool(selected_variant) or has_size_system(product)
    size_inventory = selected_variant["sizeInventory"] if selected_variant else product_size_inventory(product) if configured else []
    public_attributes = _json_value(product.get("attributes") or {})
    if size_inventory and isinstance(public_attributes, dict) and not public_attributes.get("sizes"):
        public_attributes["sizes"] = [item["size"] for item in size_inventory if item.get("enabled", True)]
    if public_variants and isinstance(public_attributes, dict):
        public_attributes["colors"] = list(dict.fromkeys(normalise_colour(variant["colour"]) for variant in public_variants if variant["colour"]))
    public_stock = selected_variant["stock"] if selected_variant else total_size_stock(product) if configured else product.get("stock")
    stored_availability = str(product.get("availability") or "in_stock").lower()
    # Explicit variant status controls merchandising. Inventory never silently
    # turns an ACTIVE variant into SOLD OUT.
    public_availability = "in_stock" if any(variant["status"] == "active" for variant in public_variants) else "sold_out" if public_variants else stored_availability if stored_availability in PRODUCT_AVAILABILITY else "in_stock"
    tax_inclusive = bool(product.get("taxInclusive") or product.get("mrpIncludesGst"))
    selected_price = selected_variant.get("price") if selected_variant else product.get("price")
    selected_media = public_product_media(product, selected_variant=selected_variant, media_limit=media_limit)
    result = {
        "id": str(product["_id"]),
        "publicId": str(product["_id"]),
        "name": product.get("name"),
        "styleCode": product.get("styleCode") or None,
        "style": product.get("style") or None,
        "productCode": product.get("productCode") or product.get("sku"),
        "parentSku": product.get("sku"),
        "skuPrefix": product.get("skuPrefix"),
        "sku": selected_variant.get("sku") if selected_variant else product.get("sku"),
        "slug": product.get("slug") or str(product["_id"]),
        "status": product.get("status", "draft"),
        "aiTryonEnabled": bool(product.get("aiTryonEnabled", False)),
        "availability": public_availability,
        "price": selected_price,
        "taxInclusive": tax_inclusive,
        "mrpIncludesGst": tax_inclusive,
        "currency": "INR",
        "stock": public_stock,
        "sizeSystemEnabled": configured,
        "sizeInventoryConfigured": configured,
        "sizeInventory": _json_value(size_inventory),
        "unallocatedStock": int(product.get("unallocatedStock") or 0),
        "customSizeConfig": _json_value(product.get("customSizeConfig") or {}),
        "category": product.get("category"),
        "shortDescription": product.get("shortDescription"),
        "description": product.get("description"),
        "media": selected_media,
        "catalogMedia": structured_media,
        "variants": public_variants,
        "attributes": public_attributes,
        "isDummy": bool(product.get("isDummy")),
        "createdAt": _json_value(product.get("createdAt")),
        "updatedAt": _json_value(product.get("updatedAt")),
        "pricing": {
            "baseCurrency": "INR",
            "basePrice": product.get("price"),
            "fxBufferPercent": FX_BUFFER_PERCENT,
        },
    }
    if result["price"] is None:
        result.pop("price")
        result["pricing"].pop("basePrice")
    if display_order is not None:
        result["displayOrder"] = display_order
    from .sales import public_prices
    return public_prices(product, result)


def product_card_view(product: dict, *, display_order: int | None = None, media_limit: int = 2) -> dict:
    """Return only the fields needed by the public collection product grid."""
    variants = [public_variant_view(variant, parent_price=product.get("price"), media_limit=media_limit) for variant in visible_variants(product)]
    structured_media = public_catalog_media(product)
    _attach_public_variant_media(variants, structured_media)
    selected_variant = next((variant for variant in variants if variant["status"] == "active"), None) or (variants[0] if variants else None)
    card_variants = []
    for variant in variants:
        card_variant = {
            key: variant[key]
            for key in ("id", "sku", "colour", "colorHex", "colourRevision", "colourSlug", "images", "imageMeta", "status", "availabilityStatus", "price", "currency", "stock")
            if key in variant
        }
        if variant is selected_variant:
            card_variant["sizes"] = variant.get("sizes") or []
            card_variant["sizeInventory"] = variant.get("sizeInventory") or []
        card_variants.append(card_variant)
    attributes = product.get("attributes") if isinstance(product.get("attributes"), dict) else {}
    colors = list(dict.fromkeys(normalise_colour(variant["colour"]) for variant in variants if variant.get("colour")))
    size_inventory = selected_variant.get("sizeInventory", []) if selected_variant else []
    configured = bool(selected_variant) or has_size_system(product)
    stored_availability = str(product.get("availability") or "in_stock").lower()
    availability = "in_stock" if any(variant["status"] == "active" for variant in variants) else "sold_out" if variants else stored_availability if stored_availability in PRODUCT_AVAILABILITY else "in_stock"
    result = {
        "id": str(product["_id"]),
        "name": product.get("name"),
        "styleCode": product.get("styleCode") or None,
        "style": product.get("style") or None,
        "productCode": product.get("productCode") or product.get("sku"),
        "parentSku": product.get("sku"),
        "sku": selected_variant.get("sku") if selected_variant else product.get("sku"),
        "slug": product.get("slug") or str(product["_id"]),
        "status": product.get("status", "draft"),
        "availability": availability,
        "price": selected_variant.get("price") if selected_variant else product.get("price"),
        "taxInclusive": bool(product.get("taxInclusive") or product.get("mrpIncludesGst")),
        "mrpIncludesGst": bool(product.get("taxInclusive") or product.get("mrpIncludesGst")),
        "currency": "INR",
        "stock": selected_variant.get("stock") if selected_variant else product.get("stock"),
        "sizeSystemEnabled": configured,
        "sizeInventoryConfigured": configured,
        "sizeInventory": _json_value(size_inventory),
        "category": product.get("category"),
        "createdAt": _json_value(product.get("createdAt")),
        "updatedAt": _json_value(product.get("updatedAt")),
        "media": public_product_media(product, selected_variant=selected_variant, media_limit=media_limit),
        "catalogMedia": structured_media,
        "attributes": {
            key: _json_value(attributes[key]) for key in ("sizes", "colors", "color") if key in attributes
        },
        "variants": card_variants,
        "isDummy": bool(product.get("isDummy")),
    }
    if colors:
        result["attributes"]["colors"] = colors
    if result["price"] is None:
        result.pop("price")
    from .sales import public_prices
    return public_prices(product, result)


def public_variant_primary_image(product: dict, variant_id: str) -> str:
    """Use the public catalogue serializer for one exact, active colour gallery."""
    card = product_card_view(product, media_limit=None)
    variant = next(
        (item for item in card["variants"] if item["id"] == variant_id and item["status"] == "active"),
        None,
    )
    if not variant:
        return ""
    images = variant.get("images") or []
    primary = next(
        (item.get("renderUrl") for item in variant.get("imageMeta") or []
         if item.get("is_primary") and item.get("renderUrl") in images),
        None,
    )
    if primary or images:
        return primary or images[0]
    selected = next((item for item in visible_variants(product) if str(item.get("id") or "") == variant_id), None)
    fallback = public_product_media(product, selected_variant=selected) if selected else []
    parent_primary = next(
        (item.get("renderUrl") for item in public_catalog_media(product)
         if not item.get("variant_id") and item.get("is_primary") and item.get("renderUrl") in fallback),
        None,
    )
    return parent_primary or (fallback[0] if fallback else "")


def collection_view(
    db,
    collection: dict,
    *,
    include_products: bool = True,
    product_media_limit: int | None = None,
    product_cards: bool = False,
    product_limit: int | None = None,
    product_offset: int = 0,
    style: str = "",
    colour: str = "",
) -> dict:
    product_projection = STOREFRONT_PRODUCT_PROJECTION if product_cards else None
    product_pairs = [
        (product, order)
        for product, order in collection_product_documents(db, collection, product_projection, product_limit, product_offset, style=style, colour=colour)
        if product.get("status") != "archived" and product.get("isActive") is not False and product_has_visible_variants(product)
    ]
    result = {
        "id": str(collection["_id"]),
        "name": collection.get("name"),
        "slug": collection.get("slug"),
        "status": collection.get("status", "collection"),
        "collectionType": collection.get("collectionType", "standard"),
        "taxInclusive": bool(collection.get("taxInclusive")),
        "description": collection.get("description"),
        "heroImage": collection_cover_image_url(collection, collection_cover_source(collection)),
        "coverImage": collection_cover_image_url(collection, collection_cover_source(collection)),
        "hero": public_collection_hero(collection),
        "season": collection.get("season"),
        "year": collection.get("year"),
        "designerNote": collection.get("designerNote"),
        "collectionNumber": collection.get("collectionNumber"),
        "location": collection.get("location"),
        "campaignInformation": collection.get("campaignInformation"),
        "createdAt": _json_value(collection.get("createdAt")),
        "updatedAt": _json_value(collection.get("updatedAt")),
        "productCount": len(product_pairs),
    }
    if include_products:
        view = product_card_view if product_cards else product_view
        media_limit = product_media_limit if product_media_limit is not None else 2 if product_cards else None
        result["products"] = [
            view(product, display_order=order, media_limit=media_limit)
            for product, order in product_pairs
        ]
        if result["taxInclusive"]:
            for product in result["products"]:
                product["taxInclusive"] = True
                product["mrpIncludesGst"] = True
    return result


def managed_collections(db) -> list[dict]:
    ensure_catalog_seed(db)
    collections = [collection for collection in db.collections.find({}) if not is_excluded_collection(collection)]
    return sorted(collections, key=collection_display_sort_key)


def product_collection_ids(db, product_id: ObjectId) -> list[str]:
    collections = db.collections.find({"productRefs.productId": product_id}, {"_id": 1, "slug": 1, "name": 1})
    return [str(collection["_id"]) for collection in collections if not is_excluded_collection(collection)]


def add_product_reference(db, collection: dict, product_id: ObjectId, display_order: int | None = None) -> bool:
    refs = collection.get("productRefs") or []
    if any(ref.get("productId") == product_id for ref in refs if isinstance(ref, dict)):
        return False
    order = display_order if display_order is not None else max([int(ref.get("displayOrder", 0)) for ref in refs if isinstance(ref, dict)] or [0]) + 1
    db.collections.update_one(
        {"_id": collection["_id"]},
        {"$push": {"productRefs": {"productId": product_id, "displayOrder": order}}, "$set": {"updatedAt": datetime.now(timezone.utc)}},
    )
    return True


def remove_product_reference(db, collection: dict, product_id: ObjectId) -> None:
    db.collections.update_one(
        {"_id": collection["_id"]},
        {"$pull": {"productRefs": {"productId": product_id}}, "$set": {"updatedAt": datetime.now(timezone.utc)}},
    )


def update_product_order(db, collection: dict, product_id: ObjectId, display_order: int) -> bool:
    result = db.collections.update_one(
        {"_id": collection["_id"], "productRefs.productId": product_id},
        {"$set": {"productRefs.$.displayOrder": display_order, "updatedAt": datetime.now(timezone.utc)}},
    )
    return bool(result.matched_count)
