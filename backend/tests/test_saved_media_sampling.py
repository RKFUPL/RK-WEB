"""Saved TT media sampling; local database and provider bytes are synthetic."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, patch
import base64
import pytest
from test_product_administration import admin_shop
from test_manual_checkout import shop
from app.workdrive import WorkDriveUnavailable

PNG=base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aX1sAAAAASUVORK5CYII=')

def provider_image(mime='image/png', size=None, chunks=None):
    headers={'Content-Type':mime}
    if size is not None: headers['Content-Length']=str(size)
    return SimpleNamespace(response=SimpleNamespace(headers=headers,content=PNG,iter_content=lambda chunk_size:iter(chunks or [PNG]),close=Mock()))

def attach(db, product):
    records=[dict(media_id=letter*32,provider='zoho_workdrive',variant_id=product['variants'][0]['id'],permalink=f'https://workdrive.zoho.in/file/saved{letter}',alt_text=f'IMG_019{n}.jpeg') for n,letter in enumerate('ab',2)]
    product['catalogMedia']=records
    db.products.replace_one({'_id':product['_id']},product)
    return records

def test_two_existing_images_use_their_own_bytes_without_writing(admin_shop):
    db,client,_,product,headers,*_=admin_shop
    records=attach(db,product);before=deepcopy(db.products.find_one({'_id':product['_id']}))
    with patch('app.blueprints.staff.routes.download_file',side_effect=[provider_image(),provider_image()]) as download:
        for media in records:
            response=client.get(f"/api/staff/products/{product['_id']}/media/{media['media_id']}?sampling=1",headers=headers)
            assert response.status_code==200 and response.data==PNG
            assert response.headers['X-RK-Image-Resolution']=='original'
            assert download.call_args.args[0]==media['permalink']
            assert download.call_args.kwargs['prefer_preview'] is False
    assert db.products.find_one({'_id':product['_id']})==before

def test_visible_gallery_preview_is_reused_when_original_download_is_denied(admin_shop):
    db,client,_,product,headers,*_=admin_shop
    media=attach(db,product)[0]
    with patch('app.blueprints.staff.routes.download_file',side_effect=[WorkDriveUnavailable('Denied original','permission_denied'),provider_image()]) as download:
        response=client.get(f"/api/staff/products/{product['_id']}/media/{media['media_id']}?sampling=1",headers=headers)
    assert response.status_code==200 and response.data==PNG
    assert response.headers['X-RK-Image-Resolution']=='provider-preview'
    assert [call.args[0] for call in download.call_args_list]==[media['permalink'],media['permalink']]
    assert [call.kwargs['prefer_preview'] for call in download.call_args_list]==[False,True]

@pytest.mark.parametrize('suffix',['not-attached','https%3A%2F%2Fevil.invalid%2Fphoto','savedother'])
def test_sampler_rejects_unattached_identifiers(admin_shop,suffix):
    db,client,_,product,headers,*_=admin_shop;attach(db,product)
    with patch('app.blueprints.staff.routes.download_file') as download:
        assert client.get(f"/api/staff/products/{product['_id']}/media/{suffix}?sampling=1",headers=headers).status_code==404
        download.assert_not_called()

@pytest.mark.parametrize('image,status',[(provider_image('video/mp4'),422),(provider_image(size=33*1024*1024),413),(provider_image(chunks=[b'x'*(1024*1024)]*33),413)])
def test_type_and_size_are_validated_and_stream_is_closed(admin_shop,image,status):
    db,client,_,product,headers,*_=admin_shop;media=attach(db,product)[0]
    with patch('app.blueprints.staff.routes.download_file',return_value=image):
        response=client.get(f"/api/staff/products/{product['_id']}/media/{media['media_id']}?sampling=1",headers=headers)
    assert response.status_code==status
    image.response.close.assert_called_once()

def test_provider_failure_is_specific_and_gallery_record_is_retained(admin_shop):
    db,client,_,product,headers,*_=admin_shop;media=attach(db,product)[0]
    with patch('app.blueprints.staff.routes.download_file',side_effect=WorkDriveUnavailable('Denied','permission_denied')):
        response=client.get(f"/api/staff/products/{product['_id']}/media/{media['media_id']}?sampling=1",headers=headers)
    assert response.status_code==503 and response.json['category']=='permission_denied'
    assert 'permission_denied' in response.json['error']
    assert db.products.find_one({'_id':product['_id']})['catalogMedia'][0]==media

def test_sampler_requires_authentication(admin_shop):
    db,client,_,product,_,*_=admin_shop;media=attach(db,product)[0]
    with patch('app.blueprints.staff.routes.download_file') as download:
        assert client.get(f"/api/staff/products/{product['_id']}/media/{media['media_id']}?sampling=1").status_code==401
        download.assert_not_called()


def test_existing_gallery_preview_behavior_is_preserved(admin_shop):
    db,client,_,product,headers,*_=admin_shop;media=attach(db,product)[0]
    with patch('app.blueprints.staff.routes.download_file',return_value=provider_image()) as download:
        response=client.get(f"/api/staff/products/{product['_id']}/media/{media['media_id']}",headers=headers)
    assert response.status_code==200 and response.data==PNG
    assert download.call_args.kwargs['prefer_preview'] is True


def test_original_non_image_download_uses_the_same_saved_gallery_image(admin_shop):
    db,client,_,product,headers,*_=admin_shop;media=attach(db,product)[0]
    original=provider_image('application/octet-stream')
    with patch('app.blueprints.staff.routes.download_file',side_effect=[original,provider_image()]) as download:
        response=client.get(f"/api/staff/products/{product['_id']}/media/{media['media_id']}?sampling=1",headers=headers)
    assert response.status_code==200 and response.data==PNG
    assert response.headers['X-RK-Image-Resolution']=='provider-preview'
    original.response.close.assert_called_once()
    assert download.call_args.args[0]==media['permalink']


def test_external_share_preview_is_identified_as_a_preview(admin_shop):
    db,client,_,product,headers,*_=admin_shop;media=attach(db,product)[0]
    product['catalogMedia'][0]['permalink']='https://workdrive.zohoexternal.in/external/ab123456'
    db.products.replace_one({'_id':product['_id']},product)
    with patch('app.blueprints.staff.routes.download_file',return_value=provider_image()) as download:
        response=client.get(f"/api/staff/products/{product['_id']}/media/{media['media_id']}?sampling=1",headers=headers)
    assert response.status_code==200
    assert response.headers['X-RK-Image-Resolution']=='provider-preview'
    assert download.call_args.kwargs['prefer_preview'] is True
