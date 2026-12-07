/*
 * Login sahifasi 3D sahnasi: "Paxtadan tayyor mahsulotgacha".
 * Logotipdagi paxta → ip → mato → tikuv → qadoq bosqichlari ip bilan bog'langan, nur bosqichma-bosqich yuguradi.
 *
 * Faqat bezak: sahna yuklanmasa yoki WebGL bo'lmasa, forma baribir to'liq ishlaydi.
 * Ichki ma'lumot ko'rsatilmaydi (QR — tasodifiy naqsh, haqiqiy kod emas).
 * Kun/Tun: html.theme-light klassini kuzatadi va ranglarni almashtiradi.
 * Yengil rejim: kuchsiz qurilmada soya o'chadi, piksel zichligi 1, kadr 30 fps.
 */
import * as THREE from '../vendor/three/three.module.min.js';

const BRAND = 0x040361;

const THEMES = {
    light: {
        label: '#040361', thread: 0x040361, threadOpacity: .32, ring: 0x040361,
        pad: 0xffffff, hemiSky: 0xffffff, hemiGround: 0xc7cdea, hemi: 1.7, sun: 2.2,
        shadow: .12, runner: 0x3b38ff, roll: 0x8ea2ff, core: BRAND, shirt: 0xffffff, logo: BRAND,
    },
    dark: {
        label: '#c7d2fe', thread: 0x818cf8, threadOpacity: .45, ring: 0x818cf8,
        pad: 0x1b2150, hemiSky: 0x9fa8ff, hemiGround: 0x0a0d2a, hemi: 1.1, sun: 1.7,
        shadow: .35, runner: 0x7c7bff, roll: 0x6d7fe8, core: 0x818cf8, shirt: 0xf1f3ff, logo: BRAND,
    },
};

export function initLoginScene(canvas, { lite = false } = {}) {
    let renderer;
    try {
        renderer = new THREE.WebGLRenderer({ canvas, antialias: !lite, alpha: true, powerPreference: 'low-power' });
    } catch (e) {
        return null;                       // WebGL yo'q — sahifa sahnasiz ishlayveradi
    }
    renderer.setPixelRatio(lite ? 1 : Math.min(window.devicePixelRatio || 1, 1.5));
    renderer.shadowMap.enabled = !lite;
    renderer.shadowMap.type = THREE.PCFSoftShadowMap;

    const scene = new THREE.Scene();
    const camera = new THREE.PerspectiveCamera(30, 1, .1, 100);

    const hemi = new THREE.HemisphereLight(0xffffff, 0xc7cdea, 1.7);
    scene.add(hemi);
    const sun = new THREE.DirectionalLight(0xffffff, 2.2);
    sun.position.set(-4, 10, 6);
    sun.castShadow = !lite;
    sun.shadow.mapSize.set(1024, 1024);
    Object.assign(sun.shadow.camera, { left: -12, right: 12, top: 8, bottom: -8 });
    scene.add(sun);

    const world = new THREE.Group();
    scene.add(world);
    const ground = new THREE.Mesh(new THREE.PlaneGeometry(60, 30), new THREE.ShadowMaterial({ opacity: .12 }));
    ground.rotation.x = -Math.PI / 2;
    ground.receiveShadow = true;
    world.add(ground);

    const mat = (color, roughness = .6, extra = {}) => new THREE.MeshStandardMaterial({ color, roughness, ...extra });
    const castAll = (o) => { o.traverse(m => { if (m.isMesh) { m.castShadow = !lite; m.receiveShadow = !lite; } }); return o; };
    const themed = [];                     // [material, kalit] — mavzu almashganda rangi yangilanadi

    // ---------- 1. Paxta chanog'i (logodagi paxta) ----------
    function cottonBoll() {
        const g = new THREE.Group();
        const white = mat(0xffffff, .95);
        const puff = new THREE.SphereGeometry(.4, 24, 18);
        const p = puff.attributes.position, v = new THREE.Vector3();
        for (let i = 0; i < p.count; i++) {
            v.fromBufferAttribute(p, i);
            v.multiplyScalar(1 + Math.sin(v.x * 18) * Math.cos(v.y * 16) * Math.sin(v.z * 14) * .05);
            p.setXYZ(i, v.x, v.y, v.z);
        }
        puff.computeVertexNormals();
        for (let k = 0; k < 5; k++) {
            const a = k / 5 * Math.PI * 2;
            const m = new THREE.Mesh(puff, white);
            m.position.set(Math.cos(a) * .36, .05 + (k % 2) * .08, Math.sin(a) * .36);
            g.add(m);
        }
        const top = new THREE.Mesh(puff, white);
        top.position.y = .34; top.scale.setScalar(.92);
        g.add(top);
        const leaf = mat(0x6b4a2b, .8);
        for (let k = 0; k < 5; k++) {
            const a = k / 5 * Math.PI * 2 + .3;
            const l = new THREE.Mesh(new THREE.ConeGeometry(.15, .5, 4), leaf);
            l.position.set(Math.cos(a) * .4, -.26, Math.sin(a) * .4);
            l.rotation.set(Math.sin(a) * 1.9, 0, -Math.cos(a) * 1.9);
            g.add(l);
        }
        const twig = new THREE.Mesh(new THREE.CylinderGeometry(.035, .05, .5, 8), mat(0x5b3d22));
        twig.position.y = -.42;
        g.add(twig);
        g.position.y = .95;
        return g;
    }

    // ---------- 2. Ip konusi ----------
    function yarnCone() {
        const g = new THREE.Group();
        const c = document.createElement('canvas'); c.width = 32; c.height = 256;
        const x = c.getContext('2d');
        for (let y = 0; y < 256; y += 3) { x.fillStyle = y % 6 ? '#f8fafc' : '#dde3f4'; x.fillRect(0, y, 32, 3); }
        const t = new THREE.CanvasTexture(c); t.wrapS = THREE.RepeatWrapping; t.repeat.set(8, 1);
        const cone = new THREE.Mesh(new THREE.CylinderGeometry(.42, .62, 1.3, 48), new THREE.MeshStandardMaterial({ map: t, roughness: .85 }));
        cone.position.y = .8;
        g.add(cone);
        const coreMat = mat(BRAND, .4); themed.push([coreMat, 'core']);
        const core = new THREE.Mesh(new THREE.CylinderGeometry(.14, .2, 1.6, 24), coreMat);
        core.position.y = .8;
        g.add(core);
        return g;
    }

    // ---------- 3. Mato rulon ----------
    function fabricRoll() {
        const g = new THREE.Group();
        const c = document.createElement('canvas'); c.width = 128; c.height = 16;
        const x = c.getContext('2d');
        x.fillStyle = '#ffffff'; x.fillRect(0, 0, 128, 16);
        for (let i = 0; i < 128; i += 4) { x.fillStyle = 'rgba(0,0,0,.06)'; x.fillRect(i, 0, 2, 16); }
        const t = new THREE.CanvasTexture(c); t.wrapS = t.wrapT = THREE.RepeatWrapping; t.repeat.set(6, 1);
        const cloth = new THREE.MeshStandardMaterial({ color: 0x8ea2ff, map: t, roughness: .9 }); themed.push([cloth, 'roll']);
        const r = new THREE.Mesh(new THREE.CylinderGeometry(.5, .5, 1.6, 48), cloth);
        r.rotation.z = Math.PI / 2; r.position.y = .5;
        g.add(r);
        const sheet = new THREE.Mesh(new THREE.BoxGeometry(1.6, .03, 1.2), cloth);
        sheet.position.set(0, .015, .9);
        g.add(sheet);
        const capMat = mat(BRAND); themed.push([capMat, 'core']);
        for (const s of [-1, 1]) {
            const cap = new THREE.Mesh(new THREE.CylinderGeometry(.12, .12, .1, 24), capMat);
            cap.rotation.z = Math.PI / 2; cap.position.set(s * .83, .5, 0);
            g.add(cap);
        }
        return g;
    }

    // ---------- 4. Tikilgan futbolka ----------
    function shirt() {
        const s = new THREE.Shape();
        s.moveTo(-.4, .8); s.quadraticCurveTo(0, .55, .4, .8); s.lineTo(.9, .62); s.lineTo(1.25, .12);
        s.lineTo(.86, -.1); s.lineTo(.72, .15); s.lineTo(.72, -1.0); s.quadraticCurveTo(0, -1.08, -.72, -1.0);
        s.lineTo(-.72, .15); s.lineTo(-.86, -.1); s.lineTo(-1.25, .12); s.lineTo(-.9, .62); s.lineTo(-.4, .8);
        const geo = new THREE.ExtrudeGeometry(s, { depth: .14, bevelEnabled: true, bevelThickness: .08, bevelSize: .06, bevelSegments: 5, curveSegments: 20 });
        geo.center();
        const shirtMat = mat(0xffffff, .85); themed.push([shirtMat, 'shirt']);
        const g = new THREE.Group();
        const m = new THREE.Mesh(geo, shirtMat); m.position.y = 1.1;
        g.add(m);
        const logo = new THREE.Mesh(new THREE.CircleGeometry(.15, 24), mat(BRAND));
        logo.position.set(.28, 1.42, .16);
        g.add(logo);
        return g;
    }

    // ---------- 5. Stikerli quti ----------
    function roundedBox(w, h, d, r) {
        const s = new THREE.Shape();
        s.moveTo(-w / 2 + r, -h / 2); s.lineTo(w / 2 - r, -h / 2); s.quadraticCurveTo(w / 2, -h / 2, w / 2, -h / 2 + r);
        s.lineTo(w / 2, h / 2 - r); s.quadraticCurveTo(w / 2, h / 2, w / 2 - r, h / 2); s.lineTo(-w / 2 + r, h / 2);
        s.quadraticCurveTo(-w / 2, h / 2, -w / 2, h / 2 - r); s.lineTo(-w / 2, -h / 2 + r); s.quadraticCurveTo(-w / 2, -h / 2, -w / 2 + r, -h / 2);
        const g = new THREE.ExtrudeGeometry(s, { depth: d - r * 2, bevelEnabled: true, bevelThickness: r, bevelSize: r * .6, bevelSegments: 3, curveSegments: 6 });
        g.center();
        return g;
    }
    function packedBox() {
        const g = new THREE.Group();
        const b = new THREE.Mesh(roundedBox(1.4, 1, 1.1, .06), mat(0xd8b384, .85));
        b.position.y = .5;
        g.add(b);
        const tape = new THREE.Mesh(new THREE.BoxGeometry(.25, .02, 1.12), mat(0xc29a66, .5));
        tape.position.y = 1.005;
        g.add(tape);
        // tasodifiy naqsh — hech qanday haqiqiy kodni bildirmaydi
        const c = document.createElement('canvas'); c.width = c.height = 96;
        const q = c.getContext('2d');
        q.fillStyle = '#fff'; q.fillRect(0, 0, 96, 96); q.fillStyle = '#040361';
        for (let y = 0; y < 12; y++) for (let x = 0; x < 12; x++) if (Math.random() > .5) q.fillRect(12 + x * 6, 12 + y * 6, 6, 6);
        for (const [x, y] of [[12, 12], [54, 12], [12, 54]]) {
            q.fillRect(x, y, 30, 30); q.fillStyle = '#fff'; q.fillRect(x + 5, y + 5, 20, 20);
            q.fillStyle = '#040361'; q.fillRect(x + 10, y + 10, 10, 10);
        }
        const tx = new THREE.CanvasTexture(c); tx.magFilter = THREE.NearestFilter;
        const st = new THREE.Mesh(new THREE.PlaneGeometry(.5, .5), new THREE.MeshBasicMaterial({ map: tx }));
        st.position.set(.3, .5, .556);
        g.add(st);
        return g;
    }

    // ---------- Yozuvlar (aniq ko'rinishi uchun 2x kanvas) ----------
    function makeLabel(text) {
        const c = document.createElement('canvas'); c.width = 512; c.height = 128;
        const tex = new THREE.CanvasTexture(c);
        tex.colorSpace = THREE.SRGBColorSpace;
        const sprite = new THREE.Sprite(new THREE.SpriteMaterial({ map: tex, transparent: true, depthWrite: false, depthTest: false }));
        sprite.scale.set(2.4, .6, 1);
        sprite.position.set(0, .02, 1.95);
        sprite.renderOrder = 10;
        sprite.userData.draw = (color) => {
            const x = c.getContext('2d');
            x.clearRect(0, 0, 512, 128);
            x.font = '800 60px Inter, "Segoe UI", Roboto, Arial, sans-serif';
            x.textAlign = 'center'; x.fillStyle = color; x.fillText(text, 256, 84);
            tex.needsUpdate = true;
        };
        return sprite;
    }

    const NAMES = ['Paxta', 'Ip', 'Mato', 'Tikuv', 'Qadoq'];
    const MAKERS = [cottonBoll, yarnCone, fabricRoll, shirt, packedBox];
    const padMat = mat(0xffffff, .5); themed.push([padMat, 'pad']);
    const stations = MAKERS.map((make, i) => {
        const st = new THREE.Group();
        st.position.set(-8 + i * 4, 0, Math.sin(i * 1.3) * .8);
        const pad = new THREE.Mesh(new THREE.CylinderGeometry(1.2, 1.3, .18, 48), padMat);
        pad.position.y = -.09; pad.receiveShadow = !lite;
        st.add(pad);
        const ringMat = new THREE.MeshBasicMaterial({ color: BRAND, transparent: true, opacity: .15 });
        const ring = new THREE.Mesh(new THREE.TorusGeometry(1.25, .03, 8, 64), ringMat);
        ring.rotation.x = Math.PI / 2; ring.position.y = .01;
        st.add(ring);
        const obj = castAll(make());
        st.add(obj);
        const label = makeLabel(NAMES[i]);
        st.add(label);
        st.userData = { obj, ring, label, hover: 0 };
        world.add(st);
        return st;
    });

    // ---------- Bosqichlarni bog'lovchi ip va yuguruvchi nur ----------
    const pts = stations.map(s => new THREE.Vector3(s.position.x, .25, s.position.z));
    const curve = new THREE.CatmullRomCurve3([new THREE.Vector3(-11, .25, 0), ...pts, new THREE.Vector3(11, .25, 0)]);
    const threadMat = mat(BRAND, .4, { transparent: true, opacity: .32 });
    world.add(new THREE.Mesh(new THREE.TubeGeometry(curve, 300, .025, 8), threadMat));
    const runnerMat = new THREE.MeshStandardMaterial({ color: BRAND, emissive: 0x3b38ff, emissiveIntensity: .9 });
    const runner = new THREE.Mesh(new THREE.SphereGeometry(.13, 24, 24), runnerMat);
    world.add(runner);
    const glow = new THREE.PointLight(0x5b5bff, 6, 3);
    runner.add(glow);
    // nur izi
    const TRAIL = lite ? 0 : 14;
    const trail = [];
    for (let i = 0; i < TRAIL; i++) {
        const m = new THREE.Mesh(new THREE.SphereGeometry(.1 * (1 - i / TRAIL), 12, 12),
            new THREE.MeshBasicMaterial({ color: 0x5b5bff, transparent: true, opacity: .5 * (1 - i / TRAIL), depthWrite: false }));
        world.add(m); trail.push(m);
    }

    // ---------- Kun / Tun ----------
    function applyTheme() {
        const t = document.documentElement.classList.contains('theme-light') ? THEMES.light : THEMES.dark;
        hemi.color.setHex(t.hemiSky); hemi.groundColor.setHex(t.hemiGround); hemi.intensity = t.hemi;
        sun.intensity = t.sun;
        ground.material.opacity = t.shadow;
        threadMat.color.setHex(t.thread); threadMat.opacity = t.threadOpacity;
        runnerMat.emissive.setHex(t.runner); glow.color.setHex(t.runner);
        trail.forEach(m => m.material.color.setHex(t.runner));
        themed.forEach(([m, key]) => m.color.setHex(t[key]));
        stations.forEach(s => { s.userData.ring.material.color.setHex(t.ring); s.userData.label.userData.draw(t.label); });
        render();
    }
    const themeObserver = new MutationObserver(applyTheme);
    themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['class'] });

    // ---------- O'lcham va joylashuv ----------
    let wide = true;
    function resize() {
        const w = canvas.clientWidth, h = canvas.clientHeight;
        if (!w || !h) return;
        renderer.setSize(w, h, false);
        camera.aspect = w / h;
        camera.updateProjectionMatrix();
        wide = window.innerWidth >= 1024;
        if (wide) {
            world.position.set(-2.35, 1.3, 0);
            world.scale.setScalar(.44);
        } else {
            // tor ekran: sahna yuqoridagi tasmada, butun zanjir sig'adi
            world.position.set(0, .5, 0);
            world.scale.setScalar(Math.min(.72, .74 * camera.aspect / 1.6));
        }
        // tor ekranda yozuvlar mayda bo'lib qolmasin
        const k = wide ? 1 : Math.min(1.9, Math.max(1, .62 / world.scale.x * 1.1));
        stations.forEach(s => s.userData.label.scale.set(2.4 * k, .6 * k, 1));
        render();
    }
    window.addEventListener('resize', resize);

    // ---------- Sichqoncha / sensor ----------
    let mx = 0, my = 0;
    const pointer = new THREE.Vector2(-9, -9), ray = new THREE.Raycaster();
    window.addEventListener('pointermove', (e) => {
        mx = e.clientX / window.innerWidth - .5;
        my = e.clientY / window.innerHeight - .5;
        const r = canvas.getBoundingClientRect();
        pointer.set((e.clientX - r.left) / r.width * 2 - 1, -(e.clientY - r.top) / r.height * 2 + 1);
    }, { passive: true });

    // ---------- Animatsiya ----------
    const still = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    const clock = new THREE.Clock();
    const minFrame = lite ? 1 / 30 : 0;
    let raf = 0, last = 0, t = 0;

    function update(dt) {
        t += dt;
        const u = (t * .07) % 1;
        runner.position.copy(curve.getPointAt(u));
        for (let i = 0; i < TRAIL; i++) trail[i].position.copy(curve.getPointAt((u - (i + 1) * .0045 + 1) % 1));

        ray.setFromCamera(pointer, camera);
        stations.forEach((s, i) => {
            const hit = ray.intersectObject(s, true).length > 0;
            s.userData.hover += ((hit ? 1 : 0) - s.userData.hover) * .12;
            const d = Math.abs(s.position.x - runner.position.x);
            const hot = Math.max(Math.max(0, 1 - d / 1.6), s.userData.hover);
            s.userData.obj.position.y = hot * .35 + Math.sin(t * 1.2 + i) * .05;
            s.userData.obj.rotation.y = t * .35 + i + hot * 1.5;
            s.userData.ring.material.opacity = .15 + hot * .7;
            s.userData.ring.scale.setScalar(1 + hot * .06);
        });
        camera.position.set(mx * 2, 6.5 - my * 1.2, 16);
        camera.lookAt(0, .9, 0);
    }
    function render() { renderer.render(scene, camera); }
    function loop(now) {
        raf = requestAnimationFrame(loop);
        const dt = Math.min(clock.getDelta(), .1);
        last += dt;
        if (last < minFrame) return;
        update(last); last = 0;
        render();
    }
    function start() { if (!raf && !still && !document.hidden) { clock.getDelta(); raf = requestAnimationFrame(loop); } }
    function stop() { cancelAnimationFrame(raf); raf = 0; }
    document.addEventListener('visibilitychange', () => (document.hidden ? stop() : start()));

    resize();
    applyTheme();
    update(still ? 2.5 : 0);    // harakat kamaytirilgan bo'lsa — chiroyli bitta kadr
    render();
    start();

    return { stop, renderer };
}
