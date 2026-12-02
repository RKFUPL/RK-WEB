import type { CatalogProduct } from './catalog';
import { adminMediaGroups } from './catalog';
import { adminMediaRelationshipPreview } from './admin-media-relationships';

export type ColourImageSource = { id: string; source: string; label: string; provider: string };

/** Same saved relationship groups as the product Media & Galleries panel. */
export function colourImageSources(product: CatalogProduct, variantId: string): ColourImageSource[] {
  const groups = adminMediaGroups(product);
  const records = [...(groups.variants[variantId] || []), ...groups.unassigned];
  const identities = new Set<string>();
  const assets = new Set<string>();
  return records.flatMap(entry => {
    const record = (product.catalogMedia || []).find(item => String(item.media_id || item.id) === entry.identity) as (Record<string, unknown> | undefined);
    if (entry.variantId && entry.variantId !== variantId) return [];
    const raw = entry.permalink.trim();
    if (!raw || /\.(mp4|mov|webm|m4v|avi)(?:[?#\s]|$)/i.test(raw + ' ' + entry.label) || String(record?.mime_type || record?.mimeType || '').startsWith('video/') || record?.resource_type === 'video' || record?.failed === true || record?.status === 'failed') return [];
    let normalized = raw;
    let provider = String(record?.provider || '');
    try {
      const url = new URL(raw, 'https://local.invalid');
      if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password) return [];
      const workdrive = /^workdrive\.zoho(?:external)?\.in$/i.test(url.hostname);
      const fileId = workdrive && /^\/file\/([^/]+)/.exec(url.pathname)?.[1];
      normalized = fileId ? `workdrive:${fileId}` : record?.public_id ? `cloudinary:${record.public_id}` : `${url.origin}${url.pathname}${url.search}`;
      if (workdrive) provider = 'zoho_workdrive';
      if (url.hostname === 'res.cloudinary.com') provider = 'cloudinary';
    } catch { return []; }
    if (identities.has(entry.identity) || assets.has(normalized)) return [];
    identities.add(entry.identity); assets.add(normalized);
    const resolved = provider === 'cloudinary' ? raw : adminMediaRelationshipPreview(product.id, entry);
    // A stored WorkDrive file identifier is accepted only within this product's records.
    const fileId = /^https:\/\/workdrive\.zoho(?:external)?\.in\/file\/([^/?#]+)/i.exec(raw)?.[1];
    const source = resolved || (fileId ? `/api/staff/products/${encodeURIComponent(product.id)}/media/${encodeURIComponent(fileId)}` : '');
    if (!source) return [];
    const filename = String(record?.file_name || record?.filename || entry.label || '').trim();
    return [{id: entry.identity, source, provider, label: `Gallery image ${identities.size}${filename ? ` - ${filename}` : ''}`}];
  });
}
