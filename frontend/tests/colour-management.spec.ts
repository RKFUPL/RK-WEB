import {test, expect, type Page} from '@playwright/test';

const svg = '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="200"><rect width="200" height="200" fill="#123456"/><rect x="200" width="200" height="200" fill="#E50078"/></svg>';
const blue = '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="200"><rect width="400" height="200" fill="#235A9F"/></svg>';
async function adminFixture(page: Page, savedTT = false, cloudinary = false) {
  const product = {id:'synthetic-colour', name:'Nairika fixture', sku:'FIXTURE', styleCode:'FIXTURE', price:1000, status:'active', availability:'in_stock', currency:'INR', attributes:{colors:['Hot Pink']}, media:[] as string[], catalogMedia:[] as Array<{media_id:string;provider:"zoho_workdrive" | "cloudinary";variant_id:string;permalink:string;alt_text:string}>, variants:[{id:'colour:hot-pink', sku:'FIXTURE-HOT-PINK', colour:'Hot Pink', colorHex:'#FF3FA1', colourRevision:0, images:['/pixels.svg','/blue-pixels.svg','https://blocked.invalid/image.jpg'], status:'active', sizes:[], sizeInventory:[], currency:'INR'}]};
  if (savedTT) {
    product.name = 'TT';
    product.variants[0].colour = 'TT';
    product.catalogMedia = ['a','b'].map((letter,index) => ({media_id:letter.repeat(32),provider:'zoho_workdrive',variant_id:'colour:hot-pink',permalink:`https://workdrive.zoho.in/file/saved${letter}`,alt_text:`IMG_019${index+2}.jpeg`}));
    product.media = product.catalogMedia.map(item => item.permalink);
    product.variants[0].images = [...product.media];
  }
  if (cloudinary) {
    const source='https://res.cloudinary.com/fixture/image/upload/v1/pixels.svg';
    product.catalogMedia=[{media_id:'d'.repeat(32),provider:'cloudinary',variant_id:'colour:hot-pink',permalink:source,alt_text:'Cloudinary photograph'}];
    product.variants[0].images=[source];
  }
  const collection = {id:'fixture-collection', name:'Aakaar', slug:'aakaar', status:'active', productCount:1, products:[product], hero:{type:'image',image:'/pixels.svg'}, coverImage:'/pixels.svg'};
  const writes: Record<string, unknown>[] = [];
  await page.addInitScript(() => localStorage.setItem('rk_access_token','synthetic-colour-token'));
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/auth/me') return route.fulfill({json:{user:{id:'synthetic-admin',role:'admin',isActive:true,emailVerified:true,email:'fixture@example.test'}}});
    if (path === '/api/staff/collections/aakaar') return route.fulfill({json:{collection, availableProducts:[],allCollections:[],permissions:['products:manage']}});
    if (path.startsWith('/api/staff/products/synthetic-colour/media/')) {
      expect(route.request().method()).toBe('GET');
      if (new URL(route.request().url()).searchParams.has('sampling')) expect(route.request().headers().authorization).toBe('Bearer synthetic-colour-token');
      return route.fulfill({contentType:'image/svg+xml',headers:{'X-RK-Image-Resolution':'provider-preview'},body:path.endsWith('a'.repeat(32)) ? svg : blue});
    }
    if (path.startsWith('/api/staff/products/synthetic-colour/variants/')) {
      if (route.request().method() === 'PATCH') {const body = route.request().postDataJSON(); writes.push(body); Object.assign(product.variants[0],body,{colourRevision:product.variants[0].colourRevision+1}); return route.fulfill({json:{variant:product.variants[0]}});}
      return route.fulfill({json:{...product.variants[0],imageMeta:savedTT ? product.catalogMedia.map((item,position)=>({...item,id:item.media_id,position,renderUrl:`/api/staff/products/synthetic-colour/media/${item.media_id}`})) : []}});
    }
    return route.fulfill({json:{}});
  });
  await page.route('**/pixels.svg',route => route.fulfill({contentType:'image/svg+xml',body:svg}));
  await page.route('**/blue-pixels.svg',route => route.fulfill({contentType:'image/svg+xml',body:blue}));
  await page.route('**/*',route => ['127.0.0.1','localhost'].includes(new URL(route.request().url()).hostname) ? route.fallback() : route.abort());
  if (cloudinary) await page.route('https://res.cloudinary.com/fixture/**',route => route.fulfill({contentType:'image/svg+xml',headers:{'Access-Control-Allow-Origin':'*'},body:svg}));
  await page.goto('/admin/collections/aakaar');
  await page.getByText(savedTT ? 'TT' : 'Nairika fixture',{exact:true}).first().click();
  await page.getByRole('tab',{name:'Media & galleries',exact:true}).click();
  await expect(page.getByRole('button',{name:'Pick from Image',exact:true})).toBeEnabled();
  return {product,writes};
}
for (const width of [1440,900,390]) {
  test(`source pixel, manual controls and persistence at ${width}px`, async ({page,context},info) => {
    await page.setViewportSize({width,height:1000});
    await context.grantPermissions(['clipboard-read','clipboard-write']);
    const fixture = await adminFixture(page);
    await page.getByRole('button',{name:'Edit Hot Pink colour',exact:true}).click();
    await page.getByRole('button',{name:'Pick from Image',exact:true}).click();
    const image = page.getByAltText('Colour sampling photograph');
    await image.click({position:{x:(await image.boundingBox())!.width*.75,y:144}});
    await expect(page.getByRole('textbox',{name:'Edit colour hex code',exact:true})).toHaveValue('#E50078');
    await expect(page.getByLabel('Selected colour preview')).toHaveCSS('background-color','rgb(229, 0, 120)');
    await page.getByRole('textbox',{name:'Edit colour name',exact:true}).fill('My Hot Pink');
    await page.getByRole('button',{name:'Copy HEX',exact:true}).click();
    expect(await page.evaluate(() => navigator.clipboard.readText())).toBe('#E50078');
    await page.getByRole('button',{name:'Save swatch',exact:true}).click();
    await expect(page.getByText('Colour swatch saved.',{exact:true})).toBeVisible();
    expect(fixture.writes[0]).toMatchObject({colorHex:'#E50078',colour:'My Hot Pink',colourRevision:0});
    expect(fixture.product.variants[0].sku).toBe('FIXTURE-HOT-PINK');
    await page.getByRole('button',{name:'Edit My Hot Pink colour',exact:true}).click();
    await expect(page.getByRole('textbox',{name:'Edit colour hex code',exact:true})).toHaveValue('#E50078');
    await page.getByRole('button',{name:'Choose Manually',exact:true}).click();
    await expect(page.getByLabel('Manual colour',{exact:true})).toBeFocused();
    await page.getByLabel('Manual colour',{exact:true}).fill('#c2185b');
    await expect(page.getByRole('textbox',{name:'Edit colour hex code',exact:true})).toHaveValue('#C2185B');
    await page.getByLabel('Source photograph',{exact:true}).selectOption({index:1});
    await expect(page.getByRole('textbox',{name:'Edit colour name',exact:true})).toHaveValue('My Hot Pink');
    await expect.poll(() => image.evaluate((img: HTMLImageElement) => img.complete && img.naturalWidth)).toBe(400);
    await page.getByRole('button',{name:'Pick from Image',exact:true}).click();
    await image.click({position:{x:(await image.boundingBox())!.width/2,y:144}});
    await expect(page.getByRole('textbox',{name:'Edit colour hex code',exact:true})).toHaveValue('#235A9F');
    await page.screenshot({path:info.outputPath(`eyedropper-${width}.png`),fullPage:true});
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.getByLabel('Manual colour',{exact:true}).scrollIntoViewIfNeeded();
    await page.screenshot({path:info.outputPath(`colour-controls-${width}.png`),fullPage:true});
    await page.getByLabel('Source photograph',{exact:true}).selectOption({index:2});
    await expect(page.getByRole('alert').filter({hasText:'does not permit colour sampling'})).toBeVisible();
    await expect(page.getByRole('button',{name:'Pick from Image',exact:true})).toBeDisabled();
    await expect(page.getByRole('textbox',{name:'Edit colour hex code',exact:true})).toHaveValue('#235A9F');
  });
}

test('cover cropping, object position, contain letterboxing and resizing map actual source pixels', async ({page}) => {
  await page.setViewportSize({width:1440,height:1000}); await adminFixture(page);
  const image = page.getByAltText('Colour sampling photograph');
  const field = page.getByRole('textbox',{name:'New colour hex code',exact:true});
  await image.evaluate(el => {el.style.objectFit='cover'; el.style.objectPosition='0% 50%'; el.style.width='200px'; el.style.height='200px';});
  await page.getByRole('button',{name:'Pick from Image',exact:true}).click(); await image.click({position:{x:150,y:100}});
  await expect(field).toHaveValue('#123456');
  await image.evaluate(el => {el.style.objectPosition='100% 50%';});
  await page.getByRole('button',{name:'Pick from Image',exact:true}).click(); await image.click({position:{x:150,y:100}});
  await expect(field).toHaveValue('#E50078');
  await image.evaluate(el => {el.style.objectFit='contain';});
  await page.getByRole('button',{name:'Pick from Image',exact:true}).click(); await image.click({position:{x:20,y:10}});
  await expect(field).toHaveValue('#E50078'); // letterbox has no source pixel
  await image.click({position:{x:20,y:100}}); await expect(field).toHaveValue('#123456');
});

for (const width of [1440,900,390]) for (const [slug, name, canonicalLookbook] of [
  ['aakaar','Aakaar','https://lookbook.rashikapoor.co.in/catalog/saved-aakaar-edition'],
  ['collections-of-anamika','Anamika','https://lookbook.rashikapoor.co.in/catalog/saved-anamika-edition'],
]) test(`collection navigation opens ${name} lookbook in a new tab at ${width}px`,async ({page,context},info) => {
  await page.setViewportSize({width,height:1000});
  await context.route('https://lookbook.rashikapoor.co.in/**', route => route.fulfill({contentType:'text/html',body:'<title>Fixture lookbook</title><p>Saved lookbook destination</p>'}));
  await page.route('**/api/**', route => {
    const path=new URL(route.request().url()).pathname;
    if(path===`/api/catalog/collections/${slug}`) return route.fulfill({json:{collection:{id:'fixture',name,slug,status:'active',products:[],productCount:0,hero:{type:'image',image:'/pixels.svg'}}}});
    if(path==='/api/lookbooks') return route.fulfill({json:{lookbookAssetUrls:{[name]:canonicalLookbook}}});
    return route.fulfill({json:{}});
  });
  await page.route('**/pixels.svg',route => route.fulfill({contentType:'image/svg+xml',body:svg}));
  await page.goto(`/collections/${slug}`);
  const nav=page.getByRole('navigation',{name:'Collection navigation',exact:true});
  await expect(nav.getByRole('link',{name:'Back to Collections'})).toHaveAttribute('href','/collections');
  const lookbook=nav.getByRole('link',{name:'View Lookbook'});
  await expect(lookbook).toHaveAttribute('href',canonicalLookbook);
  await expect(lookbook).toHaveAttribute('target','_blank');
  await expect(lookbook).toHaveAttribute('rel','noopener noreferrer');
  const originalUrl=page.url();
  const popupPromise=page.waitForEvent('popup');
  await lookbook.click();
  const popup=await popupPromise;
  await expect(popup).toHaveURL(canonicalLookbook);
  await popup.waitForLoadState('domcontentloaded');
  expect(await popup.evaluate(()=>window.opener)).toBeNull();
  expect(page.url()).toBe(originalUrl);
  expect(page.isClosed()).toBe(false);
  await popup.close();
  expect(await nav.evaluate(el => el.closest('.collection-campaign-hero'))).toBeNull();
  expect(await nav.evaluate(el => el.closest('[data-testid="collection-toolbar"]') !== null)).toBe(true);
  expect(await nav.evaluate(el => el.parentElement?.closest('#collection-products') !== null)).toBe(true);
  const sort = page.getByRole('combobox',{name:'Sort by'});
  expect((await nav.boundingBox())!.y + (await nav.boundingBox())!.height).toBeLessThanOrEqual((await sort.boundingBox())!.y + 1);
  await sort.selectOption('price_desc');
  await expect(sort).toHaveValue('price_desc');
  await sort.selectOption('featured');
  await page.getByRole('button',{name:'Filter',exact:true}).click();
  await expect(page.getByRole('combobox',{name:'Category',exact:true})).toBeVisible();
  await page.getByRole('button',{name:'Filter',exact:true}).click();
  await expect(page.getByRole('combobox',{name:'Category',exact:true})).not.toBeVisible();
  expect(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await nav.scrollIntoViewIfNeeded(); await page.screenshot({path:info.outputPath(`collection-navigation-${width}.png`),fullPage:true});
  await page.getByTestId('collection-toolbar').screenshot({path:info.outputPath(`aakaar-toolbar-${width}.png`)});
  await expect(page.locator('main > nav[aria-label="Collection navigation"]')).toHaveCount(0);
  await page.getByRole('button',{name:'VIEW PRODUCTS',exact:true}).click();
  await expect.poll(async () => (await page.locator('#collection-products').boundingBox())!.y).toBeLessThan(200);
  await nav.getByRole('link',{name:'Back to Collections'}).click();
  await expect(page).toHaveURL(/\/collections$/);
});

test('Aakaar keeps persisted casing and hides the absent lookbook',async ({page}) => {
  await page.route('**/api/**', route => {
    const path=new URL(route.request().url()).pathname;
    if(path==='/api/catalog/collections/aakaar') return route.fulfill({json:{collection:{id:'fixture-aakaar',name:'Aakaar',slug:'aakaar',status:'active',products:[],productCount:0}}});
    return route.fulfill({json:{}});
  });
  await page.goto('/collections/aakaar');
  const nav=page.getByRole('navigation',{name:'Collection navigation',exact:true});
  await expect(nav.getByRole('link',{name:'Back to Collections'})).toBeVisible();
  await expect(nav.getByRole('link',{name:'View Lookbook'})).toHaveCount(0);
  await expect(page.locator('.homepage-featured-collection').getByRole('link',{name:/Back to Collections|To Collection|View Lookbook/i})).toHaveCount(0);
  await expect(page.getByRole('heading',{name:'Aakaar',exact:true}).first()).toBeVisible();
});

for (const width of [1440,900,390]) test(`TT reuses exactly two saved WorkDrive records at ${width}px`,async ({page},info) => {
  await page.setViewportSize({width,height:1000});
  const {product,writes} = await adminFixture(page,true);
  const snapshot = JSON.stringify(product);
  const selector = page.getByRole('combobox',{name:'Source photograph',exact:true});
  await expect(selector.locator('option')).toHaveCount(2);
  await expect(selector.locator('option').first()).toHaveText('Gallery image 1 - IMG_0192.jpeg');
  const image=page.getByAltText('Colour sampling photograph');
  await page.getByRole('textbox',{name:'New colour name',exact:true}).fill('Unsaved shade');
  for (const [id,hex] of [['a','#E50078'],['b','#235A9F']]) {
    await selector.selectOption(id.repeat(32));
    await expect(page.getByRole('button',{name:'Pick from Image',exact:true})).toBeEnabled();
    await expect.poll(()=>image.evaluate((img:HTMLImageElement)=>img.naturalWidth)).toBe(400);
    await page.getByRole('button',{name:'Pick from Image',exact:true}).click();
    await image.click({position:{x:(await image.boundingBox())!.width*.75,y:144}});
    await expect(page.getByRole('textbox',{name:'New colour hex code',exact:true})).toHaveValue(hex);
    await expect(page.getByRole('textbox',{name:'New colour name',exact:true})).toHaveValue('Unsaved shade');
    await page.screenshot({path:info.outputPath(`tt-${id}-${width}.png`),fullPage:true});
  }
  expect(writes).toEqual([]);expect(JSON.stringify(product)).toBe(snapshot);
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
});

test('saved Cloudinary asset samples its original stored URL through CORS',async ({page})=>{
  await page.setViewportSize({width:1440,height:1000});
  await adminFixture(page,false,true);
  const selector=page.getByRole('combobox',{name:'Source photograph',exact:true});
  await expect(selector.locator('option')).toHaveCount(1);
  const image=page.getByAltText('Colour sampling photograph');
  await page.getByRole('button',{name:'Pick from Image',exact:true}).click();
  await image.click({position:{x:(await image.boundingBox())!.width*.75,y:144}});
  await expect(page.getByRole('textbox',{name:'New colour hex code',exact:true})).toHaveValue('#E50078');
});
