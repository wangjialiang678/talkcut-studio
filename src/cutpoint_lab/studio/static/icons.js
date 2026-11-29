/* 1.5px 线性内联 SVG 图标集（与 studio/theme_assets.py 完全一致，零 Emoji / 零外链）。 */
"use strict";

export const SVG_PATHS = {
  scissors:
    '<circle cx="4.5" cy="4.5" r="2"/><circle cx="4.5" cy="11.5" r="2"/><path d="M13.5 3.5L6.2 10.2M6.2 5.8l7.3 6.7"/>',
  play: '<polygon points="4.5,2.8 13,8 4.5,13.2"/>',
  pause: '<rect x="3.8" y="3" width="3" height="10" rx="0.8"/><rect x="9.2" y="3" width="3" height="10" rx="0.8"/>',
  "skip-prev-seam": '<path d="M4 3.5v9"/><polygon points="12.5,3.5 6.5,8 12.5,12.5"/>',
  "skip-next-seam": '<path d="M12 3.5v9"/><polygon points="3.5,3.5 9.5,8 3.5,12.5"/>',
  volume:
    '<polygon points="2.5,6 5.8,6 9.5,3 9.5,13 5.8,10 2.5,10"/><path d="M11.8 5.5a3.5 3.5 0 0 1 0 5M13.6 3.8a6 6 0 0 1 0 8.4"/>',
  waveform: '<path d="M2 8v0M4.5 5.5v5M7 3v10M9.5 4.5v7M12 6v4M14 7.5v1"/>',
  sparkles:
    '<path d="M8 2l1.2 3.3L12.5 6.5 9.2 7.7 8 11 6.8 7.7 3.5 6.5l3.3-1.2L8 2z"/><path d="M12.8 10.8l.6 1.5 1.5.6-1.5.6-.6 1.5-.6-1.5-1.5-.6 1.5-.6.6-1.5z"/>',
  "shield-alert":
    '<path d="M8 2L3 4.2v3.6c0 3.1 2.1 5.6 5 6.4 2.9-.8 5-3.3 5-6.4V4.2L8 2z"/><path d="M8 5.5v3.2M8 11v.2"/>',
  "check-circle": '<circle cx="8" cy="8" r="6"/><path d="M5.4 8.2l1.8 1.8 3.5-3.8"/>',
  layers: '<polygon points="8,2.2 14,5.5 8,8.8 2,5.5"/><path d="M2 8.5l6 3.3 6-3.3M2 11.2l6 3.3 6-3.3"/>',
  users:
    '<circle cx="6" cy="5.5" r="2.2"/><path d="M2.2 13a3.8 3.8 0 0 1 7.6 0"/><circle cx="11.2" cy="6" r="1.7"/><path d="M10.5 10.2a3 3 0 0 1 3.5 2.8"/>',
  sliders:
    '<path d="M2.5 4.5h11M2.5 8h11M2.5 11.5h11"/><circle cx="5.5" cy="4.5" r="1.3" fill="var(--surface-2, #1c1a18)"/><circle cx="10.5" cy="8" r="1.3" fill="var(--surface-2, #1c1a18)"/><circle cx="6.5" cy="11.5" r="1.3" fill="var(--surface-2, #1c1a18)"/>',
  sun:
    '<circle cx="8" cy="8" r="2.8"/><path d="M8 1.8v1.6M8 12.6v1.6M1.8 8h1.6M12.6 8h1.6M3.6 3.6l1.1 1.1M11.3 11.3l1.1 1.1M12.4 3.6l-1.1 1.1M4.7 11.3l-1.1 1.1"/>',
  moon: '<path d="M12.8 9.6A5.2 5.2 0 1 1 6.4 3.2a4.2 4.2 0 0 0 6.4 6.4z"/>',
  undo: '<path d="M5.2 4.2L2.5 6.8l2.7 2.6"/><path d="M2.8 6.8h6.4a3.6 3.6 0 1 1 0 7.2H7"/>',
  redo: '<path d="M10.8 4.2l2.7 2.6-2.7 2.6"/><path d="M13.2 6.8H6.8a3.6 3.6 0 1 0 0 7.2H9"/>',
  download: '<path d="M8 2.5v7.5M5 7.5l3 3 3-3M2.8 13.2h10.4"/>',
  "send-polish": '<path d="M13.5 2.5L7.2 8.8"/><polygon points="13.5,2.5 9.6,13.5 7.2,8.8 2.5,6.4"/>',
  keyboard:
    '<rect x="1.8" y="3.8" width="12.4" height="8.4" rx="1.6"/><path d="M4.2 6.5h.6M6.8 6.5h.6M9.4 6.5h.6M11.8 6.5h.6M4.8 9.5h6.4"/>',
  "external-link":
    '<path d="M9.5 2.5h4v4M13.5 2.5L7.8 8.2M12 9v4a1 1 0 0 1-1 1H3.5a1 1 0 0 1-1-1V5.5a1 1 0 0 1 1-1H7"/>',
  refresh: '<path d="M13.2 7.2A5.3 5.3 0 1 0 12 11.6"/><path d="M13.5 3.5v3.8H9.7"/>',
  folder:
    '<path d="M2 4.5a1.2 1.2 0 0 1 1.2-1.2h3.1l1.4 1.5h5.1A1.2 1.2 0 0 1 14 6v6.2a1.2 1.2 0 0 1-1.2 1.2H3.2A1.2 1.2 0 0 1 2 12.2V4.5z"/>',
  search: '<circle cx="7.2" cy="7.2" r="4.4"/><path d="M10.5 10.5l3 3"/>',
  star: '<polygon points="8,2.2 9.8,5.9 13.8,6.5 10.9,9.3 11.6,13.3 8,11.4 4.4,13.3 5.1,9.3 2.2,6.5 6.2,5.9"/>',
  "star-solid":
    '<polygon points="8,2.2 9.8,5.9 13.8,6.5 10.9,9.3 11.6,13.3 8,11.4 4.4,13.3 5.1,9.3 2.2,6.5 6.2,5.9" fill="currentColor"/>',
  lock: '<rect x="3.5" y="7.2" width="9" height="6.3" rx="1.3"/><path d="M5.5 7.2V5.2a2.5 2.5 0 0 1 5 0v2"/>',
  check: '<path d="M3.2 8.4l3.1 3.1 6.5-6.8"/>',
  x: '<path d="M4 4l8 8M12 4l-8 8"/>',
  "chevron-down": '<path d="M4 6l4 4 4-4"/>',
  "chevron-right": '<path d="M6 4l4 4-4 4"/>',
  "alert-triangle": '<path d="M8 2.4L1.8 13h12.4L8 2.4zM8 6.4v3M8 11.2v.2"/>',
  film: '<rect x="2" y="3" width="12" height="10" rx="1.4"/><path d="M5 3v10M11 3v10M2 6h3M11 6h3M2 10h3M11 10h3"/>',
  eye: '<path d="M1.8 8s2.4-4 6.2-4 6.2 4 6.2 4-2.4 4-6.2 4-6.2-4-6.2-4z"/><circle cx="8" cy="8" r="1.8"/>',
  "grip-vertical":
    '<circle cx="6" cy="4.2" r="0.8" fill="currentColor"/><circle cx="10" cy="4.2" r="0.8" fill="currentColor"/><circle cx="6" cy="8" r="0.8" fill="currentColor"/><circle cx="10" cy="8" r="0.8" fill="currentColor"/><circle cx="6" cy="11.8" r="0.8" fill="currentColor"/><circle cx="10" cy="11.8" r="0.8" fill="currentColor"/>',
  upload: '<path d="M8 10.5V3M5 5.8L8 2.8l3 3M2.8 13.2h10.4"/>',
  plus: '<path d="M8 3.2v9.6M3.2 8h9.6"/>',
  trash: '<path d="M3 4.5h10M6 4.5V3h4v1.5M4.5 4.5l.6 8.3a1 1 0 0 0 1 .9h3.8a1 1 0 0 0 1-.9l.6-8.3"/>',
  edit: '<path d="M11.2 2.8l2 2-7.5 7.5-2.6.6.6-2.6 7.5-7.5z"/>',
  copy: '<rect x="5.5" y="5.5" width="7.5" height="7.5" rx="1.2"/><path d="M3.5 10.5H3a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1h6.5a1 1 0 0 1 1 1v.5"/>',
  clock: '<circle cx="8" cy="8" r="5.8"/><path d="M8 4.8v3.4l2.3 1.4"/>',
  message: '<path d="M2.5 3.5h11a1 1 0 0 1 1 1v6.5a1 1 0 0 1-1 1H6.5L3 14.2V12h-.5a1 1 0 0 1-1-1V4.5a1 1 0 0 1 1-1z"/>',
  sidebar: '<rect x="2" y="2.8" width="12" height="10.4" rx="1.4"/><path d="M5.8 2.8v10.4"/>',
  "arrow-up": '<path d="M8 12.5V3.5M4.5 6.8L8 3.3l3.5 3.5"/>',
  "arrow-down": '<path d="M8 3.5v9M4.5 9.2L8 12.7l3.5-3.5"/>',
  "file-text": '<path d="M4 2.2h5.2L12.8 5.8V13a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V3.2a1 1 0 0 1 1-1z"/><path d="M9 2.2V6h3.8M5.5 8.5h5M5.5 11h3.4"/>',
  cloud: '<path d="M4.6 12.2h7.1a2.7 2.7 0 0 0 .4-5.4 3.8 3.8 0 0 0-7.2-1A2.4 2.4 0 0 0 4.6 12.2z"/>',
  cpu: '<rect x="4.5" y="4.5" width="7" height="7" rx="1"/><path d="M6.5 2v2.5M9.5 2v2.5M6.5 11.5V14M9.5 11.5V14M2 6.5h2.5M2 9.5h2.5M11.5 6.5H14M11.5 9.5H14"/>',
  "rotate-ccw": '<path d="M3 6.5A5.2 5.2 0 1 1 4.2 11.2"/><path d="M3 2.8v3.8h3.8"/>',
  "help-circle": '<circle cx="8" cy="8" r="6"/><path d="M6.2 6.2a1.9 1.9 0 0 1 3.6.7c0 1.2-1.8 1.4-1.8 2.5M8 11.6v.2"/>',
};

export function icon(name, size = 15, extraClass = "") {
  const path = SVG_PATHS[name] || SVG_PATHS.sparkles;
  const cls = extraClass ? `icon icon-${name} ${extraClass}` : `icon icon-${name}`;
  return `<svg xmlns="http://www.w3.org/2000/svg" width="${size}" height="${size}" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" class="${cls}" aria-hidden="true">${path}</svg>`;
}
