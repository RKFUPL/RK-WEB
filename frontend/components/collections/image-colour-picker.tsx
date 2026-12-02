'use client';
import { useEffect, useRef, useState, type ReactNode } from 'react';
import { isHexColour } from '@/lib/colour-swatches';
import type { ColourImageSource } from '@/lib/colour-image-sources';
import { sourcePixel, rgbHex } from '@/lib/image-colour';

export function ImageColourPicker({sources, token, value, onChange, editor, colours}: {editor?: ReactNode; colours?: ReactNode; sources: ColourImageSource[]; token: () => string; value: string; onChange: (hex: string) => void}) {
  const choices = sources;
  const [selected, setSelected] = useState('');
  const chosen = choices.find(item => item.id === selected) || choices[0];
  const source = chosen?.source || '';
  const [url, setUrl] = useState('');
  const [error, setError] = useState('');
  const [picking, setPicking] = useState(false);
  const [preview, setPreview] = useState('');
  const [message, setMessage] = useState('');
  const canvas = useRef<HTMLCanvasElement | null>(null);
  const image = useRef<HTMLImageElement>(null);
  useEffect(() => {
    const controller = new AbortController(); let blobUrl = '';
    setUrl(''); setError(''); setPreview(''); setPicking(false); setMessage(''); canvas.current = null;
    if (source) void (async () => {
      const target = new URL(source, window.location.origin);
      if (!['http:', 'https:', 'blob:'].includes(target.protocol)) throw new Error('Invalid image source.');
      const secure = target.origin === window.location.origin && target.pathname.startsWith('/api/staff/');
      if (secure && /\/media\//.test(target.pathname)) target.searchParams.set('sampling', '1');
      const response = await fetch(target.href, {signal: controller.signal, mode: 'cors', headers: secure ? {Authorization: `Bearer ${token()}`} : {}, credentials: target.origin === window.location.origin ? 'same-origin' : 'omit'});
      if (!response.ok) {
        const failure = await response.json().catch(() => ({}));
        throw new Error(failure.error || `${chosen?.provider || 'Image'} retrieval failed (HTTP ${response.status}).`);
      }
      const resolution = response.headers.get('X-RK-Image-Resolution');
      if (resolution === 'provider-preview') setMessage('Using the provider preview for this saved image; original download is unavailable.');
      const blob = await response.blob();
      if (!blob.type.startsWith('image/')) throw new Error('Source is not an image.');
      blobUrl = URL.createObjectURL(blob);
      if (!controller.signal.aborted) setUrl(blobUrl);
    })().catch((error: unknown) => { if (!controller.signal.aborted) setError(error instanceof Error && error.message !== 'Failed to fetch' ? error.message : 'Image retrieval failed: network access or CORS does not permit colour sampling. Your saved gallery is unchanged.'); });
    return () => { controller.abort(); if (blobUrl) URL.revokeObjectURL(blobUrl); };
  }, [source]);
  function sample(event: React.PointerEvent<HTMLImageElement>, commit: boolean) {
    if (!picking || !canvas.current) return;
    try {
      const img = event.currentTarget, rect = img.getBoundingClientRect(), style = getComputedStyle(img);
      const point = sourcePixel(event.clientX - rect.left, event.clientY - rect.top, rect.width, rect.height, img.naturalWidth, img.naturalHeight, style.objectFit, style.objectPosition);
      if (!point) { setPreview(''); return; }
      const pixel = canvas.current.getContext('2d', {willReadFrequently: true})!.getImageData(point.x, point.y, 1, 1).data;
      if (pixel[3] !== 255) throw new Error('Transparent pixels have no opaque garment colour.');
      const hex = rgbHex(pixel[0], pixel[1], pixel[2]); setPreview(hex);
      if (commit) { onChange(hex); setPicking(false); setMessage(`Sampled ${hex}. Apply or add the colour to save.`); }
    } catch { canvas.current = null; setError('This pixel cannot be sampled safely. Choose another image or choose manually.'); }
  }
  return <div className="grid gap-5 border-b border-[var(--admin-border)] p-4 sm:p-6 xl:grid-cols-[minmax(0,1.2fr)_minmax(0,1fr)_minmax(0,.8fr)]" aria-label="Image colour selection">
    <div className="min-w-0"><label className="text-xs">Source photograph<select aria-label="Source photograph" className="admin-field mt-2 w-full" value={chosen?.id || ""} onChange={e => setSelected(e.target.value)}>{choices.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}</select></label>
      <div className="relative mt-3 h-72 bg-[#eee8de]">{url && <img ref={image} src={url} alt="Colour sampling photograph" className={`h-full w-full object-contain ${picking ? 'cursor-crosshair' : ''}`} onLoad={() => { try { const img = image.current!; const next = document.createElement('canvas'); next.width = img.naturalWidth; next.height = img.naturalHeight; const context = next.getContext('2d', {willReadFrequently: true}); if (!context) throw new Error(); context.drawImage(img, 0, 0); canvas.current = next; } catch { setError('Image is too large or cannot be sampled safely.'); } }} onError={() => setError('Image could not be decoded. Choose another source.')} onPointerMove={e => sample(e, false)} onPointerDown={e => sample(e, true)}/>}{picking && preview && <output className="pointer-events-none absolute right-2 top-2 rounded bg-white px-2 py-1 text-xs" style={{borderLeft: `12px solid ${preview}`}}>{preview}</output>}</div>
    </div>
    <div className="min-w-0 space-y-3">{editor}<p className="text-xs text-[var(--admin-muted)]">Select an existing colour's Edit action to update it, or enter a new colour above. Click the exact garment pixel to choose its shade.</p>
      <div className="flex flex-wrap gap-2"><button type="button" className="admin-button-primary px-3 py-2 text-xs" disabled={!url || !!error} aria-pressed={picking} onClick={() => {setPicking(true); setMessage('Click a pixel in the photograph.');}}>Pick from Image</button><button type="button" className="admin-button-secondary px-3 py-2 text-xs" onClick={() => {setPicking(false); document.getElementById('manual-product-colour')?.focus();}}>Choose Manually</button></div>
      <label className="block text-xs">Manual colour<input id="manual-product-colour" aria-label="Manual colour" type="color" value={isHexColour(value) ? value : '#000000'} onChange={e => onChange(e.target.value.toUpperCase())} className="mt-2 block h-10 w-20"/></label>
      <div className="flex items-center gap-3"><span aria-label="Selected colour preview" className="h-10 w-10 rounded border border-black/20" style={{background: isHexColour(value) ? value : 'transparent'}}/><output>{isHexColour(value) ? value.toUpperCase() : 'Choose a colour'}</output><button type="button" className="text-xs underline" disabled={!isHexColour(value)} onClick={() => void navigator.clipboard.writeText(value.toUpperCase()).then(() => setMessage('HEX copied.')).catch(() => setError('Clipboard unavailable. Copy the HEX field manually.'))}>Copy HEX</button></div>
      {isHexColour(value) && <p className="text-xs">RGB {value.slice(1).match(/../g)!.map(part => parseInt(part, 16)).join(', ')}</p>}
      <p role="status" className="text-xs">{message}</p>{error && <p role="alert" className="text-xs text-red-700">{error}</p>}
    </div>
    {colours && <div className="min-w-0">{colours}</div>}
  </div>;
}
