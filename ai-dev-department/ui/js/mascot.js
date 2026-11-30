/* Маскот AIDD — пиксель-арт из <rect>, покадровая анимация (CSS steps / step-end).
   Холст 18×16 «пикселей»: персонаж 16×12 (строки 3–14), над головой — место для точек «думает»,
   внизу — клавиатура для «печатает». Цвета — токены --mascot / --mascot-shade / --mascot-hi.
   Состояние меняется классом: .mascot--idle | --typing | --thinking | --done | --error.
   API: Mascot.create({variant, size, state}) → element; Mascot.setState(el, s); Mascot.setVariant(v). */
(function () {
  const W = 18, H = 16, OX = 1, OY = 3; // холст и смещение персонажа

  // b — основа, s — тень, h — блик, e — глаз (вырез, прозрачный), . — пусто
  const VARIANTS = {
    sova: {
      name: "Сова",
      note: "Пучки перьев врозь, два лицевых диска и клюв. Силуэт — «рожки» в стороны.",
      rows: [
        "b..............b",
        "bb............bb",
        ".bbbbbbbbbbbbbb.",
        ".bbhhhbbbbhhhbb.",
        ".bhhhhhbbhhhhhb.",
        ".bhheehbbheehhb.",
        ".bhheehssheehhb.",
        ".bbhhhbbbbhhhbb.",
        "sbbbbbbbbbbbbbbs",
        "ssbbbhbhhbhbbbss",
        ".sbbbbbbbbbbbbs.",
        "....ss....ss....",
      ],
    },
    kot: {
      name: "Кот",
      note: "Уши-треугольники и хвост справа. Сидит, хвост даёт асимметричный силуэт.",
      rows: [
        "..b........b....",
        ".bbb......bbb...",
        ".bhbbbbbbbbhb...",
        ".bbbbbbbbbbbb...",
        ".bbeebbbbeebb...",
        ".bbeebbbbeebb..b",
        ".bbbbbhhbbbbb..b",
        "..bbbbbbbbbb..bb",
        "..bbbbbbbbbb.bb.",
        "..bbhhhhhhbbbb..",
        "..bbhhhhhhbb....",
        "..sss....sss....",
      ],
    },
    rostok: {
      name: "Росток",
      note: "Боб-капля с двумя листками на макушке. Самый простой силуэт, держится и в 20 px.",
      rows: [
        "....hhh..hhh....",
        ".....hhhhhh.....",
        ".......ss.......",
        ".....bbbbbb.....",
        "...bbbbbbbbbb...",
        "..bbhbbbbbbbbb..",
        "..bheebbbbeebb..",
        "..bbeebbbbeebb..",
        "..bbbbbssbbbbb..",
        "..bbbbbbbbbbbb..",
        "...sbbbbbbbbs...",
        "....ss....ss....",
      ],
    },
  };

  const STATES = ["idle", "typing", "thinking", "done", "error"];
  const STATE_NAMES = { idle: "Покой", typing: "Печатает", thinking: "Думает", done: "Готово", error: "Ошибка" };

  // ---------- построение кадров ----------
  const blank = () => Array.from({ length: H }, () => Array(W).fill("."));
  const clone = (g) => g.map((r) => r.slice());

  function charGrid(v) { return VARIANTS[v].rows.map((r) => r.split("")); }

  function eyes(cg) { // координаты глаз в сетке персонажа, сгруппированные по строкам
    const cells = [];
    cg.forEach((r, y) => r.forEach((c, x) => { if (c === "e") cells.push([x, y]); }));
    const ys = [...new Set(cells.map((c) => c[1]))].sort((a, b) => a - b);
    return { cells, top: ys[0], bottom: ys[ys.length - 1] };
  }

  function eyeMode(cg, mode) {
    const g = clone(cg), E = eyes(cg);
    if (mode === "closed") E.cells.forEach(([x, y]) => { if (y === E.top) g[y][x] = "b"; });
    if (mode === "happy") E.cells.forEach(([x, y]) => { if (y === E.bottom) g[y][x] = "b"; });
    if (mode === "up" || mode === "down") { // взгляд вверх/вниз: глаз сдвигается на 1 пиксель
      const d = mode === "up" ? -1 : 1;
      const srcRow = mode === "up" ? E.top - 1 : E.bottom + 1; // ряд, который закроет глаз
      const vacRow = mode === "up" ? E.bottom : E.top;         // ряд, который освободится
      E.cells.forEach(([x, y]) => { if (y === vacRow) { const c = cg[srcRow][x]; g[y][x] = c === "." ? "b" : c; } });
      E.cells.forEach(([x, y]) => { g[y + d][x] = "e"; });
    }
    return g;
  }

  function sag(cg) { // «сник»: голова опускается на 1 пиксель в тело, веки полуприкрыты
    const E = eyes(cg), cut = E.bottom + 1;
    const g = clone(cg);
    for (let y = cut; y >= 1; y--) g[y] = cg[y - 1].slice();
    g[0] = Array(16).fill(".");
    for (let x = 0; x < 16; x++) if (g[E.top + 1][x] === "e") g[E.top + 1][x] = "s";
    return g;
  }

  function place(canvas, cg, dx = 0, dy = 0) {
    cg.forEach((r, y) => r.forEach((c, x) => {
      if (c === ".") return;
      const cx = x + OX + dx, cy = y + OY + dy;
      if (cx >= 0 && cx < W && cy >= 0 && cy < H) canvas[cy][cx] = c;
    }));
    return canvas;
  }

  function keyboard(canvas, lit = []) {
    for (let x = 1; x <= 16; x++) { canvas[12][x] = "k"; canvas[13][x] = "k"; canvas[14][x] = "k"; }
    for (let x = 2; x <= 15; x += 2) canvas[13][x] = lit.includes(x) ? "Y" : "y";
    return canvas;
  }

  function paw(canvas, x, down) { // лапка 2×1 цвета блика: поднята — над клавиатурой, нажата — на ней
    const y = down ? 12 : 11;
    canvas[y][x] = "h"; canvas[y][x + 1] = "h";
    return canvas;
  }

  function dots(canvas, litIndex) {
    [12, 14, 16].forEach((x, i) => { canvas[1][x] = i === litIndex ? "D" : "d"; });
    return canvas;
  }

  function frames(v, state) {
    const cg = charGrid(v);
    const base = () => place(blank(), cg);
    if (state === "idle") return [
      [base(), 2.8],
      [place(blank(), eyeMode(cg, "closed")), 0.15],
      [base(), 1.5],
      [place(blank(), cg, -1, 0), 0.5],
      [base(), 0.2],
    ];
    if (state === "typing") {
      // смотрит на клавиатуру, если глаза не упираются в ряд лапок
      const down = eyes(cg).bottom + 1 + OY < 11 ? eyeMode(cg, "down") : cg;
      const f = (lp, rp, lit) => { const c = keyboard(place(blank(), down), lit); paw(c, lp[0], lp[1]); paw(c, rp[0], rp[1]); return c; };
      return [
        [f([4, true], [11, false], [4]), 0.1],
        [f([4, false], [11, false], []), 0.1],
        [f([4, false], [11, true], [12]), 0.1],
        [f([4, false], [11, false], []), 0.1],
        [f([6, true], [10, false], [6]), 0.1],
        [f([6, false], [10, false], []), 0.1],
        [f([6, false], [10, true], [10]), 0.1],
        [f([6, false], [10, false], []), 0.1],
      ];
    }
    if (state === "thinking") {
      const up = eyeMode(cg, "up");
      return [0, 1, 2, -1].map((i) => [dots(place(blank(), up), i), i === -1 ? 0.25 : 0.25]);
    }
    if (state === "done") {
      const hp = eyeMode(cg, "happy");
      return [
        [place(blank(), hp, 0, 1), 0.1],
        [place(blank(), hp, 0, -2), 0.1],
        [place(blank(), hp, 0, -3), 0.1],
        [place(blank(), hp, 0, -2), 0.1],
        [place(blank(), hp, 0, 0), 0.1],
        [place(blank(), hp, 0, 1), 0.1],
        [place(blank(), hp, 0, 0), 0.6],
      ];
    }
    if (state === "error") {
      const s = sag(cg);
      const s2 = clone(s); for (let y = 0; y < 12; y++) for (let x = 0; x < 16; x++) if (s2[y][x] === "e") s2[y][x] = "s";
      return [[place(blank(), cg), 0.1], [place(blank(), s), 0.5], [place(blank(), s2), 0.2], [place(blank(), s), 0.6]];
    }
  }

  // ---------- рендер ----------
  const CLS = { b: "mb", s: "ms", h: "mh", k: "mk", y: "my", Y: "mY", d: "md", D: "mD" };

  function frameRects(grid, ox) { // склеиваем горизонтальные серии одного цвета в один rect
    let out = "";
    grid.forEach((r, y) => {
      let x = 0;
      while (x < W) {
        const c = r[x];
        if (c === "." || c === "e") { x++; continue; }
        let x2 = x; while (x2 + 1 < W && r[x2 + 1] === c) x2++;
        out += `<rect class="${CLS[c]}" x="${ox + x}" y="${y}" width="${x2 - x + 1}" height="1"/>`;
        x = x2 + 1;
      }
    });
    return out;
  }

  const injected = new Set();
  function ensureKeyframes(v, state, seq) {
    const id = `m-${v}-${state}`;
    if (injected.has(id)) return id;
    const total = seq.reduce((a, f) => a + f[1], 0);
    let t = 0, kf = "";
    seq.forEach((f, i) => { kf += `${((t / total) * 100).toFixed(3)}%{transform:translateX(${-i * W}px)}`; t += f[1]; });
    kf += `100%{transform:translateX(${-(seq.length - 1) * W}px)}`;
    const once = state === "done" || state === "error";
    const css = `@keyframes ${id}{${kf}}.mascot[data-variant="${v}"] .m-strip--${state}{animation:${id} ${total}s step-end ${once ? "1 forwards" : "infinite"}}`;
    const st = document.createElement("style"); st.textContent = css; document.head.appendChild(st);
    injected.add(id);
    return id;
  }

  function svgFor(v) {
    let strips = "";
    STATES.forEach((s) => {
      const seq = frames(v, s);
      ensureKeyframes(v, s, seq);
      strips += `<g class="m-strip m-strip--${s}">${seq.map((f, i) => frameRects(f[0], i * W)).join("")}</g>`;
    });
    return `<svg viewBox="0 0 ${W} ${H}" shape-rendering="crispEdges" aria-hidden="true">${strips}</svg>`;
  }

  const tr = (s) => (window.AIDD_T ? window.AIDD_T(s) : s); // the interface language (js/i18n.js)
  let currentVariant = "sova";
  try { currentVariant = localStorage.getItem("aidd.mascot") || "sova"; } catch (e) {}
  if (!VARIANTS[currentVariant]) currentVariant = "sova";

  function create({ variant, size = 48, state = "idle", label } = {}) {
    const el = document.createElement("span");
    el.className = `mascot mascot--${state}`;
    el.dataset.variant = variant || currentVariant;
    if (!variant) el.dataset.follow = "1"; // следует глобальному выбору варианта
    el.style.setProperty("--m-h", size + "px");
    el.setAttribute("role", "img");
    el.setAttribute("aria-label", label || tr(STATE_NAMES[state]));
    el.innerHTML = svgFor(el.dataset.variant);
    return el;
  }

  function setState(el, state) {
    if (!el) return;
    STATES.forEach((s) => el.classList.remove("mascot--" + s));
    // перезапуск анимации одноразовых состояний
    const strip = el.querySelector(".m-strip--" + state);
    if (strip) { strip.style.animation = "none"; void strip.getBoundingClientRect(); strip.style.animation = ""; }
    el.classList.add("mascot--" + state);
    el.setAttribute("aria-label", tr(STATE_NAMES[state]));
  }

  function setVariant(v) {
    if (!VARIANTS[v]) return;
    currentVariant = v;
    try { localStorage.setItem("aidd.mascot", v); } catch (e) {}
    document.querySelectorAll('.mascot[data-follow="1"]').forEach((el) => { el.dataset.variant = v; el.innerHTML = svgFor(v); });
  }

  window.Mascot = { create, setState, setVariant, get variant() { return currentVariant; }, VARIANTS, STATES, STATE_NAMES, W, H };
})();
