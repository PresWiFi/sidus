/* The studio's 3D scene: a suburban house turned startup office, cut away and seen from the front.
   Loaded as a module by studio.js, only when the office is shown. Models: vendor/kenney-2.0 (CC0). */
import * as THREE from "three";
import { OrbitControls } from "./vendor/three-r188/OrbitControls.js";
import { GLTFLoader } from "./vendor/three-r188/loaders/GLTFLoader.js";
import { clone as cloneSkinned } from "./vendor/three-r188/utils/SkeletonUtils.js";

const ASSETS = "/static/vendor/kenney-2.0/";    // versioned: an update gets a new folder
const FURNITURE = ["desk", "chairDesk", "computerScreen", "computerKeyboard", "computerMouse", "laptop", "bookcaseOpen",
  "bookcaseOpenLow", "books", "loungeSofa", "loungeSofaLong", "loungeChair", "tableCoffee", "televisionModern",
  "cabinetTelevision", "table", "chairCushion", "pottedPlant", "plantSmall1", "plantSmall2", "lampRoundFloor",
  "lampRoundTable", "kitchenFridge", "kitchenCabinet", "kitchenSink", "kitchenStove", "kitchenCoffeeMachine",
  "kitchenMicrowave", "rugRectangle", "rugRound", "cardboardBoxClosed", "cardboardBoxOpen", "speaker", "trashcan",
  "sideTable", "coatRackStanding"];
const FOOD = ["pizza-box", "pizza", "mug", "soda-can", "cup-coffee", "donut-sprinkles"];
const PEOPLE = ["female-a", "male-b", "female-c", "male-a", "female-e", "male-d", "female-b", "male-c", "female-f", "male-e",
  "female-d", "male-f"].map((n) => `character-${n}`);
const S = 2.3, PERSON = 2.2;    // the packs are modelled small
const MARK = { needs_you: ["!", "#d98e00"], needs_ok: ["?", "#5b4fd6"], merge: ["⇡", "#5b4fd6"], failed: ["✕", "#d03b3b"] };
const WOODS = ["#c08a52", "#8d6342", "#d9b98a", "#6f7580", "#e6e0d4", "#a9714b"];
const SEATS = ["#4b5563", "#8a3b32", "#2f6f68", "#5b4f8a", "#b07d2b", "#334e7a"];

const isDark = () => {
  const t = document.documentElement.dataset.theme;
  return t ? t === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
};

export async function createOffice(host, onPick, { low }) {
  const loader = new GLTFLoader(), models = new Map();
  const load = async (dir, name) => models.set(name, await loader.loadAsync(`${ASSETS}${dir}/${name}.glb`));
  await Promise.all([...FURNITURE.map((n) => load("furniture", n)), ...FOOD.map((n) => load("food", n)),
    ...PEOPLE.map((n) => load("characters", n))]);

  const renderer = new THREE.WebGLRenderer({ antialias: !low, powerPreference: "low-power" });
  renderer.setPixelRatio(low ? 1 : Math.min(devicePixelRatio, 1.5));
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  renderer.shadowMap.enabled = !low;
  renderer.shadowMap.type = THREE.PCFShadowMap;
  host.append(renderer.domElement);
  const world = new THREE.Scene(), camera = new THREE.PerspectiveCamera(30, 1, 0.5, 400);
  const controls = new OrbitControls(camera, renderer.domElement);
  Object.assign(controls, { enableDamping: true, maxPolarAngle: Math.PI * 0.42, minPolarAngle: Math.PI * 0.12,
    minAzimuthAngle: -Math.PI * 0.3, maxAzimuthAngle: Math.PI * 0.3, minDistance: 6, maxDistance: 130, screenSpacePanning: false });
  const hemi = new THREE.HemisphereLight(0xaab4e0, 0x4a3426, 1), sun = new THREE.DirectionalLight(0xffdcb4, 1);
  sun.castShadow = !low;
  sun.shadow.mapSize.set(2048, 2048);
  sun.shadow.radius = 4;
  sun.shadow.bias = -0.0004;
  sun.shadow.normalBias = 0.03;
  world.add(hemi, sun, sun.target);

  /* ---------------- shared things, all freed in dispose() ---------------- */
  const cache = new Map();
  const cached = (key, make) => cache.get(key) || cache.set(key, make()).get(key);
  const box = (w, h, d) => cached(`b${w},${h},${d}`, () => new THREE.BoxGeometry(w, h, d));
  const mat = (color) => cached(`m${color}`, () => new THREE.MeshLambertMaterial({ color }));
  const lit = (color) => cached(`l${color}`, () => new THREE.MeshBasicMaterial({ color, toneMapped: false }));
  const canvasTexture = (w, h, draw) => {
    const c = document.createElement("canvas");
    c.width = w;
    c.height = h;
    draw(c.getContext("2d"), w, h);
    const t = new THREE.CanvasTexture(c);
    t.colorSpace = THREE.SRGBColorSpace;
    t.anisotropy = 4;
    return t;
  };
  const painted = (key, w, h, draw, glow) => cached(`p${key}`, () => {
    const map = canvasTexture(w, h, draw);
    return glow ? new THREE.MeshBasicMaterial({ map, toneMapped: false }) : new THREE.MeshLambertMaterial({ map });
  });
  const mesh = (parent, geo, material, x = 0, y = 0, z = 0, cast = true) => {
    const m = new THREE.Mesh(geo, typeof material === "string" ? mat(material) : material);
    m.position.set(x, y, z);
    m.castShadow = cast;
    m.receiveShadow = true;
    parent.add(m);
    return m;
  };
  const plane = (parent, w, h, material, x, y, z, ry = 0) => {
    const m = mesh(parent, cached(`q${w},${h}`, () => new THREE.PlaneGeometry(w, h)), material, x, y, z, false);
    m.rotation.y = ry;
    return m;
  };
  const glowMap = canvasTexture(64, 64, (g) => {
    const r = g.createRadialGradient(32, 32, 0, 32, 32, 32);
    r.addColorStop(0, "rgba(255,255,255,1)");
    r.addColorStop(1, "rgba(255,255,255,0)");
    g.fillStyle = r;
    g.fillRect(0, 0, 64, 64);
  });
  const glow = (parent, color, size, x, y, z, opacity = 0.45) => {
    if (low) return;
    const s = new THREE.Sprite(cached(`g${color},${opacity}`, () => new THREE.SpriteMaterial(
      { map: glowMap, color, opacity, blending: THREE.AdditiveBlending, depthWrite: false })));
    s.scale.set(size, size, 1);
    s.position.set(x, y, z);
    parent.add(s);
  };

  /* A pack model, centred on its footprint with its base at y=0. tint recolours materials by their name in the pack. */
  function put(parent, name, x, z, { y = 0, ry = 0, s = S, tint = {} } = {}) {
    const inner = models.get(name).scene.clone(true);
    inner.traverse((o) => {
      if (!o.isMesh) return;
      const src = o.material, color = tint[src.name];
      o.material = cached(`f${src.uuid}${color || ""}`, () => new THREE.MeshLambertMaterial({ map: src.map, color: color || src.color }));
      o.castShadow = o.receiveShadow = true;
    });
    const b = new THREE.Box3().setFromObject(inner), c = b.getCenter(new THREE.Vector3());
    inner.position.set(-c.x, -b.min.y, -c.z);
    const g = new THREE.Group();
    g.add(inner);
    g.position.set(x, y, z);
    g.rotation.y = ry;
    g.scale.setScalar(s);
    parent.add(g);
    return g;
  }

  /* ---------------- painted surfaces ---------------- */
  const seeded = (n) => () => ((n = (n * 16807) % 2147483647) / 2147483647);
  const words = (g, text, x, y, size, color, weight = 700) => {
    Object.assign(g, { font: `${weight} ${size}px system-ui, sans-serif`, fillStyle: color, textAlign: "center", textBaseline: "middle" });
    g.fillText(text, x, y);
  };
  const planks = (key, base, repeatX, repeatZ) => cached(`w${key}${repeatX},${repeatZ}`, () => {
    const map = canvasTexture(256, 256, (g) => {
      const r = seeded(7);
      for (let i = 0; i < 8; i++) {
        const off = r() * 256;
        for (const x of [off - 256, off]) {
          g.fillStyle = base;
          g.fillRect(x, i * 32, 256, 32);
          g.fillStyle = `rgba(0,0,0,${r() * 0.18})`;
          g.fillRect(x, i * 32, 256, 32);
          g.fillStyle = "rgba(0,0,0,.35)";
          g.fillRect(x, i * 32, 2, 32);
          g.fillRect(x, i * 32, 256, 1.5);
        }
      }
    });
    map.wrapS = map.wrapT = THREE.RepeatWrapping;
    map.repeat.set(repeatX, repeatZ);
    return new THREE.MeshLambertMaterial({ map });
  });
  const tiles = (key, a, b, repeatX, repeatZ) => cached(`t${key}${repeatX},${repeatZ}`, () => {
    const map = canvasTexture(64, 64, (g) => {
      g.fillStyle = a;
      g.fillRect(0, 0, 64, 64);
      g.fillStyle = b;
      g.fillRect(0, 0, 32, 32);
      g.fillRect(32, 32, 32, 32);
    });
    map.wrapS = map.wrapT = THREE.RepeatWrapping;
    map.repeat.set(repeatX, repeatZ);
    return new THREE.MeshLambertMaterial({ map });
  });
  const codeScreen = (key, bg, inks, seed) => painted(`scr${key}`, 128, 80, (g) => {
    const r = seeded(seed);
    g.fillStyle = bg;
    g.fillRect(0, 0, 128, 80);
    for (let y = 8; y < 76; y += 8) {
      let x = 8 + Math.floor(r() * 3) * 8;
      while (x < 100 && r() > 0.2) {
        const w = 8 + r() * 26;
        g.fillStyle = inks[Math.floor(r() * inks.length)];
        g.fillRect(x, y, w, 3.5);
        x += w + 5;
      }
    }
  }, true);
  const SCREENS = {
    off: () => codeScreen("off", "#1a2233", ["#31415f"], 3),
    on: (i) => codeScreen(`on${i % 3}`, "#0f2a4a", ["#7dd3fc", "#a7f3d0", "#fde68a", "#f0abfc"], 11 + (i % 3) * 7),
    ask: () => codeScreen("ask", "#4a3000", ["#fbbf24", "#fde68a"], 5),
    failed: () => codeScreen("failed", "#4a0d0d", ["#f87171", "#fecaca"], 9),
  };
  const poster = (i) => painted(`poster${i}`, 160, 220, (g) => {
    const [bg, fg, a, b] = [["#f4ead5", "#1f2937", "SHIP", "IT"], ["#1f3a5f", "#fde68a", "STAY", "CURIOUS"],
      ["#b4432f", "#fff7ed", "TEST", "FIRST"], ["#14403a", "#a7f3d0", "ONE MORE", "COMMIT"], ["#fde68a", "#7c2d12", "SLEEP", "LATER?"]][i];
    g.fillStyle = bg;
    g.fillRect(0, 0, 160, 220);
    g.strokeStyle = fg;
    g.lineWidth = 6;
    g.strokeRect(8, 8, 144, 204);
    g.beginPath();
    if (i % 2) { g.moveTo(80, 30); g.lineTo(125, 115); g.lineTo(35, 115); g.closePath(); } else g.arc(80, 78, 42, 0, 7);
    g.fillStyle = fg;
    g.fill();
    words(g, a, 80, 155, a.length > 5 ? 24 : 32, fg, 800);
    words(g, b, 80, 187, b.length > 5 ? 24 : 32, fg, 800);
  });
  const whiteboard = painted("board", 768, 384, (g) => {
    g.fillStyle = "#eef1f4";
    g.fillRect(0, 0, 768, 384);
    g.lineWidth = 4;
    const node = (x, y, w, t, c) => { g.strokeStyle = c; g.strokeRect(x, y, w, 56); words(g, t, x + w / 2, y + 29, 26, c, 600); };
    const link = (x1, y1, x2, y2) => {
      const a = Math.atan2(y2 - y1, x2 - x1);
      g.strokeStyle = "#374151";
      g.beginPath();
      g.moveTo(x1, y1);
      g.lineTo(x2, y2);
      for (const s of [-0.5, 0.5]) { g.moveTo(x2, y2); g.lineTo(x2 - 16 * Math.cos(a + s), y2 - 16 * Math.sin(a + s)); }
      g.stroke();
    };
    words(g, "ROADMAP  v2", 140, 40, 34, "#b91c1c", 800);
    node(40, 100, 130, "goal", "#1d4ed8");
    node(240, 100, 130, "plan", "#1d4ed8");
    node(440, 100, 130, "build", "#047857");
    node(440, 230, 130, "review", "#7c3aed");
    node(240, 230, 130, "merge", "#047857");
    link(170, 128, 236, 128); link(370, 128, 436, 128); link(505, 158, 505, 226); link(440, 258, 374, 258);
    for (let i = 0; i < 3; i++) words(g, ["☑ tests", "☑ docs", "☐ launch"][i], 670, 110 + i * 56, 26, "#111827", 500);
    for (const [x, y, c] of [[40, 230, "#fde047"], [110, 262, "#f9a8d4"], [52, 310, "#86efac"]]) { g.fillStyle = c; g.fillRect(x, y, 58, 58); }
  });
  const nightSky = painted("sky", 128, 128, (g) => {
    const r = g.createLinearGradient(0, 0, 0, 128);
    r.addColorStop(0, "#14204a");
    r.addColorStop(1, "#a4627a");
    g.fillStyle = r;
    g.fillRect(0, 0, 128, 128);
    g.fillStyle = "#fff";
    const rand = seeded(21);
    for (let i = 0; i < 24; i++) g.fillRect(rand() * 128, rand() * 70, 1.6, 1.6);
    g.fillStyle = "#161a2c";
    for (let x = 0; x < 128; x += 22) g.fillRect(x, 96 + rand() * 18, 24, 40);
  }, true);
  const tvShow = painted("tv", 160, 96, (g) => {
    g.fillStyle = "#10243f";
    g.fillRect(0, 0, 160, 96);
    for (let i = 0; i < 9; i++) { g.fillStyle = i > 5 ? "#34d399" : "#60a5fa"; g.fillRect(12 + i * 16, 80 - (i * 6 + (i % 3) * 5), 10, i * 6 + (i % 3) * 5); }
    words(g, "UP AND TO THE RIGHT", 80, 16, 11, "#e5e7eb");
  }, true);
  const sign = (parent, text, x, y, z, w = 3, neon = false) => {
    const m = painted(`sign${text}${neon}`, 512, 128, (g) => {
      g.fillStyle = neon ? "#1c1630" : "#3a281c";
      g.fillRect(0, 0, 512, 128);
      g.strokeStyle = neon ? "#8b7bff" : "#e8c48a";
      g.lineWidth = 8;
      g.strokeRect(8, 8, 496, 112);
      const size = Math.min(neon ? 82 : 58, ((neon ? 82 : 58) * 450) / textWidth(text, `800 ${neon ? 82 : 58}px system-ui, sans-serif`));
      words(g, text, 256, 68, size, neon ? "#d9d4ff" : "#fbe9c6", 800);
    }, true);
    plane(parent, w, w / 4, m, x, y, z);
    if (neon) glow(parent, "#7c6cff", w * 1.1, x, y, z + 0.2, 0.3);
  };

  /* ---------------- the house ---------------- */
  let room = null, plan = null, count = -1, framed = false, view = "all", owned = [], blinkers = [], lamps = [];
  const clearRoom = () => {
    room?.removeFromParent();
    for (const o of owned) o.dispose();
    for (const l of lamps) l.dispose();
    owned = []; blinkers = []; lamps = [];
  };

  function lamp(x, y, z, intensity = 14, color = "#ffb45e") {
    glow(room, color, 1.5, x, y, z, 0.6);
    if (low) return;
    const l = new THREE.PointLight(color, intensity, 11, 1.6);
    l.position.set(x, y + 0.3, z);
    room.add(l);
    lamps.push(l);
  }
  const floorLamp = (x, z, intensity) => { put(room, "lampRoundFloor", x, z); lamp(x, 1.85, z, intensity); };
  const cable = (points, color = "#22242b") => {
    const curve = new THREE.CatmullRomCurve3(points.map(([x, z], i) => new THREE.Vector3(x, i % 2 ? 0.06 : 0.04, z)));
    const geo = new THREE.TubeGeometry(curve, 24, 0.025, 4);
    owned.push(geo);
    mesh(room, geo, color, 0, 0, 0, false);
  };
  const pizzaStack = (x, y, z, n) => {
    for (let i = 0; i < n; i++) mesh(room, box(0.66, 0.085, 0.66), i % 2 ? "#c9a06c" : "#d8b27e", x, y + 0.045 + i * 0.09, z).rotation.y = i * 0.35;
    mesh(room, box(0.28, 0.005, 0.28), "#b4432f", x, y + n * 0.09 + 0.004, z, false).rotation.y = (n - 1) * 0.35;
  };
  const mug = (parent, x, y, z, ry = 0) => put(parent, "mug", x, z, { y, ry, s: 0.65 });
  const can = (parent, x, y, z) => put(parent, "soda-can", x, z, { y, s: 0.65 });

  /* A desk with its chair. The sitter is at (x, z) looking along yaw; the screen faces them. */
  function station(x, z, yaw, i, big = false) {
    const g = new THREE.Group();
    g.position.set(x, 0, z);
    g.rotation.y = yaw;
    room.add(g);
    put(g, "chairDesk", 0, -0.12, { tint: { carpet: SEATS[i % SEATS.length] } });
    const wood = WOODS[big ? 1 : i % WOODS.length], top = 0.88;
    put(g, "desk", 0, 0.98, { ry: Math.PI, s: big ? 2.6 : S, tint: { wood } });
    const h = big ? 1 : top, screens = [];
    const monitor = (mx, mz, turn) => {
      const m = new THREE.Group();
      m.position.set(mx, h, mz);
      m.rotation.y = Math.PI + turn;
      g.add(m);
      mesh(m, box(0.3, 0.03, 0.2), "#2b2f3a", 0, 0.015, 0);
      mesh(m, box(0.06, 0.2, 0.06), "#2b2f3a", 0, 0.12, -0.03);
      mesh(m, box(0.78, 0.48, 0.05), "#2b2f3a", 0, 0.42, 0);
      screens.push(plane(m, 0.71, 0.41, SCREENS.off(), 0, 0.42, 0.027));
    };
    if (i % 3 === 1 || big) { monitor(-0.37, 1.14, -0.25); monitor(0.42, 1.14, 0.25); } else monitor(i % 3 ? 0.2 : 0, 1.14, 0);
    put(g, "computerKeyboard", -0.05, 0.72, { y: h, ry: Math.PI, s: 2 });
    put(g, "computerMouse", -0.48, 0.72, { y: h, ry: Math.PI, s: 2 });
    if (i % 2) mug(g, 0.62, h, 0.78, i); else can(g, -0.68, h, 0.95);
    if (i % 3 === 2) put(g, "laptop", 0.62, 1.02, { y: h, ry: Math.PI - 0.5, s: 1.7 });
    if (i % 4 === 0) put(g, "plantSmall2", -0.68, 1.08, { y: h });
    g.updateMatrixWorld();
    const under = g.localToWorld(new THREE.Vector3(0.5, 0, 1.2));
    cable([[under.x, under.z], [under.x + 0.4, under.z - 0.3], [under.x - 0.1, under.z - 0.7], [under.x + 0.2, under.z - 1.1]], i % 2 ? "#22242b" : "#39405a");
    return { x, z, yaw, screens, screen: (kind) => { const m = SCREENS[kind](i); for (const s of screens) s.material = m; } };
  }

  function windowAt(x, y, z) {
    mesh(room, box(1.7, 1.35, 0.06), "#efe6d6", x, y, z, false);
    plane(room, 1.52, 1.17, nightSky, x, y, z + 0.035);
    mesh(room, box(0.06, 1.17, 0.02), "#efe6d6", x, y, z + 0.05, false);
    mesh(room, box(1.52, 0.06, 0.02), "#efe6d6", x, y, z + 0.05, false);
  }
  const frame = (i, x, y, z) => { mesh(room, box(0.86, 1.16, 0.05), "#20222a", x, y, z, false); plane(room, 0.76, 1.05, poster(i), x, y, z + 0.03); };

  function serverRack(x, z) {
    mesh(room, box(1.1, 2.2, 0.8), "#1c1f27", x, 1.1, z);
    for (let u = 0; u < 9; u++) {
      mesh(room, box(0.96, 0.17, 0.04), "#2d3340", x, 0.22 + u * 0.22, z + 0.41);
      for (let k = 0; k < 6; k++) {
        const led = mesh(room, box(0.045, 0.045, 0.02), lit(k % 3 ? "#34d399" : "#60a5fa"), x - 0.38 + k * 0.09, 0.22 + u * 0.22, z + 0.44, false);
        blinkers.push({ led, phase: u * 1.7 + k * 2.9, speed: 1.5 + ((u + k) % 4) });
      }
      mesh(room, box(0.28, 0.02, 0.02), "#11141b", x + 0.28, 0.22 + u * 0.22, z + 0.44, false);
    }
    glow(room, "#2dd4bf", 2.6, x, 1.2, z + 0.7, 0.22);
    if (!low) {
      const l = new THREE.PointLight("#38e0c8", 5, 5, 1.6);
      l.position.set(x, 1.4, z + 1.1);
      room.add(l);
      lamps.push(l);
    }
    for (let i = 0; i < 4; i++) cable([[x - 0.4 + i * 0.25, z + 0.4], [x - 0.6 + i * 0.5, z + 0.9 + i * 0.1], [x + i * 0.3, z + 1.3], [x + 0.8 + i * 0.3, z + 0.7]],
      ["#22242b", "#2563eb", "#b45309", "#22242b"][i]);
  }

  function build(agents) {
    clearRoom();
    room = new THREE.Group();
    world.add(room);
    const cols = Math.max(3, Math.ceil(Math.sqrt(agents * 1.6))), rows = Math.max(2, Math.ceil(agents / cols));
    const pmW = 6.4, liveW = cols * 2.9 + 1.2, loungeW = 7.6, W = pmW + liveW + loungeW;
    const D1 = Math.max(7.6, rows * 2.9 + 2.2), kitchenW = 8.6, garageW = W - kitchenW;
    const D2 = 5.6, H = 3.5;
    const x0 = -W / 2, z0 = -(D1 + D2) / 2, z1 = z0 + D1, z2 = z1 + D2;
    const X = { pm: x0, desks: x0 + pmW, lounge: x0 + pmW + liveW };

    // ground, floors, walls
    mesh(room, box(W + 0.5, 0.4, D1 + D2 + 0.5), "#3b2c22", 0, -0.24, (z0 + z2) / 2, false);
    const floor = (x, z, w, d, material) => mesh(room, box(w, 0.08, d), material, x + w / 2, -0.04, z + d / 2, false);
    floor(X.pm, z0, pmW, D1, planks("pm", "#8a5a3b", 2, 2));
    floor(X.desks, z0, liveW, D1, planks("living", "#b98452", Math.round(liveW / 3), 2));
    floor(X.lounge, z0, loungeW, D1, planks("lounge", "#a06e48", 2, 2));
    floor(x0, z1, garageW, D2, tiles("server", "#7b7e86", "#747780", Math.round(garageW / 3), 2));
    floor(x0 + garageW, z1, kitchenW, D2, tiles("kitchen", "#d9d0bd", "#8f9d94", 6, Math.round(D2 / 1.4)));
    const paper = (x, w, color) => {   // a back wall with skirting and a top trim
      mesh(room, box(w, H, 0.2), color, x + w / 2, H / 2, z0 - 0.1);
      mesh(room, box(w, 0.16, 0.06), "#efe6d6", x + w / 2, 0.08, z0 + 0.02, false);
      mesh(room, box(w, 0.1, 0.3), "#efe6d6", x + w / 2, H + 0.05, z0 - 0.1, false);
    };
    paper(X.pm, pmW, "#5c5788");
    paper(X.desks, liveW, "#c9a57e");
    paper(X.lounge, loungeW, "#5d8177");
    const wall = (x, z, w, d, h, color) => {
      mesh(room, box(w, h, d), color, x, h / 2, z);
      mesh(room, box(w + 0.04, 0.07, d + 0.04), "#efe6d6", x, h + 0.03, z, false);
    };
    for (const s of [-1, 1]) {
      wall(s * (W / 2 + 0.1), (z0 + z1) / 2, 0.2, D1, 2.1, "#b7a591");
      wall(s * (W / 2 + 0.1), (z1 + z2) / 2, 0.2, D2, 0.8, "#b7a591");
    }
    wall(X.desks, z0 + (D1 - 2.2) / 2, 0.16, D1 - 2.2, 1.35, "#a89ac4");    // a doorway at the front of each room
    wall(X.lounge, z0 + (D1 - 2.2) / 2, 0.16, D1 - 2.2, 0.8, "#b7a591");
    wall(x0 + garageW, z1 + D2 / 2 + 0.9, 0.16, D2 - 1.8, 0.8, "#9a9ca3");
    for (const [a, b] of [[x0, x0 + 1.2], [x0 + pmW - 0.4, X.lounge - 1], [X.lounge + 2.4, W / 2 - 2.4]]) if (b > a) wall((a + b) / 2, z1, b - a, 0.16, 0.45, "#b7a591");
    for (const s of [-1, 1]) mesh(room, box(0.2, H, 0.2), "#efe6d6", s * (W / 2 + 0.1), H / 2, z0 - 0.1);

    // signs
    sign(room, "PM OFFICE", X.pm + pmW / 2, H - 0.45, z0 + 0.03, 2.8);
    sign(room, "SIDUS", X.desks + liveW / 2, H - 0.45, z0 + 0.03, 3.2, true);
    sign(room, "LOUNGE", X.lounge + loungeW / 2, H - 0.45, z0 + 0.03, 2.4);
    sign(room, "SERVER ROOM", x0 + garageW / 2, 0.36, z2 + 0.27, 3.6);
    sign(room, "KITCHEN", x0 + garageW + kitchenW / 2, 0.36, z2 + 0.27, 2.4);

    // PM office
    const P = X.pm + pmW / 2;
    put(room, "rugRectangle", P, z0 + 3.9, { s: 2.8, tint: { carpet: "#7a3e4d", carpetDarker: "#5d2c3a" } });
    windowAt(P - 1.6, 1.75, z0 + 0.03);
    frame(1, P + 0.3, 1.8, z0 + 0.04);
    put(room, "bookcaseOpen", P + 2.2, z0 + 0.35, { s: 2.6 });
    for (let i = 0; i < 3; i++) put(room, "books", P + 2.05 + (i % 2) * 0.3, z0 + 0.4, { y: 0.12 + i * 0.73, s: 2 });
    floorLamp(X.pm + 0.55, z0 + 0.6, 16);
    put(room, "pottedPlant", X.pm + 0.7, z0 + D1 - 0.8, { s: 2.4 });
    put(room, "loungeChair", X.pm + 1.2, z0 + D1 - 2.3, { ry: Math.PI * 0.6, tint: { carpet: "#b07d2b" } });
    put(room, "coatRackStanding", X.pm + 0.5, z0 + 2);
    const pm = station(P + 0.2, z0 + 3.4, -0.55, 1, true);
    put(room, "cardboardBoxOpen", P + 2.5, z0 + 3.2);

    // living room: the workers' desks, the whiteboard wall
    const L = X.desks + liveW / 2, bw = Math.min(4, liveW - 4.4);
    mesh(room, box(bw + 0.16, bw / 2 + 0.16, 0.06), "#9aa0aa", L, 1.45, z0 + 0.04, false);
    plane(room, bw, bw / 2, whiteboard, L, 1.45, z0 + 0.08);
    mesh(room, box(bw * 0.8, 0.06, 0.14), "#9aa0aa", L, 1.38 - bw / 4, z0 + 0.12);
    frame(0, L - bw / 2 - 0.8, 1.8, z0 + 0.04);
    frame(2, L + bw / 2 + 0.8, 1.8, z0 + 0.04);
    if (liveW - bw > 5.6) { windowAt(X.desks + 1.3, 1.75, z0 + 0.03); windowAt(X.lounge - 1.3, 1.75, z0 + 0.03); }
    put(room, "bookcaseOpenLow", X.desks + 0.9, z0 + 0.4, { s: 2.4 });
    put(room, "plantSmall1", X.desks + 0.9, z0 + 0.4, { y: 0.95, s: 2.8 });
    put(room, "speaker", X.lounge - 0.5, z0 + 0.4, { s: 2 });
    floorLamp(X.desks + 2.2, z0 + 0.5, 20);
    floorLamp(X.lounge - 1.5, z0 + 0.5, 20);
    put(room, "trashcan", X.lounge - 0.5, z1 - 2.6, { s: 1.6 });
    const desks = Array.from({ length: agents }, (_, i) =>
      station(X.desks + 2 + (i % cols) * 2.9 + (Math.floor(i / cols) % 2) * 0.25, z0 + 2.5 + Math.floor(i / cols) * 2.9,
        Math.PI + [0.5, -0.4, 0.3, -0.55][i % 4], i));
    pizzaStack(X.desks + 0.7, 0, z1 - 2.7, 4);
    put(room, "cardboardBoxClosed", X.desks + 0.7, z0 + 1.9, { ry: 0.3 });

    // lounge: couch, TV, idle people
    const T = X.lounge + loungeW / 2, lz = z0 + D1 / 2;
    put(room, "rugRectangle", T - 0.2, lz + 0.1, { s: 3, tint: { carpet: "#c4703f", carpetDarker: "#8f4a27" } });
    frame(3, T - 2.2, 1.8, z0 + 0.04);
    windowAt(T + 1.5, 1.75, z0 + 0.03);
    put(room, "loungeSofa", T - 0.6, z0 + 1.1, { s: 3.1, tint: { carpet: "#6d5fa8" } });
    put(room, "loungeSofa", T - 2.9, lz + 0.5, { ry: Math.PI / 2, s: 2.5, tint: { carpet: "#8a3b32" } });
    put(room, "tableCoffee", T - 0.5, lz + 0.2, { s: 2.6 });
    put(room, "pizza-box", T - 0.8, lz + 0.2, { y: 0.6, ry: 0.3, s: 0.6 });
    can(room, T - 0.1, 0.6, lz + 0.35);
    mug(room, T + 0.05, 0.6, lz + 0.05, 2);
    put(room, "cabinetTelevision", T + 3, lz + 0.2, { ry: -Math.PI / 2 });
    const tv = new THREE.Group();
    tv.position.set(T + 2.95, 0.72, lz + 0.2);
    tv.rotation.y = -Math.PI / 2 + 0.45;
    room.add(tv);
    mesh(tv, box(1.7, 1.02, 0.08), "#181a20", 0, 0.62, 0);
    mesh(tv, box(0.4, 0.12, 0.25), "#181a20", 0, 0.06, 0);
    plane(tv, 1.6, 0.92, tvShow, 0, 0.62, 0.045);
    glow(room, "#60a5fa", 2.4, T + 2.4, 1.4, lz + 0.4, 0.25);
    put(room, "sideTable", X.lounge + 0.8, z0 + 0.5);
    put(room, "lampRoundTable", X.lounge + 0.8, z0 + 0.5, { y: 0.87 });
    lamp(X.lounge + 0.8, 1.45, z0 + 0.5, 12);
    put(room, "pottedPlant", W / 2 - 0.6, z0 + 0.6, { s: 2.8 });
    put(room, "pottedPlant", W / 2 - 0.6, z1 - 0.6, { s: 2 });
    // three on the sofas, the rest standing, far enough apart that name tags stay clear of each other
    const sit = [[T - 1.9, z0 + 1.4, 0], [T + 0.8, z0 + 1.4, 0], [T - 2.75, lz + 0.6, Math.PI / 2]]
      .map(([x, z, ry]) => ({ x, z, ry, pose: "sit", lift: 0.65 }));
    const stand = [[2.7, z0 + 2.6], [-2.6, lz + 2.4], [0, lz + 2.2], [2.6, lz + 2], [-1.3, lz + 4], [1.3, lz + 3.9],
      [0.5, lz - 0.9], [-2.7, lz - 1.5], [3, lz + 4.6]].map(([dx, z]) => ({ x: T + dx, z: Math.min(z, z1 - 0.5), ry: 0.3, pose: "stand" }));
    const spare = [...sit, ...stand];
    const lounge = Array.from({ length: agents }, (_, i) => spare[i % spare.length]);

    // kitchen: counter along the wall, the meeting table
    const K = x0 + garageW + kitchenW / 2, kz = z1 + D2 / 2 + 0.3, side = W / 2 - 0.55;
    put(room, "kitchenFridge", side, z1 + 0.7, { ry: -Math.PI / 2, s: 2.5 });
    ["kitchenCabinet", "kitchenSink", "kitchenStove", "kitchenCabinet"].forEach((n, i) => {
      if (z1 + 1.8 + i < z2 - 0.4) put(room, n, side, z1 + 1.8 + i, { ry: -Math.PI / 2 });
    });
    put(room, "kitchenCoffeeMachine", side, z1 + 1.8, { y: 1.04, ry: -Math.PI / 2 });
    put(room, "kitchenMicrowave", side, z2 - 1.2, { y: 1.04, ry: -Math.PI / 2 });
    for (const s of [-1, 1]) put(room, "table", K - 0.4 + s * 0.96, kz, { tint: { wood: "#a9714b" } });
    const meet = [];
    for (const [dz, ry] of [[-0.95, 0], [0.95, Math.PI]]) for (const dx of [-1.3, 0, 1.3]) {
      const seat = { x: K - 0.4 + dx, z: kz + dz, ry, pose: "sit", lift: 0.55 };
      put(room, "chairCushion", seat.x, seat.z - (dz > 0 ? -0.08 : 0.08), { ry, tint: { carpet: SEATS[meet.length] } });
      meet.push(seat);
    }
    const spots = [];   // overflow: the aisles beside the table, then behind it
    for (const dx of [-2.7, 1.8, -3.5, 2.6]) for (let z = z1 + 1.3; z <= z2 - 0.5; z += 0.75)
      if (dx !== -3.5 || z < z2 - 1.1) spots.push([K + dx, z]);   // clear of the pizza stack
    for (const dx of [-1.5, -0.7, 0.1, 0.9]) spots.push([K + dx, z1 + 0.7]);
    for (let i = 0; meet.length < agents; i++) {
      const [x, z] = spots[i % spots.length];
      meet.push({ x, z, ry: Math.PI, pose: "stand" });
    }
    const tableTop = 0.77;
    put(room, "pizza", K - 0.7, kz, { y: tableTop, s: 0.75 });
    put(room, "donut-sprinkles", K + 0.3, kz - 0.15, { y: tableTop, s: 0.9 });
    put(room, "laptop", K + 0.9, kz + 0.1, { y: tableTop, ry: 0.4, s: 1.8 });
    mug(room, K - 1.6, tableTop, kz + 0.2, 1);
    put(room, "cup-coffee", K, kz + 0.25, { y: tableTop, s: 0.9 });
    pizzaStack(x0 + garageW + 0.6, 0, z2 - 0.6, 3);
    put(room, "trashcan", x0 + garageW + 0.6, z1 + 0.6, { s: 1.6 });
    lamp(K - 0.4, 2.5, kz, 18);
    mesh(room, box(0.02, 0.9, 0.02), "#20222a", K - 0.4, 3.05, kz, false);
    mesh(room, cached("shade", () => new THREE.ConeGeometry(0.34, 0.3, 16, 1, true)),
      cached("shadeMat", () => new THREE.MeshBasicMaterial({ color: "#e0a84e", side: THREE.DoubleSide })), K - 0.4, 2.6, kz, false);

    // server room: the racks, a corner to sit in and spare parts
    for (let i = 0; i < 4; i++) serverRack(x0 + 1 + i * 1.2, z1 + 0.8);
    for (let i = 0; i < 3; i++) put(room, i === 1 ? "cardboardBoxOpen" : "cardboardBoxClosed", x0 + 0.6 + (i % 2) * 0.25, z2 - 0.7 - i * 0.65, { ry: i * 0.5, s: 2.6 });
    const bx = x0 + garageW * 0.55;
    put(room, "table", bx, z1 + 2.6, { tint: { wood: "#6f7580" } });
    put(room, "laptop", bx - 0.4, z1 + 2.6, { y: 0.77, ry: 0.5, s: 1.8 });
    put(room, "computerScreen", bx + 0.4, z1 + 2.5, { y: 0.77, s: 2 });
    put(room, "chairDesk", bx - 0.3, z1 + 3.5, { ry: Math.PI + 0.3, tint: { carpet: SEATS[0] } });
    for (let i = 0; i < 3; i++) put(room, "cardboardBoxClosed", x0 + garageW - 3.2 + i * 0.75, z1 + 0.6, { ry: i * 0.3, s: 2.2 });
    put(room, "rugRound", x0 + 2, z2 - 1.7, { s: 2.4, tint: { carpet: "#3f5d52", carpetDarker: "#2f463e" } });
    put(room, "loungeChair", x0 + 2.4, z2 - 1.7, { ry: 2.4, tint: { carpet: "#4b5563" } });
    put(room, "bookcaseOpen", x0 + garageW - 0.7, z1 + 0.6, { s: 2, tint: { wood: "#6f7580" } });
    put(room, "cardboardBoxClosed", x0 + garageW - 0.8, z2 - 0.8, { ry: 0.4, s: 2.6 });
    put(room, "sideTable", x0 + 3.6, z2 - 1, { s: 2 });
    put(room, "pizza-box", x0 + 3.6, z2 - 1, { y: 0.76, s: 0.55, ry: -0.4 });
    lamp(x0 + garageW * 0.55, 2.3, z1 + 1.2, 16, "#ffd9a0");
    mesh(room, box(1.4, 0.08, 0.2), lit("#ffe6bd"), x0 + garageW * 0.55, 2.35, z1 + 1.2, false);
    mesh(room, box(0.02, 2.3, 0.02), "#20222a", x0 + garageW * 0.55, 1.15, z1 + 1.2);

    const area = (x, z, w, d) => ({ x: x + w / 2, z: z + d / 2, w, d });
    plan = {
      pm, desks, lounge, meet,
      rooms: { all: { ...area(x0, z0, W, D1 + D2), h: H }, pm: area(X.pm, z0, pmW, D1), desks: area(X.desks, z0, liveW, D1),
        lounge: area(X.lounge, z0, loungeW, D1), kitchen: area(x0 + garageW, z1, kitchenW, D2), server: area(x0, z1, garageW, D2) },
    };
    const reach = Math.max(W, D1 + D2) * 0.62;
    Object.assign(sun.shadow.camera, { left: -reach, right: reach, top: reach, bottom: -reach, near: 1, far: 90 });
    sun.shadow.camera.updateProjectionMatrix();
    sun.position.set(-12, 24, 18);
  }

  /* ---------------- camera ---------------- */
  let flight = null;
  function go(name, jump) {
    view = name;
    const r = plan?.rooms[name];
    if (!r) return;
    const dir = new THREE.Vector3(0, 0.68, 0.73).normalize(), target = new THREE.Vector3(r.x, 0.6, r.z), probe = camera.clone();
    const corners = [];
    for (const x of [-0.5, 0.5]) for (const z of [-0.5, 0.5]) for (const y of [0, z < 0 ? r.h || 2.6 : 0.8]) corners.push(new THREE.Vector3(r.x + x * r.w, y, r.z + z * r.d));
    let dist = 30;
    for (let i = 0; i < 6; i++) {   // move in or out, and re-centre, until the room's corners just fit
      probe.position.copy(target).addScaledVector(dir, dist);
      probe.lookAt(target);
      probe.updateMatrixWorld();
      const p = corners.map((c) => c.clone().project(probe));
      const xs = p.map((v) => v.x), ys = p.map((v) => v.y);
      const midY = (Math.max(...ys) + Math.min(...ys)) / 2;
      target.addScaledVector(new THREE.Vector3(0, 0, -1), midY * dist * Math.tan((camera.fov * Math.PI) / 360) / dir.y);
      dist *= Math.max((Math.max(...xs) - Math.min(...xs)) / 1.94, (Math.max(...ys) - Math.min(...ys)) / 1.84);
    }
    const pos = target.clone().addScaledVector(dir, dist);
    if (jump) { controls.target.copy(target); camera.position.copy(pos); flight = null; }
    else flight = { from: camera.position.clone(), at: controls.target.clone(), pos, target, t: 0 };
    wake();
  }

  /* ---------------- people ---------------- */
  const chars = new Map();
  /* A label that keeps the same size on screen however far the camera is. h is its height in CSS pixels. */
  function label(w, h, draw) {
    const map = canvasTexture(w * 3, h * 3, (g) => { g.scale(3, 3); draw(g); });
    const s = new THREE.Sprite(new THREE.SpriteMaterial({ map, depthTest: false, sizeAttenuation: false, toneMapped: false }));
    s.renderOrder = 3;
    s.userData.px = [w, h];
    return s;
  }
  const sizeLabel = (s) => {
    if (!s) return;
    const k = (2 * Math.tan((camera.fov * Math.PI) / 360)) / (host.clientHeight || 600), shrink = Math.min(1, Math.max(0.75, (host.clientWidth || 1200) / 1300));
    s.scale.set(s.userData.px[0] * k * shrink, s.userData.px[1] * k * shrink, 1);
  };
  const measure = document.createElement("canvas").getContext("2d");
  const textWidth = (text, font) => { measure.font = font; return Math.ceil(measure.measureText(text).width); };
  function nameTag(p) {
    const nameFont = "700 12px system-ui, sans-serif", roleFont = "600 9px system-ui, sans-serif";
    const w = Math.max(textWidth(p.nick, nameFont), textWidth(p.sub, roleFont) + 8) + 14, h = 32;
    const s = label(w, h, (g) => {
      g.fillStyle = "rgba(20,20,28,.84)";
      g.beginPath();
      g.roundRect(0, 0, w, h, 7);
      g.fill();
      words(g, p.nick, w / 2, 9.5, 12, "#fff");
      const rw = textWidth(p.sub, roleFont) + 10;
      g.fillStyle = p.color;
      g.beginPath();
      g.roundRect((w - rw) / 2, 17, rw, 12, 6);
      g.fill();
      words(g, p.sub, w / 2, 23.5, 9, "#fff", 600);
    });
    s.center.set(0.5, 0);
    return s;
  }
  function markTag([text, color]) {
    const s = label(24, 24, (g) => {
      g.fillStyle = color;
      g.beginPath();
      g.arc(12, 12, 11, 0, 7);
      g.fill();
      g.strokeStyle = "#fff";
      g.lineWidth = 1.5;
      g.stroke();
      words(g, text, 12, 13, 15, "#fff", 800);
    });
    s.center.set(0.5, -1.45);   // sits above the name tag
    return s;
  }
  const drop = (s) => { if (s) { s.removeFromParent(); s.material.map.dispose(); s.material.dispose(); } };

  const hitMat = cached("hit", () => new THREE.MeshBasicMaterial({ visible: false }));
  function character(p, model) {
    const g = new THREE.Group(), body = cloneSkinned(models.get(model).scene);
    body.scale.setScalar(PERSON);
    body.traverse((o) => {
      if (!o.isMesh) return;
      const src = o.material;
      o.material = cached(`f${src.uuid}`, () => new THREE.MeshLambertMaterial({ map: src.map, color: src.color }));
      o.castShadow = true;
      o.frustumCulled = false;
    });
    g.add(body);
    const ring = mesh(g, cached("ring", () => new THREE.RingGeometry(0.36, 0.48, 28)),
      cached(`r${p.color}`, () => new THREE.MeshBasicMaterial({ color: p.color, transparent: true, opacity: 0.85 })), 0, 0.02, 0, false);
    ring.rotation.x = -Math.PI / 2;
    mesh(g, box(0.9, 1.9, 0.8), hitMat, 0, 0.95, 0, false);
    const mixer = new THREE.AnimationMixer(body);
    // arms and head are posed here, not by the clips
    const clips = Object.fromEntries(models.get(model).animations.map((a) =>
      [a.name, new THREE.AnimationClip(a.name, a.duration, a.tracks.filter((t) => !/^(arm-|head)/.test(t.name)))]));
    const bone = (n) => body.getObjectByName(n);
    const c = { g, body, ring, mixer, clips, action: null, arms: [bone("arm-left"), bone("arm-right")], head: bone("head"),
      torso: bone("torso"), model, label: null, mark: null, phase: Math.random() * 6, nick: null, state: null, target: null };
    g.traverse((o) => { o.userData.key = p.key; });
    world.add(g);
    return c;
  }
  const remove = (c) => {
    drop(c.label);
    drop(c.mark);
    c.mixer.stopAllAction();
    c.body.traverse((o) => o.skeleton?.dispose());    // each clone has its own bone texture
    c.g.removeFromParent();
  };

  function play(c, name) {
    if (c.action?.getClip().name === name) return;
    const next = c.mixer.clipAction(c.clips[name]);
    next.reset().play();
    if (c.action) next.crossFadeFrom(c.action, 0.2);
    c.action = next;
    next.time = c.phase % (next.getClip().duration || 1);
  }

  function update(list) {
    const agents = list.filter((p) => p.kind === "agent");
    if (agents.length !== count) {
      count = agents.length;
      build(count);
      go(view, !framed);    // the house changed size
      framed = true;
    }
    for (const [key, c] of chars) if (!list.some((p) => p.key === key && p.color === c.color)) { remove(c); chars.delete(key); }
    for (const [n, p] of list.entries()) {
      let c = chars.get(p.key);
      const fresh = !c;
      if (fresh) { c = character(p, PEOPLE[n % PEOPLE.length]); c.color = p.color; chars.set(p.key, c); }
      if (c.nick !== p.nick || c.sub !== p.sub) {
        drop(c.label);
        c.nick = p.nick;
        c.sub = p.sub;
        c.label = nameTag(p);
        c.label.userData.key = p.key;
        c.g.add(c.label);
        sizeLabel(c.label);
      }
      if (c.state !== p.state) {
        drop(c.mark);
        c.mark = null;
        c.state = p.state;
        const m = MARK[p.state];
        if (m) { c.mark = markTag(m); c.mark.userData.key = p.key; c.g.add(c.mark); sizeLabel(c.mark); }
      }
      const i = agents.indexOf(p), desk = p.kind === "pm" ? plan.pm : plan.desks[i];
      const seat = { x: desk.x, z: desk.z, ry: desk.yaw };
      const beside = { x: desk.x - 1.15, z: desk.z + 0.35, ry: 0.25 };
      const marked = p.state === "needs_you" || p.state === "needs_ok" || p.state === "merge";
      let t;
      if (marked) t = { ...beside, pose: "wait" };
      else if (p.state === "running") t = { ...seat, pose: "type" };
      else if (p.state === "done") t = { ...beside, pose: "cheer" };
      else if (p.state === "failed") t = { ...beside, pose: "failed" };
      else if (p.kind === "pm") t = { ...seat, pose: "sit" };
      else t = p.state === "waiting" ? plan.meet[i] : plan.lounge[i];
      c.target = t;
      desk.screen(p.state === "running" ? "on" : marked ? "ask" : p.state === "failed" ? "failed" : "off");
      if (fresh) { c.g.position.set(t.x, 0, t.z); c.g.rotation.y = t.ry; }
    }
    due = 0;   // draw the change now; walking there raises the frame rate by itself
  }

  /* one frame: returns whether anything is going somewhere */
  function animate(dt, time) {
    let moving = false;
    if (flight) {
      flight.t = Math.min(1, flight.t + dt / 0.6);
      const k = flight.t * flight.t * (3 - 2 * flight.t);
      camera.position.lerpVectors(flight.from, flight.pos, k);
      controls.target.lerpVectors(flight.at, flight.target, k);
      if (flight.t === 1) flight = null;
      moving = true;
    }
    for (const c of chars.values()) {
      const t = c.target, dx = t.x - c.g.position.x, dz = t.z - c.g.position.z, far = Math.hypot(dx, dz);
      let pose = t.pose, y = 0;
      if (far > 0.05) {
        const stepLen = Math.min(far, Math.max(3, far) * dt);
        c.g.position.x += (dx / far) * stepLen;
        c.g.position.z += (dz / far) * stepLen;
        c.g.rotation.y = Math.atan2(dx, dz);
        moving = true;
        pose = "walk";
      } else c.g.rotation.y = t.ry;
      const sitting = pose === "sit" || pose === "type";
      play(c, pose === "walk" ? "walk" : sitting ? "sit" : pose === "cheer" ? "emote-yes" : pose === "failed" ? "crouch" : "idle");
      c.mixer.update(dt);
      // arms rest at z = -0.8 (left) and 0.8 (right); y swings them forward, z lifts them
      const beat = Math.sin(time * (pose === "walk" ? 10 : 14) + c.phase);
      let l = [0, 0, -0.8], r = [0, 0, 0.8];
      if (pose === "type") {
        l = [beat * 0.14, -1.35, -0.25];
        r = [-beat * 0.14, 1.35, 0.25];
      } else if (pose === "sit") {
        l = [0, -0.9, -0.7];
        r = [0, 0.9, 0.7];
      } else if (pose === "walk") {
        l = [0, -beat * 0.7, -1.2];
        r = [0, -beat * 0.7, 1.2];
      } else if (pose === "wait") {   // waving for your attention
        r = [0, 0.2, -0.95 + Math.sin(time * 7 + c.phase) * 0.35];
        moving = true;
      } else if (pose === "cheer") {
        l = [0, 0, 1];
        r = [0, 0, -1];
        y = Math.abs(Math.sin(time * 6)) * 0.3;
        moving = true;
      } else if (pose === "failed") {
        l = [0, -0.2, -1.35];
        r = [0, 0.2, 1.35];
      }
      c.arms[0].rotation.set(...l);
      c.arms[1].rotation.set(...r);
      if (pose === "failed") c.head.rotation.set(0.55, 0, Math.sin(time * 1.5 + c.phase) * 0.12);
      else c.head.rotation.set(0, 0, 0);
      if (sitting) y = t.lift || 0.68;
      c.body.position.y = y;
      c.ring.visible = !sitting;
      c.label.position.y = sitting ? y + 1.25 : 1.6;
      if (c.mark) c.mark.position.y = c.label.position.y + Math.sin(time * 3 + c.phase) * 0.07;
    }
    for (const b of blinkers) b.led.visible = Math.sin(time * b.speed + b.phase) > -0.4;
    return moving;
  }

  /* loop: about 40 frames a second while something moves or you're using it, about 12 otherwise, none when hidden */
  let raf = 0, due = 0, last = 0, busyUntil = 0, moving = true;
  const wake = () => { busyUntil = performance.now() + 1500; due = 0; };
  function tick(now) {
    raf = requestAnimationFrame(tick);
    if (now < due - 2 || !host.clientWidth) return;
    const interval = moving || now < busyUntil ? (low ? 33 : 25) : (low ? 110 : 83);
    due = Math.max(due + interval, now);
    const dt = Math.min(0.1, (now - last) / 1000);
    last = now;
    moving = animate(dt, now / 1000);
    controls.update();
    renderer.render(world, camera);
  }
  const onVisible = () => {
    cancelAnimationFrame(raf);
    if (!document.hidden) { wake(); raf = requestAnimationFrame(tick); }
  };
  document.addEventListener("visibilitychange", onVisible);

  /* input */
  const ray = new THREE.Raycaster(), mouse = new THREE.Vector2();
  let down = null;
  const pick = (e) => {
    const r = renderer.domElement.getBoundingClientRect();
    mouse.set(((e.clientX - r.left) / r.width) * 2 - 1, -((e.clientY - r.top) / r.height) * 2 + 1);
    ray.setFromCamera(mouse, camera);
    // name tags are drawn over everything, so they are clicked first
    const groups = [...chars.values()].map((c) => c.g);
    const hits = ray.intersectObjects(groups, true);
    return (hits.find((h) => h.object.isSprite) || hits[0])?.object.userData.key;
  };
  const el = renderer.domElement;
  el.addEventListener("pointerdown", (e) => { down = [e.clientX, e.clientY]; flight = null; wake(); });
  el.addEventListener("pointerup", (e) => {
    const key = down && Math.hypot(e.clientX - down[0], e.clientY - down[1]) < 6 && pick(e);
    down = null;
    if (key) onPick(key);
  });
  el.addEventListener("pointermove", (e) => { if (e.buttons) wake(); else el.style.cursor = pick(e) ? "pointer" : ""; });
  el.addEventListener("wheel", () => { flight = null; wake(); }, { passive: true });

  const fit = () => {
    const w = host.clientWidth, h = host.clientHeight;
    if (!w || !h) return;
    renderer.setSize(w, h);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
    for (const c of chars.values()) { sizeLabel(c.label); sizeLabel(c.mark); }
    wake();
  };
  let size = "";
  const resize = new ResizeObserver(() => {
    const next = `${host.clientWidth}x${host.clientHeight}`;
    if (next === size) return;
    size = next;
    fit();
    if (!flight) go(view, true);
  });
  resize.observe(host);

  /* an evening in both themes; the light one is brighter, with a paler sky around the house */
  function theme() {
    const dark = isDark();
    world.background = new THREE.Color(dark ? "#10111a" : "#d9d3dc");
    hemi.intensity = (dark ? 0.8 : 1.45) + (low ? 0.5 : 0);
    sun.intensity = dark ? 1 : 1.5;
    renderer.toneMappingExposure = dark ? 1.05 : 1.15;
    wake();
  }
  const scheme = matchMedia("(prefers-color-scheme: dark)");
  scheme.addEventListener("change", theme);
  theme();
  fit();
  onVisible();

  return {
    update,
    go,
    theme,
    dispose() {
      cancelAnimationFrame(raf);
      document.removeEventListener("visibilitychange", onVisible);
      scheme.removeEventListener("change", theme);
      resize.disconnect();
      for (const c of chars.values()) remove(c);
      chars.clear();
      clearRoom();
      controls.dispose();
      sun.dispose();
      glowMap.dispose();
      for (const v of cache.values()) { v.map?.dispose(); v.dispose(); }
      for (const m of models.values()) m.scene.traverse((o) => { o.geometry?.dispose(); o.material?.map?.dispose(); o.material?.dispose(); o.skeleton?.dispose(); });
      renderer.dispose();
      renderer.forceContextLoss();
      renderer.domElement.remove();
    },
  };
}
