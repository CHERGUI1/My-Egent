import {continueRender, delayRender, staticFile} from 'remotion';

// Fonts are bundled locally (public/fonts) so rendering works offline.
const faces: [string, string, string, string][] = [
  ['Amiri', 'amiri-arabic-400-normal.woff2', '400', 'U+0600-06FF,U+200C-200E,U+2010-2011,U+204F,U+2E41,U+FB50-FDFF,U+FE80-FEFC'],
  ['Amiri', 'amiri-arabic-700-normal.woff2', '700', 'U+0600-06FF,U+200C-200E,U+2010-2011,U+204F,U+2E41,U+FB50-FDFF,U+FE80-FEFC'],
  ['Amiri', 'amiri-latin-400-normal.woff2', '400', 'U+0000-00FF,U+2022,U+2013-2014'],
  ['Amiri', 'amiri-latin-700-normal.woff2', '700', 'U+0000-00FF,U+2022,U+2013-2014'],
  ['Cairo', 'cairo-arabic-600-normal.woff2', '600', 'U+0600-06FF,U+200C-200E,U+FB50-FDFF,U+FE80-FEFC'],
  ['Cairo', 'cairo-arabic-700-normal.woff2', '700', 'U+0600-06FF,U+200C-200E,U+FB50-FDFF,U+FE80-FEFC'],
];
const handle = delayRender('fonts');
Promise.all(
  faces.map(([family, file, weight, range]) =>
    new FontFace(family, `url(${staticFile('fonts/' + file)})`, {weight, unicodeRange: range})
      .load()
      .then((f) => document.fonts.add(f)),
  ),
)
  .catch((e) => console.error('font load failed', e))
  .finally(() => continueRender(handle));

export const amiri = 'Amiri, serif';
export const cairo = 'Cairo, sans-serif';

export const C = {
  parchTop: '#F3E7D2',
  parch: '#FAF6F0',
  ink: '#3B2A1A',
  brown: '#8A6A3B',
  gold: '#C59B27',
  goldDark: '#B8860B',
  sand0: '#EBDDC0',
  sand1: '#DFC8A2',
  sand2: '#C5A880',
  teal: '#2B5B6C',
  olive: '#6B7B3A',
  muted: 'rgba(59, 42, 26, 0.26)',
};

export const arabic: React.CSSProperties = {
  direction: 'rtl',
  unicodeBidi: 'plaintext',
  textAlign: 'center',
};
