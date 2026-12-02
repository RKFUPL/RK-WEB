"""Colour persistence uses mongomock only; no provider or production calls."""
from copy import deepcopy
from unittest.mock import patch
import pytest
from bson import ObjectId
from test_product_administration import admin_shop
from test_manual_checkout import shop
from app.product_variants import build_product_variants, public_variant_view


def test_product_shades_persist_independently_and_keep_identity(admin_shop):
    db, client, user, product, headers, *_ = admin_shop
    product['name'] = 'Nairika'
    product['variants'][0]['colour'] = 'Hot Pink'
    db.products.replace_one({'_id': product['_id']}, product)
    other = deepcopy(product)
    other['_id'] = ObjectId()
    other['name'] = 'Ruhika'
    db.products.insert_one(other)
    before = deepcopy(product['variants'][0])
    for item, hex_value in [(product, '#e50078'), (other, '#ff3fa1')]:
        url = f"/api/staff/products/{item['_id']}/variants/{before['id']}"
        response = client.patch(url, headers=headers, json={'colorHex': hex_value, 'colourRevision': 0})
        assert response.status_code == 200, response.json
        assert response.json['variant']['colorHex'] == hex_value.upper()
        assert client.get(url, headers=headers).json['colorHex'] == hex_value.upper()
        saved = db.products.find_one({'_id': item['_id']})
        variant = saved['variants'][0]
        for key in ['id', 'sku', 'colour', 'images', 'sizeInventory', 'stock']:
            assert variant[key] == before[key]
        assert public_variant_view(variant)['colorHex'] == hex_value.upper()
        assert build_product_variants(saved)['variants'][0]['colorHex'] == hex_value.upper()
    assert db.products.find_one({'_id': product['_id']})['variants'][0]['colorHex'] == '#E50078'
    assert db.product_colour_history.count_documents({}) == 2


@pytest.mark.parametrize('hex_value', ['pink', '#fff', '#GG0000', '', None])
def test_invalid_hex_never_updates_product(admin_shop, hex_value):
    db, client, _, product, headers, *_ = admin_shop
    before = deepcopy(db.products.find_one({'_id': product['_id']}))
    url = f"/api/staff/products/{product['_id']}/variants/{product['variants'][0]['id']}"
    response = client.patch(url, headers=headers, json={'colorHex': hex_value, 'colourRevision': 0})
    assert response.status_code == 400
    assert db.products.find_one({'_id': product['_id']}) == before


def test_stale_revision_rejected_and_name_is_independent(admin_shop):
    db, client, _, product, headers, *_ = admin_shop
    before = deepcopy(product['variants'][0])
    url = f"/api/staff/products/{product['_id']}/variants/{before['id']}"
    assert client.patch(url, headers=headers, json={'colorHex':'#123456','colour':'My pink Shade','colourRevision':0}).status_code == 200
    response = client.patch(url, headers=headers, json={'colorHex':'#654321','colourRevision':0})
    assert response.status_code == 409
    saved = db.products.find_one({'_id':product['_id']})['variants'][0]
    assert saved['colour'] == 'My pink Shade' and saved['colorHex'] == '#123456'
    assert saved['sku'] == before['sku'] and saved['id'] == before['id']
    assert client.get(url, headers=headers).json['colourRevision'] == 1


def test_legacy_hex_remains_optional(admin_shop):
    _, client, _, product, headers, *_ = admin_shop
    url = f"/api/staff/products/{product['_id']}/variants/{product['variants'][0]['id']}"
    assert client.get(url, headers=headers).json['colorHex'] is None


def test_concurrent_product_update_rejects_colour_write(admin_shop):
    from pymongo.results import UpdateResult
    db, client, _, product, headers, *_ = admin_shop
    before = deepcopy(db.products.find_one({'_id': product['_id']}))
    url = f"/api/staff/products/{product['_id']}/variants/{product['variants'][0]['id']}"
    with patch.object(db.products, 'update_one', return_value=UpdateResult({'n': 0, 'nModified': 0}, True)):
        response = client.patch(url, headers=headers, json={'colorHex':'#123456','colourRevision':0})
    assert response.status_code == 409
    assert db.products.find_one({'_id':product['_id']}) == before
    assert db.product_colour_history.count_documents({}) == 0


def test_creation_retains_product_specific_hex_and_label(admin_shop):
    db, client, _, _, headers, *_ = admin_shop
    response = client.post('/api/staff/resources/products', headers=headers, json={
        'name':'New pink piece','sku':'SYNTHETIC-NEW-PINK','price':1000,'stock':0,'status':'draft',
        'attributes':{'colors':['Hot Pink']}, 'colourOptions':[{'colour':'Hot Pink','colorHex':'#e50078'}]})
    assert response.status_code == 201, response.json
    saved = db.products.find_one({'_id':ObjectId(response.json['item']['id'])})
    assert saved['variants'][0]['colour'] == 'Hot Pink'
    assert saved['variants'][0]['colorHex'] == '#E50078'
    assert response.json['item']['variants'][0]['colorHex'] == '#E50078'


def test_original_sampling_reuses_authorized_workdrive_download(admin_shop):
    from types import SimpleNamespace
    _, client, _, _, headers, *_ = admin_shop
    download = SimpleNamespace(response=SimpleNamespace(content=b'synthetic image',headers={'Content-Type':'image/png'}))
    source = 'https://workdrive.zoho.in/file/45kaa867c2b2ac8014d029e0d6cef5b83bf22'
    with patch('app.blueprints.staff.routes.download_file', return_value=download) as provider:
        response = client.post('/api/staff/collections/image-preview?original=1',headers=headers,json={'url':source})
        assert response.status_code == 200
        assert provider.call_args.kwargs['prefer_preview'] is False
        response = client.post('/api/staff/collections/image-preview?original=1',headers=headers,json={'url':'https://arbitrary.invalid/secret'})
        assert response.status_code == 400
        assert provider.call_count == 1
