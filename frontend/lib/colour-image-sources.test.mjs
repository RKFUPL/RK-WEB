import test from 'node:test';
import assert from 'node:assert/strict';
import ts from 'typescript';
import {readFileSync} from 'node:fs';
let source=readFileSync(new URL('./colour-image-sources.ts',import.meta.url),'utf8');
source=source.replaceAll("'./catalog'",JSON.stringify(new URL('./catalog.ts',import.meta.url).href)).replace("'./admin-media-relationships'",JSON.stringify(new URL('./admin-media-relationships.ts',import.meta.url).href));
const js=ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.ES2022}}).outputText;
const {colourImageSources}=await import('data:text/javascript;base64,'+Buffer.from(js).toString('base64'));
const wd=id=>`https://workdrive.zoho.in/file/${id}`;
const records=[{media_id:'a'.repeat(32),variant_id:'tt',provider:'zoho_workdrive',permalink:wd('fileone'),alt_text:'IMG_0192.jpeg'},{media_id:'b'.repeat(32),variant_id:'tt',provider:'zoho_workdrive',permalink:wd('filetwo'),alt_text:'IMG_0193.jpeg'}];
const product={id:'TT',media:[wd('fileone'),wd('filetwo')],catalogMedia:records,variants:[{id:'tt',colour:'TT',images:[wd('fileone'),wd('filetwo')]}]};
test('TT uses exactly two canonical saved records, preserving IDs and labels',()=>{
 const before=JSON.stringify(product), sources=colourImageSources(product,'tt');
 assert.equal(sources.length,2); assert.equal(sources[0].id,records[0].media_id);
 assert.equal(sources[0].label,'Gallery image 1 - IMG_0192.jpeg');
 assert.equal(sources[0].source,`/api/staff/products/TT/media/${records[0].media_id}`);
 assert.equal(JSON.stringify(product),before);
});
test('duplicate assets, empty slots, failed records, videos and other variants are excluded',()=>{
 const sources=colourImageSources({...product,catalogMedia:[...records,{...records[0],media_id:'c'.repeat(32)}, {media_id:'empty',permalink:''},{media_id:'video',permalink:'https://res.cloudinary.com/test/video/upload/clip.mp4'}, {media_id:'failed',permalink:'https://example.test/image.jpg',status:'failed'}, {...records[1],media_id:'other',variant_id:'other',permalink:wd('otherfile')}],variants:[...product.variants,{id:'other',colour:'Other',images:[]}]},'tt');
 assert.equal(sources.length,2);
});
test('Cloudinary original URL is retained and legacy WorkDrive IDs resolve through product endpoint',()=>{
 const cloud='https://res.cloudinary.com/account/image/upload/v123/photo.jpg';
 const sources=colourImageSources({id:'TT',catalogMedia:[],variants:[{id:'tt',colour:'TT',images:[wd('knownid'),cloud,cloud,'']}]},'tt');
 assert.equal(sources.length,2);assert.equal(sources[0].source,'/api/staff/products/TT/media/knownid');assert.equal(sources[1].source,cloud);
});

test('a Cloudinary asset with a hex relationship ID keeps its actual stored URL',()=>{
 const url='https://res.cloudinary.com/account/image/upload/v12/photo.jpg';
 const sources=colourImageSources({id:'TT',catalogMedia:[{media_id:'d'.repeat(32),provider:'cloudinary',variant_id:'tt',secure_url:url}],variants:[{id:'tt',colour:'TT',images:[]}]},'tt');
 assert.equal(sources[0].source,url); assert.equal(sources[0].provider,'cloudinary');
});
