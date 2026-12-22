/* ==========================================================================
   Instance icon catalog.

   Every icon is original 16x16 pixel art in the style of Minecraft's own
   textures (blocks, ores, tools, armor, food, items and the Creeper face), drawn here in code
   from noise recipes and hand-authored ASCII sprites - no Mojang assets are
   used - and rendered to a
   crisp SVG data URI on demand - nothing is downloaded, and adding an icon is
   a few lines. An instance stores just "builtin:<id>" (see core/icons.py).

   Exports:
     ICON_CATEGORIES            [{ id, label }]
     ICONS                      [{ id, name, category }]  (display order)
     iconDataUri(id)            -> "data:image/svg+xml..." | null if unknown
     iconName(id)               -> display name | null
   ========================================================================== */

const W = 16;

/* ----------------------------------------------------------------- helpers */
const blank = () => Array.from({ length: W }, () => Array(W).fill(null));
const tile = (fn) => Array.from({ length: W }, (_, y) => Array.from({ length: W }, (_, x) => fn(x, y)));
const inside = (x, y) => x >= 0 && y >= 0 && x < W && y < W;
const put = (g, x, y, c) => { if (inside(x, y)) g[y][x] = c; };

function rng(seed) {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}
function hashStr(s) {
  let h = 2166136261;
  for (let i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 16777619); }
  return h >>> 0;
}
const pick = (r, arr) => arr[Math.floor(r() * arr.length)];

const toRgb = (h) => { const n = parseInt(h.slice(1), 16); return [(n >> 16) & 255, (n >> 8) & 255, n & 255]; };
const toHex = (r, g, b) => "#" + [r, g, b].map((v) => Math.max(0, Math.min(255, Math.round(v))).toString(16).padStart(2, "0")).join("");
/* f < 1 darkens, f > 1 lightens toward white */
function shade(hex, f) {
  const [r, g, b] = toRgb(hex);
  if (f >= 1) { const t = Math.min(1, f - 1); return toHex(r + (255 - r) * t, g + (255 - g) * t, b + (255 - b) * t); }
  return toHex(r * f, g * f, b * f);
}

/* ---- shape masks (boolean 16x16) and the things you can do with them ---- */
const maskNew = () => Array.from({ length: W }, () => Array(W).fill(false));
function fillPoly(m, pts) {
  for (let y = 0; y < W; y++) for (let x = 0; x < W; x++) {
    const px = x + 0.5, py = y + 0.5;
    let hit = false;
    for (let i = 0, j = pts.length - 1; i < pts.length; j = i++) {
      const [xi, yi] = pts[i], [xj, yj] = pts[j];
      if ((yi > py) !== (yj > py) && px < ((xj - xi) * (py - yi)) / (yj - yi) + xi) hit = !hit;
    }
    if (hit) m[y][x] = true;
  }
  return m;
}
function fillCircle(m, cx, cy, r) {
  for (let y = 0; y < W; y++) for (let x = 0; x < W; x++) if ((x + 0.5 - cx) ** 2 + (y + 0.5 - cy) ** 2 <= r * r) m[y][x] = true;
  return m;
}
function fillRect(m, x0, y0, w, h) {
  for (let y = y0; y < y0 + h; y++) for (let x = x0; x < x0 + w; x++) if (inside(x, y)) m[y][x] = true;
  return m;
}
function line(m, x0, y0, x1, y1, thick = 1) {
  const n = Math.max(Math.abs(x1 - x0), Math.abs(y1 - y0), 1);
  for (let i = 0; i <= n; i++) {
    const x = Math.round(x0 + ((x1 - x0) * i) / n), y = Math.round(y0 + ((y1 - y0) * i) / n);
    for (let dy = 0; dy < thick; dy++) for (let dx = 0; dx < thick; dx++) if (inside(x + dx, y + dy)) m[y + dy][x + dx] = true;
  }
  return m;
}
const maskSub = (a, b) => { for (let y = 0; y < W; y++) for (let x = 0; x < W; x++) if (b[y][x]) a[y][x] = false; return a; };
/* paint a mask into the grid with automatic light/shadow: lit from the top-left */
function paint(g, m, c) {
  const on = (x, y) => inside(x, y) && m[y][x];
  for (let y = 0; y < W; y++) for (let x = 0; x < W; x++) {
    if (!m[y][x]) continue;
    let col = c.mid;
    if (!on(x, y - 1) || !on(x - 1, y)) col = c.hi;
    else if (!on(x, y + 1) || !on(x + 1, y)) col = c.shade;
    g[y][x] = col;
  }
  return g;
}
/* dark 1px border around every opaque pixel */
function outline(g, color) {
  const out = g.map((row) => row.slice());
  for (let y = 0; y < W; y++) for (let x = 0; x < W; x++) {
    if (g[y][x]) continue;
    if ([[1, 0], [-1, 0], [0, 1], [0, -1]].some(([dx, dy]) => inside(x + dx, y + dy) && g[y + dy][x + dx])) out[y][x] = color;
  }
  return out;
}
/* ----- block-tile finishing ----- */
function bevel(g) {
  for (let i = 0; i < W; i++) {
    g[0][i] = shade(g[0][i], 1.16); g[W - 1][i] = shade(g[W - 1][i], 0.78);
    if (i > 0 && i < W - 1) { g[i][0] = shade(g[i][0], 1.1); g[i][W - 1] = shade(g[i][W - 1], 0.84); }
  }
  return g;
}

/* ------------------------------------------------------- texture recipes */
function noiseTile(seed, tones, coarse = 2) {
  const r = rng(seed);
  const n = W / coarse;
  const base = Array.from({ length: n }, () => Array.from({ length: n }, () => r()));
  return tile((x, y) => {
    const v = base[(y / coarse) | 0][(x / coarse) | 0] * 0.6 + r() * 0.4;
    return tones[Math.min(tones.length - 1, Math.floor(v * tones.length))];
  });
}
const plainBlock = (id, tones, coarse) => () => bevel(noiseTile(hashStr(id), tones, coarse));

function voronoiTile(seed, tones, count, edge) {
  const r = rng(seed);
  const pts = Array.from({ length: count }, () => [r() * W, r() * W]);
  const ids = tile((x, y) => {
    let best = 0, bd = 1e9;
    pts.forEach(([px, py], i) => { const d = (x + 0.5 - px) ** 2 + (y + 0.5 - py) ** 2; if (d < bd) { bd = d; best = i; } });
    return best;
  });
  return tile((x, y) => {
    const i = ids[y][x];
    const border = (x < W - 1 && ids[y][x + 1] !== i) || (y < W - 1 && ids[y + 1][x] !== i);
    const c = tones[i % tones.length];
    return border ? shade(c, edge) : c;
  });
}

const STONE = ["#7a7a7a", "#858585", "#6e6e6e", "#8f8f8f"];
const DIRT = ["#8a5e3b", "#7b5232", "#966a45", "#6c4a2d"];
const GRASS = ["#5fa83a", "#6cb845", "#52962f", "#78c250"];

function grassBlock() {
  const seed = hashStr("grass");
  const r = rng(seed);
  const dirt = noiseTile(seed + 1, DIRT), grass = noiseTile(seed + 2, GRASS);
  const g = blank();
  for (let x = 0; x < W; x++) {
    const depth = 4 + (r() < 0.45 ? 1 : 0) + (r() < 0.2 ? 1 : 0) - (r() < 0.2 ? 1 : 0);
    for (let y = 0; y < W; y++) g[y][x] = y < depth ? grass[y][x] : dirt[y][x];
    g[depth - 1][x] = shade(grass[depth - 1][x], 0.82);
  }
  return bevel(g);
}

function planksBlock(id, c) {
  return () => {
    const r = rng(hashStr(id));
    const boardTone = [0, 1, 2, 3].map(() => pick(r, [c.light, c.mid, c.mid, c.dark]));
    const g = tile((x, y) => {
      const board = (y / 4) | 0, ly = y % 4;
      if (ly === 3) return c.line;
      if ((x + board * 5) % 16 === 7 && ly < 3) return shade(boardTone[board], 0.8);
      return r() < 0.15 ? c.dark : r() < 0.25 ? c.light : boardTone[board];
    });
    return bevel(g);
  };
}
function logBlock(id, bark) {
  return () => {
    const r = rng(hashStr(id));
    let prev = 1;
    const col = Array.from({ length: W }, () => { prev = Math.max(0, Math.min(bark.length - 1, prev + pick(r, [-1, 0, 0, 1]))); return prev; });
    return bevel(tile((x, y) => bark[Math.max(0, Math.min(bark.length - 1, col[x] + (r() < 0.12 ? 1 : 0) - (r() < 0.1 ? 1 : 0)))]));
  };
}
function brickBlock(id, brick, mortar) {
  return () => {
    const r = rng(hashStr(id));
    return bevel(tile((x, y) => {
      const row = (y / 4) | 0;
      if (y % 4 === 3) return mortar;
      if ((x + (row % 2) * 4) % 8 === 7) return mortar;
      return r() < 0.3 ? shade(brick, 0.88) : r() < 0.2 ? shade(brick, 1.1) : brick;
    }));
  };
}
function stoneBrickBlock(id, tones, mortar) {
  return () => {
    const r = rng(hashStr(id));
    return bevel(tile((x, y) => {
      const row = (y / 8) | 0;
      if (y % 8 === 7) return mortar;
      if ((x + row * 4) % 8 === 7 || (x + row * 4) % 16 === 15) return mortar;
      return pick(r, tones);
    }));
  };
}
function woolBlock(id, base) {
  return () => {
    const r = rng(hashStr(id));
    return bevel(tile((x, y) => ((x + y) % 2 === 0 ? (r() < 0.5 ? shade(base, 1.06) : base) : r() < 0.5 ? shade(base, 0.94) : base)));
  };
}
function leavesBlock() {
  const seed = hashStr("leaves");
  const g = noiseTile(seed, ["#3f7a2a", "#4d8f33", "#356b24", "#5aa03c"]);
  const r = rng(seed ^ 7);
  for (let i = 0; i < 14; i++) put(g, Math.floor(r() * W), Math.floor(r() * W), "#1f4318");
  return bevel(g);
}
function waveBlock(id, tones) {
  return () => {
    const r = rng(hashStr(id));
    return bevel(tile((x, y) => {
      const v = Math.sin((x + y * 0.6) * 0.9) * 0.5 + Math.sin(y * 1.3 + x * 0.3) * 0.5 + (r() - 0.5) * 0.7;
      return tones[Math.min(tones.length - 1, Math.max(0, Math.floor((v * 0.5 + 0.5) * tones.length)))];
    }));
  };
}
function bookshelfBlock() {
  const seed = hashStr("bookshelf");
  const r = rng(seed);
  const wood = ["#9c7a45", "#8b6b3a"];
  const books = ["#8e2a2a", "#2a5a8e", "#2a7a3a", "#8e6a1f", "#5a2a7a", "#c9c0a0"];
  const g = tile((x, y) => (y === 0 || y === 7 || y === 8 || y === 15 ? pick(r, wood) : null));
  for (const [y0, y1] of [[1, 6], [9, 14]]) {
    let x = 0;
    while (x < W) {
      const w = r() < 0.4 ? 1 : 2, c = pick(r, books);
      for (let xx = x; xx < Math.min(W, x + w); xx++) for (let y = y0 + (r() < 0.3 ? 1 : 0); y <= y1; y++) g[y][xx] = xx === x ? shade(c, 1.12) : c;
      x += w;
    }
  }
  return bevel(tile((x, y) => g[y][x] || "#2a1f14"));
}
function pumpkinBlock() {
  const r = rng(hashStr("pumpkin"));
  return bevel(tile((x, y) => {
    const ridge = x % 4 === 0 ? 0.82 : x % 4 === 1 ? 1.08 : 1;
    return shade(pick(r, ["#d97a1c", "#e5871f", "#cf7018"]), ridge);
  }));
}
function melonBlock() {
  const r = rng(hashStr("melon"));
  return bevel(tile((x, y) => ((x + (y >> 2)) % 4 < 2 ? pick(r, ["#6a9a2e", "#76a736"]) : pick(r, ["#3d6b1c", "#477a22"]))));
}
function hayBlock() {
  const r = rng(hashStr("hay"));
  return bevel(tile((x, y) => {
    if (y >= 6 && y <= 9) return pick(r, ["#8a5a22", "#7a4e1c"]);
    return pick(r, ["#d9b23a", "#e6c24a", "#c9a22e"]) ;
  }));
}
function cactusBlock() {
  const r = rng(hashStr("cactus"));
  return bevel(tile((x, y) => {
    if (x % 4 === 2 && y % 4 === 1) return "#0f2a0f";
    if (x < 2 || x > 13) return "#2f6b2f";
    return pick(r, ["#3d8a3d", "#47993f", "#35803a"]);
  }));
}

/* ----------------------------------------------------------- ASCII sprites */
/* Hand-drawn art: one character per pixel, "." is transparent. Rows/columns
   that are short are padded, so a typo can't break the catalog. */
function art(rows, pal, size = W) {
  const g = blank();
  for (let y = 0; y < size; y++) for (let x = 0; x < size; x++) {
    const ch = (rows[y] || "")[x];
    if (!ch || ch === ".") continue;
    const c = pal[ch];
    if (!c) continue;
    if (size === W) g[y][x] = c;
    else for (let dy = 0; dy < 2; dy++) for (let dx = 0; dx < 2; dx++) put(g, x * 2 + dx, y * 2 + dy, c);
  }
  return g;
}

/* ----------------------------------------------------------- more blocks */
function oreBlock(id, veins, bright) {
  return () => {
    const seed = hashStr(id);
    const g = noiseTile(seed, STONE);
    const r = rng(seed ^ 0x9e3779b9);
    const blobs = [[2, 2], [9, 1], [5, 6], [11, 7], [2, 11], [8, 11]];
    blobs.forEach(([bx, by], i) => {
      const w = 2 + (r() < 0.5 ? 1 : 0), h = 2 + (r() < 0.4 ? 1 : 0);
      for (let dy = 0; dy < h; dy++) for (let dx = 0; dx < w; dx++) {
        if ((dx === w - 1 && dy === h - 1 && r() < 0.6) || (dx === 0 && dy === 0 && r() < 0.35)) continue;
        put(g, bx + dx + (i % 2), by + dy, dx === 0 && dy === 0 ? bright : pick(r, veins));
      }
    });
    return bevel(g);
  };
}
function mineralBlock(id, [hi, mid, lo]) {
  return () => {
    const r = rng(hashStr(id));
    const g = tile((x, y) => {
      const v = r();
      return v < 0.12 ? shade(mid, 1.07) : v < 0.2 ? shade(mid, 0.93) : mid;
    });
    for (let i = 1; i < 15; i++) { g[1][i] = hi; g[i][1] = hi; g[14][i] = lo; g[i][14] = lo; }
    for (const [x, y] of [[4, 4], [5, 4], [4, 5], [10, 9], [11, 9], [11, 10]]) g[y][x] = hi;
    return bevel(g);
  };
}
function bedrockBlock() {
  const r = rng(hashStr("bedrock"));
  return bevel(voronoiTile(hashStr("bedrock"), ["#555555", "#3f3f3f", "#6a6a6a", "#2c2c2c", "#4a4a4a"], 26, 0.7).map((row) => row.map((c) => (r() < 0.1 ? "#1f1f1f" : c))));
}
function soulSandBlock() {
  const r = rng(hashStr("soulsand"));
  return bevel(tile((x, y) => {
    const hole = ((x * 3 + y * 5) % 11 === 0) || ((x + y * 7) % 13 === 0);
    return hole ? "#3b2c25" : pick(r, ["#5a4538", "#654d3f", "#51402f"]);
  }));
}
function sandstoneBlock() {
  const r = rng(hashStr("sandstone"));
  return bevel(tile((x, y) => (y === 3 || y === 12 ? "#c2b078" : pick(r, ["#dccf94", "#d4c78a", "#e2d59c"]))));
}
function netherBrickBlock() {
  return brickBlock("netherbricks", "#4a232a", "#2a1217")();
}
function craftingTable() {
  const r = rng(hashStr("crafting"));
  return bevel(tile((x, y) => {
    if (x === 0 || y === 0 || x === 15 || y === 15) return "#5a3d1e";
    if (x === 1 || y === 1 || x === 14 || y === 14) return "#8a6a3a";
    if (x === 5 || x === 10 || y === 5 || y === 10) return "#6a4a24";
    return pick(r, ["#b08848", "#a67f40", "#bb9455"]);
  }));
}
function furnaceBlock() {
  const base = bevel(voronoiTile(hashStr("furnace"), ["#7d7d7d", "#8c8c8c", "#707070", "#999999"], 12, 0.7));
  for (let y = 2; y <= 4; y++) for (let x = 3; x <= 12; x++) base[y][x] = y === 2 ? "#4a4a4a" : "#232323";
  for (let y = 7; y <= 13; y++) for (let x = 3; x <= 12; x++) base[y][x] = y === 7 || x === 3 ? "#454545" : "#1a1a1a";
  for (const [x, y] of [[5, 12], [6, 12], [9, 12], [7, 11], [8, 11]]) base[y][x] = "#e8711c";
  base[12][7] = base[12][8] = "#ffb02a";
  return base;
}
function tntBlock() {
  const r = rng(hashStr("tnt"));
  const g = tile((x, y) => (y >= 5 && y <= 11 ? pick(r, ["#e8e0d0", "#dcd4c2"]) : pick(r, ["#d02a1e", "#c42418", "#da3427"])));
  const T = ["###", ".#.", ".#.", ".#.", ".#."], N = ["#.#", "###", "###", "#.#", "#.#"];
  [[T, 3], [N, 7], [T, 11]].forEach(([glyph, x0]) => glyph.forEach((row, dy) => [...row].forEach((ch, dx) => { if (ch === "#") g[6 + dy][x0 + dx] = "#2a2a2a"; })));
  for (let x = 0; x < W; x++) { g[4][x] = shade(g[4][x], 0.85); g[12][x] = shade(g[12][x], 0.85); }
  return bevel(g);
}

/* ------------------------------------------------------------------ tools */
/* One silhouette per tool, recoloured per material. a/b/c = head (mid/shade/
   light), everything else is the stick. Pixel diagonals are exact, so they
   read as crisp as the real item textures. */
const OUTLINE = "#1a1522";
const HEAD = (m) => ({ a: m.mid, b: m.shade, c: m.hi });
const STICK = { h: "#8a6232", j: "#5e4120" };
function stick(g, x0, y0, x1, y1) {
  const n = Math.max(Math.abs(x1 - x0), Math.abs(y1 - y0));
  for (let i = 0; i <= n; i++) {
    const x = Math.round(x0 + ((x1 - x0) * i) / n), y = Math.round(y0 + ((y1 - y0) * i) / n);
    put(g, x, y, i % 2 ? STICK.j : STICK.h);
  }
}
const TOOL_ART = {
  sword: {
    rows: [
      "..............cc",
      ".............cac",
      "............cab.",
      "...........cab..",
      "..........cab...",
      ".........cab....",
      "........cab.....",
      ".......cab......",
      "...jj.cab.......",
      "....jjab........",
      ".....jj.........",
      "....hjjj........",
      "...hj..jj.......",
      "..hj............",
      ".hj.............",
      "hj..............",
    ], handle: false,
  },
  pickaxe: {
    rows: [
      "................",
      ".......cccc.....",
      "....ccca..bbb...",
      "...cca......bb..",
      "..ca..........b.",
      "..a.....hj....b.",
      "........hj......",
      ".......hj.......",
      "......hj........",
      ".....hj.........",
      "....hj..........",
      "...hj...........",
      "..hj............",
      ".hj.............",
      "hj..............",
      "j...............",
    ], handle: false,
  },
  axe: {
    rows: [
      "................",
      "......ccc.......",
      ".....ccaaa......",
      ".....ccaaaab....",
      "......caaaabb...",
      "......aaa.hjbb..",
      ".......b.hj.....",
      ".......bhj......",
      "......hj........",
      ".....hj.........",
      "....hj..........",
      "...hj...........",
      "..hj............",
      ".hj.............",
      "hj..............",
      "j...............",
    ], handle: false,
  },
  shovel: {
    rows: [
      "...........cccc.",
      "..........caaaab",
      "..........caaaab",
      "..........aaaabb",
      "...........abbb.",
      "..........hj....",
      ".........hj.....",
      "........hj......",
      ".......hj.......",
      "......hj........",
      ".....hj.........",
      "....hj..........",
      "...hj...........",
      "..hj............",
      ".hj.............",
      "hj..............",
    ], handle: false,
  },
  hoe: {
    rows: [
      "................",
      "....cccc........",
      "...caaaabb......",
      "...ab..bbhj.....",
      "...a.....hj.....",
      "........hj......",
      ".......hj.......",
      "......hj........",
      ".....hj.........",
      "....hj..........",
      "...hj...........",
      "..hj............",
      ".hj.............",
      "hj..............",
      "j...............",
      "................",
    ], handle: false,
  },
};
const MATERIALS = {
  wood: { name: "Wooden", c: { hi: "#c29a5b", mid: "#a47a3c", shade: "#7a5a2a" } },
  stone: { name: "Stone", c: { hi: "#b4b4b4", mid: "#8a8a8a", shade: "#5f5f5f" } },
  iron: { name: "Iron", c: { hi: "#f2f2f2", mid: "#cdcdcd", shade: "#8e8e8e" } },
  gold: { name: "Golden", c: { hi: "#fff27a", mid: "#f5cc2a", shade: "#b88a10" } },
  diamond: { name: "Diamond", c: { hi: "#b6fff6", mid: "#4be0d0", shade: "#1f8f9a" } },
  netherite: { name: "Netherite", c: { hi: "#7a6f74", mid: "#4b4247", shade: "#2c2629" } },
};
const TOOL_NAMES = { sword: "Sword", pickaxe: "Pickaxe", axe: "Axe", shovel: "Shovel", hoe: "Hoe" };
function toolSprite(shape, mat) {
  return () => {
    const g = art(TOOL_ART[shape].rows, { ...HEAD(mat), ...STICK });
    return outline(g, OUTLINE);
  };
}

/* ------------------------------------------------------------------ items */
const sprite = (build, line = OUTLINE) => () => { const g = blank(); build(g); return outline(g, line); };

function ingot(g, [hi, mid, shd]) {
  /* a flat, front-on slab: bevelled outer bar with a slightly raised face */
  paint(g, fillRect(maskNew(), 1, 5, 14, 6), { hi, mid, shade: shd });
  paint(g, fillRect(maskNew(), 3, 6, 10, 4), { hi: shade(hi, 1.0), mid: shade(mid, 1.08), shade: mid });
}
const INGOTS = {
  iron: { name: "Iron Ingot", c: ["#f4f4f4", "#d4d4d4", "#9a9a9a"] },
  gold: { name: "Gold Ingot", c: ["#fff58a", "#f5cc2a", "#b88a10"] },
  copper: { name: "Copper Ingot", c: ["#f2a27a", "#c4714f", "#8a4a2e"] },
  netherite: { name: "Netherite Ingot", c: ["#7a6f74", "#4b4247", "#2c2629"] },
};
const DIAMOND_ART = [
  "................",
  "................",
  "................",
  ".....cccccc.....",
  "....cwwcccaab...",
  "...cwcccccaaab..",
  "..cwccccccaaaab.",
  "..ccccccaaaaaab.",
  "...caaaaaaaaabb.",
  "....caaaaaaabb..",
  ".....aaaaabbb...",
  "......aaabbb....",
  ".......abb......",
  "................",
  "................",
  "................",
];
const gemArt = (rows, [w, c, a, b]) => sprite((g) => { Object.assign(g, art(rows, { w, c, a, b })); }, shade(b, 0.55));
const lump = (cx, cy, r, tones, seed) => sprite((g) => {
  const rr = rng(hashStr(seed));
  for (let y = 0; y < W; y++) for (let x = 0; x < W; x++) {
    const d = Math.hypot(x + 0.5 - cx, y + 0.5 - cy) + (rr() - 0.5) * 1.6;
    if (d > r) continue;
    const lit = x + y < cx + cy - 1, dark = x + y > cx + cy + 2;
    g[y][x] = lit ? tones[0] : dark ? tones[2] : tones[1];
  }
});
const APPLE_ROWS = [
  "................",
  "..........ggg...",
  "........sgggg...",
  ".......s........",
  "....rrr.srrr....",
  "...rhrrrrrrrr...",
  "..rhhrrrrrrrrr..",
  "..rhrrrrrrrrrr..",
  "..rrrrrrrrrrdr..",
  "..rrrrrrrrrrdr..",
  "..rrrrrrrrrddr..",
  "...rrrrrrrrdd...",
  "....rrrrrrdd....",
  ".....rrrrdd.....",
  "................",
  "................",
];
const BREAD_ROWS = [
  "................",
  "................",
  "................",
  "................",
  "....bbbbbbbb....",
  "...bhhhhhhhhb...",
  "..bhhllhhllhhb..",
  ".bhhhhhhhhhhhhb.",
  ".bhmmmmmmmmmmhb.",
  ".bmmmmmmmmmmmmb.",
  "..bmmmmmmmmmmb..",
  "...bbbbbbbbbb...",
  "................",
  "................",
  "................",
  "................",
];
const ARROW_ROWS = [
  "..............cc",
  ".............cac",
  "............cab.",
  "...........hj...",
  "..........hj....",
  ".........hj.....",
  "........hj......",
  ".......hj.......",
  "......hj........",
  ".....hj.........",
  "..ww.j..........",
  ".wwwww..........",
  ".ww..w..........",
  "................",
  "................",
  "................",
];
const TORCH_ROWS = [
  "................",
  "................",
  "......yy........",
  ".....yooy.......",
  ".....yooy.......",
  "......yy........",
  "......hh........",
  "......hh........",
  "......hj........",
  "......hj........",
  "......hj........",
  "......hj........",
  "......hj........",
  "......hj........",
  "................",
  "................",
];
const REDSTONE_ROWS = [
  "................",
  "................",
  "................",
  "................",
  "......rr........",
  ".....rRRr.......",
  "....rRRRRr..rr..",
  "...rRRrRRRrrRRr.",
  "..rRRRRRRRRRRRRr",
  "..rRRRRRRRRRRRdr",
  "...rrdRRRRRRddr.",
  "....rrdddddrrr..",
  "......rrrrr.....",
  "................",
  "................",
  "................",
];


/* -------------------------------------------------------- armor & more items */
const ARMOR_ART = {
  helmet: [
    "................", "................",
    "....cccccccc....", "...caaaaaaaab...", "..caaaaaaaaaab..", "..caaaaaaaaaab..", "..caaaaaaaaaab..",
    "..caaa....baab..", "..caab....baab..", "..cab......bab..", "..bb........bb..",
    "................", "................", "................", "................", "................",
  ],
  chestplate: [
    "................",
    "..ccc......ccc..", ".caaaac..caaaab.", ".caaaaacaaaaaab.", ".caaaaaaaaaaaab.", ".cabbaaaaaabbab.",
    "..bb.caaaaab.bb.", ".....caaaaab....", ".....caaaaab....", ".....caaaaab....", ".....caaaaab....",
    ".....caaaaab....", ".....bbbbbbb....",
    "................", "................", "................",
  ],
  leggings: [
    "................", "................",
    "..cccccccccccc..", "..caaaaaaaaaab..", "..caaaaaaaaaab..", "..caaaabbaaaab..",
    "..caaab..caaab..", "..caaab..caaab..", "..caaab..caaab..", "..caaab..caaab..", "..caaab..caaab..",
    "..bbbb...bbbb...",
    "................", "................", "................", "................",
  ],
  boots: [
    "................", "................", "................", "................", "................",
    "..caab....caab..", "..caab....caab..", "..caab....caab..", "..caab....caab..",
    ".caaaab..caaaab.", ".bbbbbb..bbbbbb.",
    "................", "................", "................", "................", "................",
  ],
};
const ARMOR_NAMES = { helmet: "Helmet", chestplate: "Chestplate", leggings: "Leggings", boots: "Boots" };
const ARMOR_MATS = {
  iron: { name: "Iron", c: { hi: "#f4f4f4", mid: "#d0d0d0", shade: "#8e8e8e" } },
  gold: { name: "Golden", c: { hi: "#fff27a", mid: "#f5cc2a", shade: "#b88a10" } },
  diamond: { name: "Diamond", c: { hi: "#b6fff6", mid: "#4be0d0", shade: "#1f8f9a" } },
  netherite: { name: "Netherite", c: { hi: "#7a6f74", mid: "#4b4247", shade: "#2c2629" } },
};
const armorSprite = (piece, m) => () => outline(art(ARMOR_ART[piece], { a: m.mid, b: m.shade, c: m.hi }), OUTLINE);

const blob = (g, cx, cy, rx, ry, color, seed) => {
  const r = rng(hashStr(seed));
  for (let y = 0; y < W; y++) for (let x = 0; x < W; x++) {
    const d = ((x + 0.5 - cx) / rx) ** 2 + ((y + 0.5 - cy) / ry) ** 2 + (r() - 0.5) * 0.25;
    if (d <= 1) g[y][x] = color(x, y, d);
  }
};
const CARROT = sprite((g) => {
  paint(g, fillPoly(maskNew(), [[2, 14.2], [4.4, 7.6], [10.6, 3.4], [13.2, 5.8], [8.4, 11.6]]), { hi: "#ffb04a", mid: "#f58a1f", shade: "#c2620f" });
  for (const [x, y] of [[7, 8], [9, 7], [6, 11], [10, 10]]) if (g[y][x]) g[y][x] = "#c2620f";
  for (const [x, y] of [[11, 1], [12, 1], [13, 2], [12, 2], [10, 2], [14, 3], [13, 3]]) put(g, x, y, "#4fa83a");
  put(g, 12, 1, "#78c250");
});
const COOKIE = sprite((g) => {
  blob(g, 8, 8, 5.6, 5.4, (x, y) => (x + y < 14 ? "#d9a45a" : x + y > 19 ? "#b0782f" : "#c68b3e"), "cookie");
  for (const [x, y] of [[5, 5], [9, 4], [10, 8], [6, 9], [8, 11], [4, 8], [11, 11]]) { put(g, x, y, "#4a2a14"); }
});
const STEAK = sprite((g) => {
  blob(g, 8, 8.6, 6.2, 4.8, (x, y) => ((x + y) % 5 === 0 ? "#5a2a14" : x + y < 14 ? "#b0653a" : "#8a4a2a"), "steak");
  for (const [x, y] of [[4, 7], [5, 7], [11, 10], [12, 10]]) put(g, x, y, "#e8d8c0");
});
const PORKCHOP = sprite((g) => {
  blob(g, 7.4, 8.6, 5.8, 4.6, (x, y) => (x + y < 13 ? "#e8a08a" : x + y > 18 ? "#c07a68" : "#d58f7a"), "pork");
  blob(g, 12.4, 5.4, 2.1, 2.1, () => "#f2eee2", "pork-bone");
  for (const [x, y] of [[5, 7], [6, 8], [8, 7]]) put(g, x, y, "#a85a48");
});
const MELON_SLICE = sprite((g) => {
  for (let y = 0; y < W; y++) for (let x = 0; x < W; x++) {
    const d = Math.hypot(x + 0.5 - 8, y + 0.5 - 4);
    if (y < 4 || d > 9.2) continue;
    g[y][x] = d > 8.2 ? "#2f6a1c" : d > 7.2 ? "#a8d878" : "#e8372b";
  }
  for (const [x, y] of [[5, 7], [8, 9], [11, 7], [8, 6], [6, 10], [10, 10]]) put(g, x, y, "#1a1a1a");
});
const BOW = sprite((g) => {
  for (let t = -1.15; t <= 1.15; t += 0.03) {
    const x = Math.round(3 + 9.5 * Math.cos(t)), y = Math.round(8 + 7.4 * Math.sin(t));
    put(g, x, y, Math.abs(t) > 0.8 ? "#5e4120" : "#8a6232"); put(g, x - 1, y, "#6a4a26");
  }
  stick(g, 6, 1, 6, 15);
  for (let y = 2; y < 15; y++) put(g, 6, y, "#e8e4d8");
});
const BUCKET = sprite((g) => {
  paint(g, fillPoly(maskNew(), [[2.6, 5], [13.4, 5], [11.2, 14.4], [4.8, 14.4]]), { hi: "#f0f0f0", mid: "#c8c8c8", shade: "#8e8e8e" });
  for (let x = 3; x <= 12; x++) put(g, x, 5, "#3a3a3a");
  for (let x = 4; x <= 11; x++) put(g, x, 6, "#555555");
});
const ringed = (g, cx, cy, ring, inner) => {
  for (let y = 0; y < W; y++) for (let x = 0; x < W; x++) {
    const d = Math.hypot(x + 0.5 - cx, y + 0.5 - cy);
    if (d <= 6.8) g[y][x] = d > 5.2 ? (x + y < 15 ? ring[0] : ring[1]) : inner;
  }
};
const COMPASS = sprite((g) => {
  ringed(g, 8, 8, ["#e0e0e0", "#8e8e8e"], "#3b3b46");
  for (const [x, y] of [[8, 8], [7, 7], [6, 6], [5, 5]]) put(g, x, y, "#e83030");
  for (const [x, y] of [[9, 9], [10, 10], [11, 11]]) put(g, x, y, "#f0f0f0");
});
const CLOCK = sprite((g) => {
  ringed(g, 8, 8, ["#fff27a", "#b88a10"], "#f4ecc0");
  for (let y = 4; y <= 8; y++) put(g, 8, y, "#2a2a2a");
  for (const [x, y] of [[9, 8], [10, 8], [11, 8]]) put(g, x, y, "#2a2a2a");
});
const BOOK = sprite((g) => {
  fillRectColor(g, 3, 2, 10, 12, "#7a4a22");
  fillRectColor(g, 4, 2, 9, 12, "#8f5a2a");
  fillRectColor(g, 3, 2, 1, 12, "#5e3a18");
  fillRectColor(g, 5, 4, 6, 2, "#d4b45a");
  fillRectColor(g, 12, 3, 1, 10, "#f0ead8");
});
function fillRectColor(g, x0, y0, w, h, c) { for (let y = y0; y < y0 + h; y++) for (let x = x0; x < x0 + w; x++) put(g, x, y, c); }
const BONE = sprite((g) => {
  const body = { hi: "#ffffff", mid: "#e8e4d8", shade: "#b4b0a2" };
  paint(g, line(maskNew(), 4, 11, 11, 4, 2), body);
  for (const [x, y] of [[2, 11], [3, 12], [2, 12], [4, 13], [3, 13], [11, 2], [12, 3], [11, 3], [13, 4], [12, 4]]) put(g, x, y, "#e8e4d8");
  for (const [x, y] of [[2, 11], [11, 2]]) put(g, x, y, "#ffffff");
});

/* ---------------------------------------------------------- mob faces (8x8) */
const MOBS = [
  { id: "creeper", name: "Creeper", pal: { k: "#101010" }, tones: ["#4fa83a", "#5cb846", "#3f8f2f", "#6cc653"],
    art: ["aaaaaaaa", "aaaaaaaa", "akkaakka", "akkaakka", "aaakkaaa", "aakkkkaa", "aakkkkaa", "aakaakaa"] },
];
function mobGrid(m) {
  const r = rng(hashStr(m.id));
  const g = blank();
  m.art.forEach((row, y) => [...row].forEach((ch, x) => {
    const c = ch === "a" ? pick(r, m.tones) : m.pal[ch];
    if (!c) return;
    for (let dy = 0; dy < 2; dy++) for (let dx = 0; dx < 2; dx++) put(g, x * 2 + dx, y * 2 + dy, c);
  }));
  return g;
}

/* ----------------------------------------------------------- the catalog */
const ENTRIES = [];
const add = (id, name, category, draw) => ENTRIES.push({ id, name, category, draw });

/* blocks */
add("grass", "Grass Block", "blocks", grassBlock);
add("dirt", "Dirt", "blocks", plainBlock("dirt", DIRT));
add("stone", "Stone", "blocks", plainBlock("stone", STONE));
add("cobble", "Cobblestone", "blocks", () => bevel(voronoiTile(hashStr("cobble"), ["#7d7d7d", "#8c8c8c", "#707070", "#999999"], 12, 0.7)));
add("mossy-cobble", "Mossy Cobblestone", "blocks", () => bevel(voronoiTile(hashStr("mossy"), ["#6f8a5c", "#7d7d7d", "#5f7a4c", "#8c9a78"], 12, 0.7)));
add("stone-bricks", "Stone Bricks", "blocks", stoneBrickBlock("stonebricks", ["#868686", "#7d7d7d", "#8f8f8f"], "#5a5a5a"));
add("bricks", "Bricks", "blocks", brickBlock("bricks", "#a8503a", "#c9bfae"));
add("sand", "Sand", "blocks", plainBlock("sand", ["#e3d49a", "#d8c88a", "#eadda9", "#cfbf7e"]));
add("sandstone", "Sandstone", "blocks", sandstoneBlock);
add("gravel", "Gravel", "blocks", plainBlock("gravel", ["#858085", "#706b70", "#9a959a", "#625e62"], 1));
add("clay", "Clay", "blocks", plainBlock("clay", ["#a4a9b8", "#9499a9", "#b0b5c4"]));
add("terracotta", "Terracotta", "blocks", plainBlock("terracotta", ["#9a5a3a", "#8c4f31", "#a8664a"]));
add("oak-planks", "Oak Planks", "blocks", planksBlock("oakp", { light: "#c29a5b", mid: "#b08848", dark: "#9a7538", line: "#6f5424" }));
add("spruce-planks", "Spruce Planks", "blocks", planksBlock("sprucep", { light: "#8a6a3c", mid: "#785a30", dark: "#664b27", line: "#3d2c14" }));
add("birch-planks", "Birch Planks", "blocks", planksBlock("birchp", { light: "#d8c88e", mid: "#c9b87c", dark: "#b8a66a", line: "#8a7a44" }));
add("dark-planks", "Dark Oak Planks", "blocks", planksBlock("darkp", { light: "#4a3220", mid: "#3e2a1a", dark: "#33221a", line: "#1e140c" }));
add("oak-log", "Oak Log", "blocks", logBlock("oakl", ["#4d3a22", "#5c452a", "#6b4f30", "#7a5a38"]));
add("birch-log", "Birch Log", "blocks", () => {
  const g = logBlock("birchl", ["#d2cebd", "#dedacb", "#e8e4d6", "#f2eee2"])();
  const r = rng(hashStr("birch-marks"));
  for (let i = 0; i < 7; i++) {
    const x = 1 + Math.floor(r() * 11), y = 1 + Math.floor(r() * 14), len = 2 + Math.floor(r() * 3);
    for (let k = 0; k < len; k++) put(g, x + k, y, k === 0 || k === len - 1 ? "#6b6a62" : "#3a3a36");
  }
  return g;
});
add("spruce-log", "Spruce Log", "blocks", logBlock("sprucel", ["#2e2014", "#3b2a1a", "#47331f", "#553d26"]));
add("leaves", "Oak Leaves", "blocks", leavesBlock);
add("crafting-table", "Crafting Table", "blocks", craftingTable);
add("furnace", "Furnace", "blocks", furnaceBlock);
add("tnt", "TNT", "blocks", tntBlock);
add("bookshelf", "Bookshelf", "blocks", bookshelfBlock);
add("pumpkin", "Pumpkin", "blocks", pumpkinBlock);
add("melon", "Melon", "blocks", melonBlock);
add("hay", "Hay Bale", "blocks", hayBlock);
add("cactus", "Cactus", "blocks", cactusBlock);
add("snow", "Snow", "blocks", plainBlock("snow", ["#f4f8fc", "#e8eff6", "#dde6f0"]));
add("ice", "Ice", "blocks", waveBlock("ice", ["#a8d4f2", "#bfe0f8", "#8fc4ec", "#d2ecfc"]));
add("lava", "Lava", "blocks", waveBlock("lava", ["#e8420a", "#ff7a14", "#ffb02a", "#c42f08"]));
add("water", "Water", "blocks", waveBlock("water", ["#2f5fd0", "#3a73e0", "#2650b8", "#4a86ee"]));
add("obsidian", "Obsidian", "blocks", plainBlock("obsidian", ["#1a1226", "#241838", "#140d1f", "#2e1f4a"], 1));
add("bedrock", "Bedrock", "blocks", bedrockBlock);
add("netherrack", "Netherrack", "blocks", plainBlock("netherrack", ["#6e2f2f", "#7d3838", "#5f2828", "#8a4242"], 1));
add("nether-bricks", "Nether Bricks", "blocks", netherBrickBlock);
add("soul-sand", "Soul Sand", "blocks", soulSandBlock);
add("glowstone", "Glowstone", "blocks", () => bevel(voronoiTile(hashStr("glow"), ["#ffd45a", "#ffe27a", "#f2b53a", "#ffcb48"], 14, 0.78)));
add("end-stone", "End Stone", "blocks", plainBlock("endstone", ["#dcd9a0", "#e6e3ae", "#cfcc92", "#d4d199"]));

/* ores & mineral blocks */
for (const [id, name, veins, bright] of [
  ["coal", "Coal Ore", ["#1c1c1c", "#2c2c2c", "#3a3a3a"], "#4a4a4a"],
  ["iron", "Iron Ore", ["#d8a888", "#c49474", "#b88468"], "#ecc8ae"],
  ["copper", "Copper Ore", ["#e07b4b", "#c4633a", "#4fb894"], "#f2a27a"],
  ["gold", "Gold Ore", ["#f5c518", "#ffd84a", "#e0aa10"], "#fff6a0"],
  ["redstone", "Redstone Ore", ["#d42a1e", "#e8281e", "#b01a12"], "#ff6a5a"],
  ["lapis", "Lapis Ore", ["#2a4fc2", "#1f3f9e", "#3a66e0"], "#8aa8ff"],
  ["diamond", "Diamond Ore", ["#4be0d0", "#2cc4b6", "#7af0e4"], "#d6fffb"],
  ["emerald", "Emerald Ore", ["#2fc468", "#1b9a4e", "#3fe07a"], "#c8ffd8"],
  ["quartz", "Nether Quartz Ore", ["#e8e0d0", "#d4cbb8", "#f4efe4"], "#ffffff"],
]) add(`${id}-ore`, name, "ores", oreBlock(`${id}-ore`, veins, bright));
for (const [id, name, tones] of [
  ["iron", "Block of Iron", ["#f2f2f2", "#d8d8d8", "#a8a8a8"]],
  ["gold", "Block of Gold", ["#fff58a", "#f9d92f", "#c8960f"]],
  ["diamond", "Block of Diamond", ["#c8fff8", "#62e8da", "#2aa6b3"]],
  ["emerald", "Block of Emerald", ["#c8ffd8", "#3fd070", "#1b9a4e"]],
  ["lapis", "Block of Lapis Lazuli", ["#5a80e8", "#2f55c8", "#1c3a96"]],
  ["redstone", "Block of Redstone", ["#ff6a5a", "#d42a1e", "#8a1410"]],
  ["coal", "Block of Coal", ["#4a4a4a", "#2a2a2a", "#161616"]],
]) add(`${id}-block`, name, "ores", mineralBlock(`${id}-block`, tones));

/* wool (the 16 dye colours) */
for (const [id, name, base] of [
  ["white", "White", "#e9ecec"], ["light-gray", "Light Gray", "#8e8e86"], ["gray", "Gray", "#3e4447"], ["black", "Black", "#141519"],
  ["brown", "Brown", "#724728"], ["red", "Red", "#a12722"], ["orange", "Orange", "#f07613"], ["yellow", "Yellow", "#f8c527"],
  ["lime", "Lime", "#70b919"], ["green", "Green", "#546d1b"], ["cyan", "Cyan", "#158991"], ["light-blue", "Light Blue", "#3aafd9"],
  ["blue", "Blue", "#35399d"], ["purple", "Purple", "#792aac"], ["magenta", "Magenta", "#bd44b3"], ["pink", "Pink", "#ed8dac"],
]) add(`wool-${id}`, `${name} Wool`, "wool", woolBlock(`wool-${id}`, base));

/* tools */
for (const [mid, mat] of Object.entries(MATERIALS)) {
  for (const shape of Object.keys(TOOL_ART)) add(`${mid}-${shape}`, `${mat.name} ${TOOL_NAMES[shape]}`, "tools", toolSprite(shape, mat.c));
}

/* items */
add("item-diamond", "Diamond", "items", gemArt(DIAMOND_ART, ["#e6fffd", "#8ff2e8", "#34c9bd", "#1b8f98"]));
add("item-emerald", "Emerald", "items", gemArt(DIAMOND_ART, ["#d8ffe4", "#6df09a", "#22b457", "#12783a"]));
for (const [id, ig] of Object.entries(INGOTS)) add(`ingot-${id}`, ig.name, "items", sprite((g) => ingot(g, ig.c)));
add("item-coal", "Coal", "items", lump(8, 8.6, 5.4, ["#4a4a4a", "#2c2c2c", "#171717"], "coal"));
add("item-lapis", "Lapis Lazuli", "items", lump(8, 8.6, 5.4, ["#5a80e8", "#2f55c8", "#1c3a96"], "lapis"));
add("item-redstone", "Redstone Dust", "items", sprite((g) => Object.assign(g, art(REDSTONE_ROWS, { r: "#b01a12", R: "#e8281e", d: "#7a0f0a" })), "#3a0a08"));
add("item-torch", "Torch", "items", sprite((g) => Object.assign(g, art(TORCH_ROWS, { y: "#e8711c", o: "#ffd84a", h: "#8a6232", j: "#5e4120" }))));
add("item-bow", "Bow", "items", BOW);
add("item-bucket", "Bucket", "items", BUCKET);
add("item-compass", "Compass", "items", COMPASS);
add("item-clock", "Clock", "items", CLOCK);
add("item-book", "Book", "items", BOOK);
add("item-bone", "Bone", "items", BONE);
add("item-arrow", "Arrow", "items", sprite((g) => Object.assign(g, art(ARROW_ROWS, { c: "#d0d0d0", a: "#9a9a9a", b: "#6a6a6a", h: "#8a6232", j: "#5e4120", w: "#f0f0f0" }))));


/* armor */
for (const [mid, mat] of Object.entries(ARMOR_MATS)) {
  for (const piece of Object.keys(ARMOR_ART)) add(`${mid}-${piece}`, `${mat.name} ${ARMOR_NAMES[piece]}`, "armor", armorSprite(piece, mat.c));
}

/* food */
add("food-apple", "Apple", "food", sprite((g) => Object.assign(g, art(APPLE_ROWS, { r: "#d62a22", h: "#ff7a6a", d: "#9a1612", s: "#6a4420", g: "#4fa83a" }))));
add("food-golden-apple", "Golden Apple", "food", sprite((g) => Object.assign(g, art(APPLE_ROWS, { r: "#f5cc2a", h: "#fff6a0", d: "#c8960f", s: "#6a4420", g: "#4fa83a" }))));
add("food-bread", "Bread", "food", sprite((g) => Object.assign(g, art(BREAD_ROWS, { b: "#8a5a22", h: "#d49a4a", l: "#e8b868", m: "#c0803a" }))));
add("food-carrot", "Carrot", "food", CARROT);
add("food-cookie", "Cookie", "food", COOKIE);
add("food-steak", "Steak", "food", STEAK);
add("food-porkchop", "Porkchop", "food", PORKCHOP);
add("food-melon", "Melon Slice", "food", MELON_SLICE);

/* mobs */
for (const m of MOBS) add(m.id, m.name, "mobs", () => mobGrid(m));

/* icons from earlier versions keep working (they just show the closest new art) */
const LEGACY = { "item-apple": "food-apple", "item-golden-apple": "food-golden-apple", "item-bread": "food-bread", "gem-diamond": "item-diamond", "gem-emerald": "item-emerald", "ingot-steel": "ingot-iron", "ingot-silver": "ingot-iron", mossling: "creeper" };

export const ICON_CATEGORIES = [
  { id: "blocks", label: "Blocks" },
  { id: "ores", label: "Ores" },
  { id: "wool", label: "Wool" },
  { id: "tools", label: "Tools" },
  { id: "items", label: "Items" },
  { id: "armor", label: "Armor" },
  { id: "food", label: "Food" },
  { id: "mobs", label: "Mobs" },
];
export const ICONS = ENTRIES.map(({ id, name, category }) => ({ id, name, category }));

/* ------------------------------------------------------------ rendering */
const byId = new Map(ENTRIES.map((e) => [e.id, e]));
for (const [old, now] of Object.entries(LEGACY)) if (!byId.has(old)) byId.set(old, byId.get(now));
const uriCache = new Map();

export function iconGrid(id) {
  const e = byId.get(id);
  return e ? e.draw() : null;
}
export function iconName(id) { return byId.get(id)?.name ?? null; }
export function iconDataUri(id) {
  if (uriCache.has(id)) return uriCache.get(id);
  const grid = iconGrid(id);
  if (!grid) return null;
  let rects = "";
  for (let y = 0; y < W; y++) {
    let x = 0;
    while (x < W) {
      const c = grid[y][x];
      if (!c) { x++; continue; }
      let run = 1;
      while (x + run < W && grid[y][x + run] === c) run++;
      rects += `<rect x="${x}" y="${y}" width="${run}" height="1" fill="${c}"/>`;
      x += run;
    }
  }
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${W} ${W}" shape-rendering="crispEdges">${rects}</svg>`;
  const uri = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(svg);
  uriCache.set(id, uri);
  return uri;
}
