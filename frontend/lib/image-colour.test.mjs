import assert from 'node:assert/strict';
import test from 'node:test';
import ts from 'typescript';
import {readFileSync} from 'node:fs';
const source = readFileSync(new URL('./image-colour.ts', import.meta.url), 'utf8');
const js = ts.transpileModule(source, {compilerOptions:{module:ts.ModuleKind.ES2022}}).outputText;
const {sourcePixel, rgbHex} = await import('data:text/javascript;base64,' + Buffer.from(js).toString('base64'));
test('source pixels map consistently under responsive contain, cover, cropping and position', () => {
  assert.deepEqual(sourcePixel(50,50,100,100,200,100,'contain'),{x:100,y:50});
  assert.equal(sourcePixel(50,10,100,100,200,100,'contain'),null);
  assert.deepEqual(sourcePixel(50,50,100,100,200,100,'cover'),{x:100,y:50});
  assert.deepEqual(sourcePixel(0,50,100,100,200,100,'cover'),{x:50,y:50});
  assert.deepEqual(sourcePixel(0,50,100,100,200,100,'cover','100% 50%'),{x:100,y:50});
  assert.deepEqual(sourcePixel(100,100,200,200,200,100,'contain'),{x:100,y:50});
  assert.deepEqual(sourcePixel(25,25,100,100,200,100,'fill'),{x:50,y:25});
  assert.equal(sourcePixel(0,0,0,100,200,100),null);
  assert.equal(rgbHex(229,0,120),'#E50078');
});
