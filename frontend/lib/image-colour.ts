/** Map CSS image-box coordinates to an intrinsic source pixel. CSS pixels already
 * account for device pixel ratio; multiplying by DPR would sample the wrong pixel. */
export function sourcePixel(x: number, y: number, width: number, height: number, naturalWidth: number, naturalHeight: number, fit = 'contain', position = '50% 50%'): {x: number; y: number} | null {
  if (Math.min(width, height, naturalWidth, naturalHeight) <= 0 || x < 0 || y < 0 || x >= width || y >= height) return null;
  const scale = fit === 'cover' ? Math.max(width / naturalWidth, height / naturalHeight) : fit === 'none' ? 1 : fit === 'scale-down' ? Math.min(1, width / naturalWidth, height / naturalHeight) : Math.min(width / naturalWidth, height / naturalHeight);
  const renderedWidth = fit === 'fill' ? width : naturalWidth * scale;
  const renderedHeight = fit === 'fill' ? height : naturalHeight * scale;
  const parts = position.match(/calc\([^)]*\)|[^\s]+/g) || [];
  const offset = (part: string, free: number): number => {
    if (part === 'left' || part === 'top') return 0;
    if (part === 'right' || part === 'bottom') return free;
    if (part === 'center') return free / 2;
    if (/^-?[\d.]+%$/.test(part)) return parseFloat(part) / 100 * free;
    if (/^-?[\d.]+px$/.test(part)) return parseFloat(part);
    const calc = /^calc\((-?[\d.]+)%\s*([+-])\s*([\d.]+)px\)$/.exec(part);
    return calc ? Number(calc[1]) / 100 * free + (calc[2] === '-' ? -1 : 1) * Number(calc[3]) : NaN;
  };
  const px = (x - offset(parts[0] || '50%', width - renderedWidth)) / renderedWidth * naturalWidth;
  const py = (y - offset(parts[1] || '50%', height - renderedHeight)) / renderedHeight * naturalHeight;
  return !Number.isFinite(px) || !Number.isFinite(py) || px < 0 || py < 0 || px >= naturalWidth || py >= naturalHeight ? null : {x: Math.floor(px), y: Math.floor(py)};
}
export const rgbHex = (r: number, g: number, b: number) => '#' + [r, g, b].map(v => v.toString(16).padStart(2, '0')).join('').toUpperCase();
