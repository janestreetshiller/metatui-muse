// Mermaid source on stdin -> themed SVG on stdout (muse-chat inline diagrams).
// argv: maxWidthPx bg fg muted line surface surfaceAlt border accent font
import { render, PeleError } from 'pele';
const [maxWidth, bg, fg, muted, line, surface, surfaceAlt, border, accent, font, fontSize] = process.argv.slice(2);
const vars = { bg, fg, 'fg-on-light': '#1f1f1f', 'fg-on-dark': '#ffffff', muted, line, surface,
  'surface-alt': surfaceAlt, border, accent, critical: '#f15c6d', error: '#f15c6d', radius: '6px',
  'title-weight': 'bold', 'heading-weight': 'bold', 'bold-weight': 'bold', font, 'font-mono': font,
  'series-1': accent, 'series-2': '#00a884', 'series-3': '#ffd279', 'series-4': '#f15c6d',
  'series-5': '#9b8cff', 'series-6': '#e9edef', 'series-7': '#8696a0', 'series-8': '#ff9f6e' };
let src = '';
for await (const chunk of process.stdin) src += chunk;
try {
  let { svg, width, height } = render(src, { maxWidth: Number(maxWidth), fontFamily: font, fontSize: Number(fontSize) || 15,
    responsive: false, padding: 12, links: false, images: false });
  // librsvg does not resolve CSS custom properties reliably: inline them.
  svg = svg.replace(/var\(--pele-([\w-]+)(?:\s*,\s*([^()]*(?:\([^()]*\))?[^()]*))?\)/g,
    (_, name, fallback) => vars[name] ?? (fallback ? fallback.trim() : '#888'));
  // ...then Pele's own short properties (--_fg:#e9edef) that reference them.
  const own = Object.fromEntries([...svg.matchAll(/--(_[\w-]+)\s*:\s*([^;}"]+)/g)].map(m => [m[1], m[2].trim()]));
  for (let i = 0; i < 3; i++)
    svg = svg.replace(/var\(--(_[\w-]+)(?:\s*,\s*([^()]+))?\)/g, (_, n, fb) => own[n] ?? (fb ? fb.trim() : '#888'));
  process.stdout.write(JSON.stringify({ svg, width, height }));
} catch (e) {
  process.stdout.write(JSON.stringify({ error: e instanceof PeleError ? e.message.split('\n')[0] : String(e) }));
}
