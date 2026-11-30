export const T = {
  canvas:     '#F4EFE6',
  emerald:    '#1E433A',
  sage:       '#2E5D50',
  gold:       '#C59B27',
  terra:      '#A64B2A',
  ink:        '#1F2421',
  parchment:  '#FAF6F0',
  goldLight:  'rgba(197,155,39,0.22)',
  goldFade:   'rgba(197,155,39,0)',
};

export const F = {
  title: '"Amiri", serif',
  ui:    '"Cairo", sans-serif',
};

export const globalCss = `
  @font-face {
    font-family: 'Amiri';
    font-weight: 400;
    src: url('/fonts/amiri-arabic-400-normal.woff2') format('woff2');
  }
  @font-face {
    font-family: 'Amiri';
    font-weight: 700;
    src: url('/fonts/amiri-arabic-700-normal.woff2') format('woff2');
  }
  @font-face {
    font-family: 'Cairo';
    font-weight: 600;
    src: url('/fonts/cairo-arabic-600-normal.woff2') format('woff2');
  }
  @font-face {
    font-family: 'Cairo';
    font-weight: 700;
    src: url('/fonts/cairo-arabic-700-normal.woff2') format('woff2');
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { background: ${T.canvas}; }
`;
