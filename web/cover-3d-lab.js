/* 封面动态背景 · 五个真正会动的 Three.js 实时 3D 方案
   设计原则：明显的镜头运动 / 体积光 / 粒子流 / 纵深视差，
   但速度克制，始终给警徽和文字留出中心暗区。 */
(() => {
  'use strict';

  const SCENES = [
    {
      index: '01', name: '星门跃迁', accent: '#6fb6ff',
      desc: '镜头持续穿过星环与光尘隧道，速度感最强，像一次空天跃迁。',
    },
    {
      index: '02', name: '警灯夜巡', accent: '#ff4d5e',
      desc: '红蓝灯阵在雨夜城市上空扫射，警察语义最直接。',
    },
    {
      index: '03', name: '金徽星环', accent: '#e8c46a',
      desc: '三道金色轨道环围绕警徽运转，金属高光与金尘飘浮，荣誉感最强。',
    },
    {
      index: '04', name: '遥感巡航', accent: '#45e0c0',
      desc: '镜头低空掠过三维地形，等高线流动、扫描光柱跟随，最贴遥感业务。',
    },
    {
      index: '05', name: '天网脉冲', accent: '#5aa8ff',
      desc: '经纬球、数据弧线与脉冲节点持续运转，镜头缓慢绕行，指挥中心态势感。',
    },
    {
      index: '06', name: '卫星过境', accent: '#6fd0ff',
      desc: '卫星掠过地球弧线，扫描锥锁定地面目标，警务遥感语义最完整。',
    },
    {
      index: '07', name: '雷达警情', accent: '#ffb84d',
      desc: '三维城市上雷达环持续扩散，警情热点闪烁，指挥中心态势感。',
    },
    {
      index: '08', name: '多源融合', accent: '#8fa8ff',
      desc: '光学、SAR、矢量图层在空中堆叠融合，数据流汇入目标核心。',
    },
  ];

  const canvas = document.getElementById('scene');
  const errBox = document.getElementById('gl-error');
  const params = new URLSearchParams(location.search);
  const freeze = params.has('freeze') ? parseFloat(params.get('freeze')) : null;
  const startScene = Math.max(0, Math.min(7, (parseInt(params.get('scene'), 10) || 1) - 1));
  const isPicks = params.get('set') === 'picks';
  const PICKS = [0, 5, 6, 7];
  const hideUI = params.get('ui') === '0';
  if (hideUI) document.body.classList.add('ui-hidden');

  const TAU = Math.PI * 2;
  const V3 = THREE.Vector3;

  let renderer;
  try {
    renderer = new THREE.WebGLRenderer({
      canvas,
      antialias: true,
      alpha: false,
      powerPreference: 'high-performance',
    });
  } catch (err) {
    showError(err);
    return;
  }

  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.75));
  renderer.setSize(window.innerWidth, window.innerHeight, false);
  renderer.outputEncoding = THREE.sRGBEncoding;
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  renderer.toneMappingExposure = 1.08;

  const GLOW_TEX = makeGlowTexture();
  const NOISE = `
    float hash21(vec2 p){
      p=fract(p*vec2(123.34,456.21));
      p+=dot(p,p+45.32);
      return fract(p.x*p.y);
    }
    float vnoise(vec2 p){
      vec2 i=floor(p), f=fract(p);
      f=f*f*(3.-2.*f);
      float a=hash21(i), b=hash21(i+vec2(1.,0.));
      float c=hash21(i+vec2(0.,1.)), d=hash21(i+vec2(1.,1.));
      return mix(mix(a,b,f.x),mix(c,d,f.x),f.y);
    }
  `;

  /* ---------------- 通用小工具 ---------------- */

  function makeGlowTexture() {
    const c = document.createElement('canvas');
    c.width = c.height = 128;
    const g = c.getContext('2d');
    const grad = g.createRadialGradient(64, 64, 0, 64, 64, 64);
    grad.addColorStop(0, 'rgba(255,255,255,1)');
    grad.addColorStop(0.18, 'rgba(255,255,255,.82)');
    grad.addColorStop(0.42, 'rgba(255,255,255,.28)');
    grad.addColorStop(0.72, 'rgba(255,255,255,.06)');
    grad.addColorStop(1, 'rgba(255,255,255,0)');
    g.fillStyle = grad;
    g.fillRect(0, 0, 128, 128);
    const tex = new THREE.CanvasTexture(c);
    tex.encoding = THREE.sRGBEncoding;
    return tex;
  }

  function glow(color, size, opacity) {
    const sprite = new THREE.Sprite(new THREE.SpriteMaterial({
      map: GLOW_TEX,
      color,
      transparent: true,
      opacity,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
      toneMapped: false,
    }));
    sprite.scale.set(size, size, 1);
    return sprite;
  }

  function addStars(scene, count, radius, size, color, opacity) {
    const pos = new Float32Array(count * 3);
    for (let i = 0; i < count; i++) {
      const r = radius * (0.55 + Math.random() * 0.45);
      const th = Math.random() * TAU;
      const ph = Math.acos(2 * Math.random() - 1);
      pos[i * 3] = Math.sin(ph) * Math.cos(th) * r;
      pos[i * 3 + 1] = Math.cos(ph) * r;
      pos[i * 3 + 2] = Math.sin(ph) * Math.sin(th) * r;
    }
    const geo = new THREE.BufferGeometry();
    geo.setAttribute('position', new THREE.BufferAttribute(pos, 3));
    const mat = new THREE.PointsMaterial({
      size, color, map: GLOW_TEX, transparent: true, opacity,
      blending: THREE.AdditiveBlending, depthWrite: false, sizeAttenuation: true,
      fog: false, toneMapped: false,
    });
    const pts = new THREE.Points(geo, mat);
    scene.add(pts);
    return pts;
  }

  function lineGeo(points) {
    const geo = new THREE.BufferGeometry().setFromPoints(points);
    return geo;
  }

  function circlePoints(radius, segments) {
    const arr = [];
    for (let i = 0; i <= segments; i++) {
      const a = i / segments * TAU;
      arr.push(new V3(Math.cos(a) * radius, Math.sin(a) * radius, 0));
    }
    return arr;
  }

  /* ---------------- A 星门跃迁 ---------------- */

  function buildGate() {
    const scene = new THREE.Scene();
    scene.background = new THREE.Color(0x000105);
    const camera = new THREE.PerspectiveCamera(58, 1, 0.1, 500);
    camera.position.set(0, 0, 8.2);

    const ringGeo = new THREE.TorusGeometry(3.35, 0.045, 8, 180);
    const auraGeo = new THREE.TorusGeometry(3.35, 0.17, 8, 180);
    const notchGeo = new THREE.BoxGeometry(0.13, 0.38, 0.13);
    const rings = [];
    const N = 20, TOTAL = 120, SPACING = 6.0, SPEED = 7.4;

    for (let i = 0; i < N; i++) {
      const gold = i % 2 === 0;
      const color = gold ? 0xffbf55 : 0x3f8cff;
      const ringMat = new THREE.MeshBasicMaterial({
        color, transparent: true, opacity: gold ? 0.52 : 0.58,
        blending: THREE.AdditiveBlending, depthWrite: false, toneMapped: false,
      });
      const auraMat = new THREE.MeshBasicMaterial({
        color, transparent: true, opacity: 0.055,
        blending: THREE.AdditiveBlending, depthWrite: false, toneMapped: false,
      });
      const notchMat = new THREE.MeshBasicMaterial({
        color: gold ? 0xffe6b0 : 0xd0ecff, transparent: true, opacity: 0.95,
        blending: THREE.AdditiveBlending, depthWrite: false, toneMapped: false,
      });
      const g = new THREE.Group();
      g.add(new THREE.Mesh(ringGeo, ringMat));
      g.add(new THREE.Mesh(auraGeo, auraMat));
      g.userData.ringMat = ringMat;
      g.userData.auraMat = auraMat;
      g.userData.baseOpacity = gold ? 0.52 : 0.58;
      g.userData.baseAura = 0.055;
      for (let k = 0; k < 3; k++) {
        const n = new THREE.Mesh(notchGeo, notchMat);
        const a = k / 3 * TAU + i * 0.4;
        n.position.set(Math.cos(a) * 3.35, Math.sin(a) * 3.35, 0);
        n.rotation.z = a;
        g.add(n);
      }
      scene.add(g);
      rings.push(g);
    }

    // 隧道壁的纵向光流，给画面补上包围感
    const wallMat = new THREE.ShaderMaterial({
      uniforms: { uTime: { value: 0 } },
      transparent: true,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
      side: THREE.BackSide,
      vertexShader: `
        varying vec2 vUv;
        void main(){
          vUv=uv;
          gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);
        }
      `,
      fragmentShader: `
        uniform float uTime;
        varying vec2 vUv;
        ${NOISE}
        void main(){
          float colId=floor(vUv.x*110.);
          float fx=fract(vUv.x*110.);
          float line=1.-smoothstep(.0,.16,min(fx,1.-fx));
          float dash=smoothstep(.18,.5,fract(vUv.y*11.-uTime*.9+hash21(vec2(colId,3.))*.45));
          float fade=smoothstep(0.,.18,vUv.y)*(1.-smoothstep(.62,1.,vUv.y));
          float gold=step(.84,hash21(vec2(colId,7.)));
          vec3 col=mix(vec3(.14,.52,1.),vec3(1.,.70,.26),gold);
          gl_FragColor=vec4(col,line*dash*fade*(.10+gold*.08));
        }
      `,
    });
    const wall = new THREE.Mesh(new THREE.CylinderGeometry(10, 10, 150, 64, 1, true), wallMat);
    wall.rotation.x = Math.PI / 2;
    wall.position.z = -62;
    scene.add(wall);

    // 隧道尽头的旋转星云
    const vortexMat = new THREE.ShaderMaterial({
      uniforms: { uTime: { value: 0 } },
      transparent: true,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
      side: THREE.DoubleSide,
      vertexShader: `
        varying vec2 vUv;
        void main(){
          vUv=uv;
          gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);
        }
      `,
      fragmentShader: `
        uniform float uTime;
        varying vec2 vUv;
        ${NOISE}
        void main(){
          vec2 q=vUv-.5;
          float r=length(q)*2.;
          float a=atan(q.y,q.x);
          float n=vnoise(vec2(a*2.4,r*4.-uTime*.5));
          float sp=sin(a*3.+log(r+.05)*9.-uTime*1.9+n*2.4);
          float arms=pow(.5+.5*sp,3.);
          float mask=(1.-smoothstep(.10,1.,r))*smoothstep(0.,.20,r);
          vec3 col=mix(vec3(.10,.40,1.),vec3(1.,.68,.24),smoothstep(.15,.95,r));
          gl_FragColor=vec4(col,arms*mask*.46);
        }
      `,
    });
    const vortex = new THREE.Mesh(new THREE.PlaneGeometry(46, 46), vortexMat);
    vortex.position.z = -46;
    scene.add(vortex);

    // 飞掠的星线
    const starCount = 700;
    const pos = new Float32Array(starCount * 2 * 3);
    const seed = new Float32Array(starCount * 2);
    const tail = new Float32Array(starCount * 2);
    const col = new Float32Array(starCount * 2 * 3);
    for (let i = 0; i < starCount; i++) {
      const a = Math.random() * TAU;
      const r = Math.sqrt(Math.random()) * 5.8;
      const x = Math.cos(a) * r;
      const y = Math.sin(a) * r;
      const s = Math.random();
      const isGold = Math.random() < 0.22;
      const cr = isGold ? 1.0 : 0.55 + Math.random() * 0.35;
      const cg = isGold ? 0.78 : 0.78 + Math.random() * 0.2;
      const cb = isGold ? 0.36 : 1.0;
      for (let k = 0; k < 2; k++) {
        const j = i * 2 + k;
        pos[j * 3] = x;
        pos[j * 3 + 1] = y;
        pos[j * 3 + 2] = 0;
        seed[j] = s;
        tail[j] = k;
        col[j * 3] = cr;
        col[j * 3 + 1] = cg;
        col[j * 3 + 2] = cb;
      }
    }
    const sgeo = new THREE.BufferGeometry();
    sgeo.setAttribute('position', new THREE.BufferAttribute(pos, 3));
    sgeo.setAttribute('aSeed', new THREE.BufferAttribute(seed, 1));
    sgeo.setAttribute('aTail', new THREE.BufferAttribute(tail, 1));
    sgeo.setAttribute('aColor', new THREE.BufferAttribute(col, 3));
    const streakMat = new THREE.ShaderMaterial({
      uniforms: { uTime: { value: 0 } },
      transparent: true,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
      vertexShader: `
        attribute float aSeed;
        attribute float aTail;
        attribute vec3 aColor;
        uniform float uTime;
        varying vec3 vColor;
        varying float vA;
        void main(){
          vec3 p=position;
          float z=-104.0+mod(aSeed*104.0+uTime*8.4,104.0);
          p.z=z-aTail*2.4;
          vec4 mv=modelViewMatrix*vec4(p,1.);
          gl_Position=projectionMatrix*mv;
          vColor=aColor;
          vA=(1.0-aTail*.88)*smoothstep(0.,12.,-p.z);
        }
      `,
      fragmentShader: `
        varying vec3 vColor;
        varying float vA;
        void main(){
          gl_FragColor=vec4(vColor*1.45,vA*.95);
        }
      `,
    });
    scene.add(new THREE.LineSegments(sgeo, streakMat));

    const farGlow = glow(0x2f6dff, 44, 0.50);
    farGlow.position.set(0, 0, -72);
    scene.add(farGlow);
    const farGlow2 = glow(0xd8a94a, 17, 0.34);
    farGlow2.position.set(0, 0, -46);
    scene.add(farGlow2);

    // 少量静态深空星
    addStars(scene, 380, 150, 0.8, 0x9fbcff, 0.75);

    const update = (t) => {
      for (let i = 0; i < rings.length; i++) {
        const g = rings[i];
        const z = -TOTAL + ((i * SPACING + t * SPEED) % TOTAL);
        g.position.z = z;
        g.rotation.z = t * 0.20 + i * 0.22;
        g.visible = z < 1.2;
        const nearFade = Math.min(1, Math.max(0, (-z) / 14));
        g.userData.ringMat.opacity = g.userData.baseOpacity * nearFade;
        g.userData.auraMat.opacity = g.userData.baseAura * nearFade;
      }
      vortexMat.uniforms.uTime.value = t;
      wallMat.uniforms.uTime.value = t;
      streakMat.uniforms.uTime.value = t;
      farGlow.material.opacity = 0.42 + 0.10 * Math.sin(t * 1.1);
      camera.position.x = Math.sin(t * 0.21) * 0.20;
      camera.position.y = Math.cos(t * 0.17) * 0.14;
      camera.lookAt(0, 0, -18);
      camera.rotation.z = Math.sin(t * 0.13) * 0.045;
    };

    return { scene, camera, update };
  }

  /* ---------------- B 警灯矩阵 ---------------- */

  function buildSiren() {
    const scene = new THREE.Scene();
    scene.background = new THREE.Color(0x000206);
    scene.fog = new THREE.FogExp2(0x000206, 0.017);
    const camera = new THREE.PerspectiveCamera(50, 1, 0.1, 250);
    camera.position.set(0, 0.9, 11);

    const ground = new THREE.Mesh(
      new THREE.PlaneGeometry(320, 320),
      new THREE.MeshBasicMaterial({ color: 0x010208 })
    );
    ground.rotation.x = -Math.PI / 2;
    ground.position.y = -3.1;
    scene.add(ground);

    const poolMat = new THREE.ShaderMaterial({
      uniforms: { uTime: { value: 0 } },
      transparent: true,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
      vertexShader: `
        varying vec3 vWorld;
        void main(){
          vWorld=(modelMatrix*vec4(position,1.)).xyz;
          gl_Position=projectionMatrix*viewMatrix*vec4(vWorld,1.);
        }
      `,
      fragmentShader: `
        uniform float uTime;
        varying vec3 vWorld;
        ${NOISE}
        void main(){
          vec2 q=vWorld.xz;
          float fade=exp(-length(q)*.045);
          float red=exp(-length(q-vec2(-5.,2.))*.14);
          float blue=exp(-length(q-vec2(5.,2.))*.14);
          float n=vnoise(q*.32+vec2(0.,uTime*.18));
          float ripple=pow(max(0.,sin(length(q)*1.4-uTime*1.6+n*3.)),8.);
          float streak=pow(max(0.,sin(q.x*1.05+n*3.)),10.)*exp(-abs(q.y)*.075);
          vec3 col=vec3(.40,.018,.040)*red+vec3(.016,.10,.40)*blue;
          col*=(.30+.70*n)*(1.+ripple*.8)*fade;
          col+=(vec3(.34,.015,.03)*red+vec3(.015,.08,.32)*blue)*streak*.9*fade;
          gl_FragColor=vec4(col,.38);
        }
      `,
    });
    const pool = new THREE.Mesh(new THREE.PlaneGeometry(170, 170), poolMat);
    pool.rotation.x = -Math.PI / 2;
    pool.position.y = -3.06;
    scene.add(pool);

    const rig = new THREE.Group();
    rig.position.set(0, -1.95, -1.3);
    scene.add(rig);

    // 警灯灯排本体：固定朝向镜头，不跟着光束旋转
    const bar = new THREE.Group();
    const barGeo = new THREE.BoxGeometry(1.55, 0.12, 0.18);
    const redBar = new THREE.Mesh(barGeo, new THREE.MeshBasicMaterial({
      color: 0xff1028, blending: THREE.AdditiveBlending, transparent: true, opacity: 0.9, toneMapped: false,
    }));
    redBar.position.x = -0.82;
    const blueBar = new THREE.Mesh(barGeo, new THREE.MeshBasicMaterial({
      color: 0x1048ff, blending: THREE.AdditiveBlending, transparent: true, opacity: 0.9, toneMapped: false,
    }));
    blueBar.position.x = 0.82;
    bar.add(redBar, blueBar);
    bar.add(new THREE.Mesh(new THREE.BoxGeometry(3.45, 0.075, 0.24), new THREE.MeshBasicMaterial({
      color: 0x080b12,
    })));
    bar.position.y = 0.02;
    rig.add(bar);

    const coneGeo = new THREE.ConeGeometry(2.9, 28, 40, 1, true);
    coneGeo.rotateX(Math.PI);
    coneGeo.translate(0, 14, 0);
    const coreGeo = new THREE.ConeGeometry(0.32, 28, 24, 1, true);
    coreGeo.rotateX(Math.PI);
    coreGeo.translate(0, 14, 0);

    const beamMats = [];
    const beams = [];
    for (let i = 0; i < 6; i++) {
      const cluster = i < 3 ? 0 : 1;
      const base = cluster ? 0 : Math.PI;
      const off = (i % 3 - 1) * 0.34;
      const color = cluster ? 0x2f6bff : 0xff2438;

      const mat = new THREE.ShaderMaterial({
        uniforms: {
          uTime: { value: 0 },
          uColor: { value: new THREE.Color(color) },
          uSeed: { value: Math.random() * 10 },
          uOpacity: { value: 0.46 },
        },
        transparent: true,
        blending: THREE.AdditiveBlending,
        depthWrite: false,
        side: THREE.DoubleSide,
        vertexShader: `
          varying vec3 vN;
          varying vec3 vW;
          varying float vY;
          void main(){
            vY=position.y;
            vec4 w=modelMatrix*vec4(position,1.);
            vW=w.xyz;
            vN=normalize(mat3(modelMatrix)*normal);
            gl_Position=projectionMatrix*viewMatrix*w;
          }
        `,
        fragmentShader: `
          uniform float uTime;
          uniform vec3 uColor;
          uniform float uSeed;
          uniform float uOpacity;
          varying vec3 vN;
          varying vec3 vW;
          varying float vY;
          ${NOISE}
          void main(){
            float along=clamp(vY/28.,0.,1.);
            float fade=pow(1.-along,1.8)*smoothstep(0.,.06,along);
            vec3 V=normalize(cameraPosition-vW);
            float fres=pow(1.-abs(dot(normalize(vN),V)),1.4);
            float n=vnoise(vW.xz*.42+vW.y*.18+vec2(0.,uTime*.32+uSeed));
            float a=(.035+.36*fres)*fade*uOpacity*(.60+.40*n);
            gl_FragColor=vec4(uColor*(.72+.32*fres),a);
          }
        `,
      });
      beamMats.push(mat);
      const beam = new THREE.Mesh(coneGeo, mat);
      rig.add(beam);

      const coreMat = new THREE.ShaderMaterial({
        uniforms: {
          uTime: { value: 0 },
          uColor: { value: new THREE.Color(color) },
          uSeed: { value: Math.random() * 10 },
        },
        transparent: true,
        blending: THREE.AdditiveBlending,
        depthWrite: false,
        side: THREE.DoubleSide,
        vertexShader: `
          varying float vY;
          void main(){
            vY=position.y;
            gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);
          }
        `,
        fragmentShader: `
          uniform float uTime;
          uniform vec3 uColor;
          uniform float uSeed;
          varying float vY;
          ${NOISE}
          void main(){
            float along=clamp(vY/28.,0.,1.);
            float fade=pow(1.-along,1.5);
            float n=vnoise(vec2(vY*.6+uSeed,vY*.2+uTime*.6+uSeed));
            gl_FragColor=vec4(uColor,(.13+.08*n)*fade);
          }
        `,
      });
      beamMats.push(coreMat);
      const core = new THREE.Mesh(coreGeo, coreMat);
      rig.add(core);

      const src = glow(color, 0.72, 0.5);
      rig.add(src);

      const haze = glow(color, 6.0, 0.055);
      rig.add(haze);

      beams.push({ beam, core, src, haze, base, off, phase: Math.random() * TAU });
    }

    const hub = glow(0xff5a6a, 1.6, 0.14);
    hub.position.set(0, 0.1, 0);
    rig.add(hub);

    const UPV = new V3(0, 1, 0);
    const bDir = new V3();
    const bApex = new V3();
    const bQuat = new THREE.Quaternion();

    // 漂浮尘埃
    const dustCount = 700;
    const dpos = new Float32Array(dustCount * 3);
    const dbase = new Float32Array(dustCount);
    const dcol = new Float32Array(dustCount * 3);
    for (let i = 0; i < dustCount; i++) {
      dpos[i * 3] = (Math.random() - 0.5) * 30;
      dpos[i * 3 + 1] = -3 + Math.random() * 14;
      dpos[i * 3 + 2] = -14 + Math.random() * 18;
      dbase[i] = Math.random() * 14;
      const red = Math.random() < 0.5;
      dcol[i * 3] = red ? 0.9 : 0.35;
      dcol[i * 3 + 1] = red ? 0.22 : 0.5;
      dcol[i * 3 + 2] = red ? 0.26 : 1.0;
    }
    const dgeo = new THREE.BufferGeometry();
    dgeo.setAttribute('position', new THREE.BufferAttribute(dpos, 3));
    dgeo.setAttribute('color', new THREE.BufferAttribute(dcol, 3));
    const dust = new THREE.Points(dgeo, new THREE.PointsMaterial({
      size: 0.065, map: GLOW_TEX, vertexColors: true, transparent: true,
      opacity: 0.62, blending: THREE.AdditiveBlending, depthWrite: false, fog: false,
    }));
    scene.add(dust);

    // 雾团
    const fogSprites = [];
    for (let i = 0; i < 14; i++) {
      const s = glow(i % 3 === 0 ? 0x3a0812 : 0x071a38, 24 + Math.random() * 28, 0.05);
      s.position.set((Math.random() - 0.5) * 38, -2 + Math.random() * 11, -20 + Math.random() * 18);
      s.userData.y0 = s.position.y;
      s.userData.sp = 0.08 + Math.random() * 0.12;
      scene.add(s);
      fogSprites.push(s);
    }

    // 远处城市天际线，给警灯一个真实夜巡环境
    const city = new THREE.Group();
    const winPos = [];
    const winCol = [];
    const beaconSprites = [];
    for (let i = 0; i < 38; i++) {
      const w = 2.2 + Math.random() * 5.5;
      const h = 5 + Math.random() * 12;
      const d = 2 + Math.random() * 4;
      const x = (i / 38 - 0.5) * 118 + (Math.random() - 0.5) * 3;
      const z = -38 - Math.random() * 20;
      const b = new THREE.Mesh(
        new THREE.BoxGeometry(w, h, d),
        new THREE.MeshBasicMaterial({ color: 0x02060d })
      );
      b.position.set(x, h / 2 - 3.1, z);
      city.add(b);
      const nWin = 8 + Math.floor(Math.random() * 14);
      for (let k = 0; k < nWin; k++) {
        winPos.push(x + (Math.random() - 0.5) * w * 0.82, -3.1 + Math.random() * h * 0.86, z + d / 2 + 0.02);
        const warm = Math.random() < 0.62;
        winCol.push(warm ? 1.0 : 0.45, warm ? 0.72 : 0.65, warm ? 0.30 : 1.0);
      }
      if (h > 12 && Math.random() < 0.5) {
        const bc = glow(0xff2038, 0.55, 0.45);
        bc.position.set(x, h - 3.1 + 0.25, z);
        bc.userData.ph = Math.random() * TAU;
        city.add(bc);
        beaconSprites.push(bc);
      }
    }
    scene.add(city);
    const wgeo = new THREE.BufferGeometry();
    wgeo.setAttribute('position', new THREE.BufferAttribute(new Float32Array(winPos), 3));
    wgeo.setAttribute('color', new THREE.BufferAttribute(new Float32Array(winCol), 3));
    scene.add(new THREE.Points(wgeo, new THREE.PointsMaterial({
      size: 0.22, map: GLOW_TEX, vertexColors: true, transparent: true,
      opacity: 0.85, blending: THREE.AdditiveBlending, depthWrite: false,
      fog: false, toneMapped: false,
    })));

    // 夜雨
    const rainCount = 900;
    const rpos = new Float32Array(rainCount * 2 * 3);
    const rseed = new Float32Array(rainCount * 2);
    const rtail = new Float32Array(rainCount * 2);
    const rspeed = new Float32Array(rainCount * 2);
    for (let i = 0; i < rainCount; i++) {
      const x = (Math.random() - 0.5) * 48;
      const z = -20 + Math.random() * 30;
      const s = Math.random();
      const sp = 15 + Math.random() * 7;
      for (let k = 0; k < 2; k++) {
        const j = i * 2 + k;
        rpos[j * 3] = x;
        rpos[j * 3 + 1] = 0;
        rpos[j * 3 + 2] = z;
        rseed[j] = s;
        rtail[j] = k;
        rspeed[j] = sp;
      }
    }
    const rgeo = new THREE.BufferGeometry();
    rgeo.setAttribute('position', new THREE.BufferAttribute(rpos, 3));
    rgeo.setAttribute('aSeed', new THREE.BufferAttribute(rseed, 1));
    rgeo.setAttribute('aTail', new THREE.BufferAttribute(rtail, 1));
    rgeo.setAttribute('aSpeed', new THREE.BufferAttribute(rspeed, 1));
    const rainMat = new THREE.ShaderMaterial({
      uniforms: { uTime: { value: 0 } },
      transparent: true,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
      vertexShader: `
        attribute float aSeed;
        attribute float aTail;
        attribute float aSpeed;
        uniform float uTime;
        varying float vA;
        void main(){
          vec3 p=position;
          p.y=-3.0+mod(aSeed*23.0-uTime*aSpeed,23.0)-aTail*.75;
          vec4 mv=modelViewMatrix*vec4(p,1.);
          gl_Position=projectionMatrix*mv;
          vA=(1.0-aTail*.88)*.65;
        }
      `,
      fragmentShader: `
        varying float vA;
        void main(){
          gl_FragColor=vec4(vec3(.55,.72,1.),vA*.30);
        }
      `,
    });
    scene.add(new THREE.LineSegments(rgeo, rainMat));

    addStars(scene, 320, 130, 0.6, 0x9db4ff, 0.30);

    const update = (t) => {
      poolMat.uniforms.uTime.value = t;
      rainMat.uniforms.uTime.value = t;
      for (let i = 0; i < beams.length; i++) {
        const b = beams[i];
        const a = b.base + b.off + Math.sin(t * 0.38 + b.phase) * 0.20;
        bDir.set(Math.cos(a) * 0.92, 0.22, Math.sin(a) * 0.62).normalize();
        bQuat.setFromUnitVectors(UPV, bDir);
        bApex.set(Math.cos(a) * 0.90, 0.05, Math.sin(a) * 0.55);
        b.beam.position.copy(bApex);
        b.beam.quaternion.copy(bQuat);
        b.core.position.copy(bApex);
        b.core.quaternion.copy(bQuat);
        b.src.position.copy(bApex);
        b.haze.position.set(
          bApex.x + bDir.x * 9.5,
          bApex.y + bDir.y * 9.5,
          bApex.z + bDir.z * 9.5
        );
      }
      for (let i = 0; i < beaconSprites.length; i++) {
        const b = beaconSprites[i];
        b.material.opacity = 0.18 + 0.28 * Math.max(0, Math.sin(t * 1.8 + b.userData.ph));
      }
      for (let i = 0; i < beamMats.length; i++) {
        beamMats[i].uniforms.uTime.value = t;
        if (beamMats[i].uniforms.uOpacity) {
          beamMats[i].uniforms.uOpacity.value = 0.30 + 0.08 * Math.sin(t * 1.3 + i * 1.7);
        }
      }
      hub.material.opacity = 0.18 + 0.06 * Math.sin(t * 1.6);
      const arr = dgeo.attributes.position.array;
      for (let i = 0; i < dustCount; i++) {
        arr[i * 3 + 1] = -3 + ((dbase[i] + t * 0.42) % 14);
      }
      dgeo.attributes.position.needsUpdate = true;
      for (let i = 0; i < fogSprites.length; i++) {
        const s = fogSprites[i];
        s.position.y = s.userData.y0 + Math.sin(t * s.userData.sp + i) * 0.8;
      }
      camera.position.x = Math.sin(t * 0.10) * 1.3;
      camera.position.y = 0.9 + Math.sin(t * 0.13) * 0.14;
      camera.position.z = 10.7 + Math.cos(t * 0.08) * 0.5;
      camera.lookAt(0, 0.25, 0);
    };

    return { scene, camera, update };
  }

  /* ---------------- C 金徽星环 ---------------- */

  function buildOrrery() {
    const scene = new THREE.Scene();
    scene.background = new THREE.Color(0x030201);
    scene.fog = new THREE.FogExp2(0x030201, 0.012);
    const camera = new THREE.PerspectiveCamera(46, 1, 0.1, 200);
    camera.position.set(0, 1.8, 13.2);

    scene.add(new THREE.AmbientLight(0x6b5230, 0.75));
    const warm = new THREE.PointLight(0xffd9a0, 0.95, 80, 1.3);
    warm.position.set(5, 7, 10);
    scene.add(warm);
    const cool = new THREE.PointLight(0x3b6f9e, 0.45, 80, 1.6);
    cool.position.set(-8, -4, 7);
    scene.add(cool);

    const bigGlow = glow(0xe0aa45, 9.5, 0.20);
    bigGlow.position.set(0, 0, -4.0);
    scene.add(bigGlow);
    const coreGlow = glow(0xfff0c8, 3.2, 0.24);
    coreGlow.position.set(0, 0, -1.6);
    scene.add(coreGlow);

    // 缓慢旋转的金色光扇，给静态机刻环补上明显的运动
    const fanMat = new THREE.ShaderMaterial({
      uniforms: { uTime: { value: 0 } },
      transparent: true,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
      side: THREE.DoubleSide,
      vertexShader: `
        varying vec2 vUv;
        void main(){
          vUv=uv;
          gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);
        }
      `,
      fragmentShader: `
        uniform float uTime;
        varying vec2 vUv;
        void main(){
          vec2 q=vUv-.5;
          float r=length(q)*2.;
          float a=atan(q.y,q.x);
          float rays=pow(.5+.5*sin(a*4.+uTime*.55),18.);
          float fine=pow(.5+.5*sin(a*9.-uTime*.32+1.7),22.);
          float mask=smoothstep(.18,.26,r)*(1.-smoothstep(.62,.92,r));
          gl_FragColor=vec4(vec3(1.,.72,.30),(rays*.07+fine*.035)*mask);
        }
      `,
    });
    const fan = new THREE.Mesh(new THREE.PlaneGeometry(10, 10), fanMat);
    fan.position.z = -2.6;
    scene.add(fan);

    const defs = [
      { r: 2.05, tube: 0.035, color: 0xa87c2e, tiltX: 1.06, tiltZ: 0.28, baseY: 0.0, speed: 0.24, orb: 0.55 },
      { r: 2.50, tube: 0.028, color: 0x946a26, tiltX: -1.18, tiltZ: 0.72, baseY: 0.6, speed: -0.19, orb: -0.42 },
      { r: 2.95, tube: 0.022, color: 0xb58a38, tiltX: 0.38, tiltZ: 1.36, baseY: 1.1, speed: 0.13, orb: 0.31 },
    ];
    const rings = [];
    for (let d of defs) {
      const pivot = new THREE.Group();
      pivot.rotation.x = d.tiltX;
      pivot.rotation.z = d.tiltZ;
      scene.add(pivot);

      const mat = new THREE.MeshPhongMaterial({
        color: d.color, emissive: 0x120b02, specular: 0x6b5220,
        shininess: 42,
      });
      pivot.add(new THREE.Mesh(new THREE.TorusGeometry(d.r, d.tube, 10, 240), mat));

      const haloMat = new THREE.MeshBasicMaterial({
        color: 0xffd27a, transparent: true, opacity: 0.022,
        blending: THREE.AdditiveBlending, depthWrite: false, toneMapped: false,
      });
      pivot.add(new THREE.Mesh(new THREE.TorusGeometry(d.r, d.tube * 2.4, 8, 240), haloMat));

      const orbiters = [];
      for (let k = 0; k < 3; k++) {
        const s = new THREE.Mesh(
          new THREE.SphereGeometry(0.042, 12, 12),
          new THREE.MeshBasicMaterial({ color: 0xffe3a3 })
        );
        const sg = glow(0xffd27a, 0.32, 0.5);
        s.add(sg);
        pivot.add(s);
        orbiters.push({ mesh: s, phase: k / 3 * TAU + d.baseY, speed: d.orb * (1 + k * 0.12) });
      }
      rings.push({ pivot, d, orbiters });
    }

    const dustGroup = new THREE.Group();
    scene.add(dustGroup);
    const dustGroup2 = new THREE.Group();
    scene.add(dustGroup2);

    function makeDust(count, radiusMin, radiusMax, color, size, opacity) {
      const arr = new Float32Array(count * 3);
      for (let i = 0; i < count; i++) {
        const r = radiusMin + Math.random() * (radiusMax - radiusMin);
        const th = Math.random() * TAU;
        const ph = Math.acos(2 * Math.random() - 1);
        arr[i * 3] = Math.sin(ph) * Math.cos(th) * r;
        arr[i * 3 + 1] = Math.cos(ph) * r;
        arr[i * 3 + 2] = Math.sin(ph) * Math.sin(th) * r;
      }
      const geo = new THREE.BufferGeometry();
      geo.setAttribute('position', new THREE.BufferAttribute(arr, 3));
      return new THREE.Points(geo, new THREE.PointsMaterial({
        size, map: GLOW_TEX, color, transparent: true, opacity,
        blending: THREE.AdditiveBlending, depthWrite: false,
      }));
    }
    dustGroup.add(makeDust(420, 1.9, 4.6, 0xffd88a, 0.045, 0.7));
    dustGroup2.add(makeDust(260, 2.4, 5.2, 0xfff3d0, 0.035, 0.45));

    const update = (t) => {
      for (let i = 0; i < rings.length; i++) {
        const o = rings[i];
        o.pivot.rotation.y = o.d.baseY + t * o.d.speed;
        o.pivot.rotation.x = o.d.tiltX + Math.sin(t * 0.22 + i) * 0.06;
        for (let k = 0; k < o.orbiters.length; k++) {
          const ob = o.orbiters[k];
          const a = t * ob.speed + ob.phase;
          ob.mesh.position.set(Math.cos(a) * o.d.r, Math.sin(a) * o.d.r, 0);
        }
      }
      dustGroup.rotation.y = t * 0.055;
      dustGroup.rotation.z = t * 0.018;
      dustGroup2.rotation.y = -t * 0.042;
      dustGroup2.rotation.x = t * 0.015;
      fanMat.uniforms.uTime.value = t;
      bigGlow.material.opacity = 0.17 + 0.05 * Math.sin(t * 0.9);
      coreGlow.material.opacity = 0.20 + 0.05 * Math.sin(t * 1.4 + 1.2);
      const ca = Math.sin(t * 0.075) * 0.20;
      camera.position.set(Math.sin(ca) * 13.0, 1.8 + Math.sin(t * 0.11) * 0.16, Math.cos(ca) * 13.0);
      camera.lookAt(0, 0, 0);
    };

    return { scene, camera, update };
  }

  /* ---------------- D 遥感巡航 ---------------- */

  function buildTerrain() {
    const scene = new THREE.Scene();
    scene.background = new THREE.Color(0x000407);
    const camera = new THREE.PerspectiveCamera(52, 1, 0.1, 500);

    const geo = new THREE.PlaneGeometry(260, 260, 200, 200);
    geo.rotateX(-Math.PI / 2);

    const mat = new THREE.ShaderMaterial({
      uniforms: { uTime: { value: 0 }, uScan: { value: new THREE.Vector2(0, 0) } },
      side: THREE.DoubleSide,
      vertexShader: `
        uniform float uTime;
        varying float vH;
        varying vec3 vWorld;
        varying vec3 vN;
        ${NOISE}
        float fbm(vec2 p){
          float v=0., a=.5;
          for(int i=0;i<4;i++){ v+=a*vnoise(p); p=p*2.03+vec2(7.1,3.7); a*=.5; }
          return v;
        }
        float hAt(vec2 q){
          return fbm(q*.06)*21.0+fbm(q*.20+7.3)*4.5;
        }
        void main(){
          vec3 p=position;
          float h=hAt(p.xz);
          p.y+=h-11.5;
          vH=h;
          float e=.7;
          float h0=hAt(p.xz);
          float hx=hAt(p.xz+vec2(e,0.));
          float hz=hAt(p.xz+vec2(0.,e));
          vN=normalize(normalMatrix*normalize(vec3(h0-hx,e,h0-hz)));
          vec4 w=modelMatrix*vec4(p,1.);
          vWorld=w.xyz;
          gl_Position=projectionMatrix*viewMatrix*w;
        }
      `,
      fragmentShader: `
        uniform float uTime;
        uniform vec2 uScan;
        varying float vH;
        varying vec3 vWorld;
        varying vec3 vN;
        void main(){
          vec3 n=normalize(vN);
          if(n.y<0.) n=-n;
          float diff=clamp(dot(n,normalize(vec3(-.45,.82,.32))),0.,1.);
          float diff2=clamp(dot(n,normalize(vec3(.55,.34,-.62))),0.,1.);
          vec3 base=mix(vec3(.004,.024,.036),vec3(.016,.105,.105),smoothstep(-2.,9.,vH));
          base=mix(base,vec3(.155,.125,.055),smoothstep(10.,21.,vH)*.85);
          base+=vec3(.040,.170,.155)*pow(diff,1.2);
          base+=vec3(.12,.10,.055)*pow(diff,1.5)*.45;
          base+=vec3(.016,.055,.095)*diff2*.55;
          base+=vec3(.020,.105,.100)*pow(1.-n.y,1.7);
          base*=.54+.46*smoothstep(-3.,12.,vH);
          float halo=exp(-length(vWorld.xz-uScan)*.16);
          base+=vec3(.05,.34,.29)*halo*.42;
          float rr=length(vWorld.xz-uScan);
          float wave=sin(rr*1.25-uTime*2.0);
          float scanRing=pow(max(wave,0.),22.)*exp(-rr*.07);
          base+=vec3(.08,.58,.48)*scanRing*.36;
          float c=vH*1.15-uTime*.32;
          float w=fwidth(c)*1.1+.006;
          float line=1.-smoothstep(0.,w,abs(fract(c)-.5));
          vec3 lineCol=mix(vec3(.10,.66,.58),vec3(.92,.72,.32),smoothstep(11.,19.,vH));
          base+=lineCol*line*.36;
          float grid=1.-smoothstep(0.,fwidth(vWorld.x*.35)*1.2+.01,abs(fract(vWorld.x*.35)-.5));
          base+=vec3(.05,.28,.30)*grid*.045;
          float dist=length(vWorld-cameraPosition);
          float fog=1.-exp(-dist*.024);
          base=mix(base,vec3(.002,.010,.017),clamp(fog,0.,1.));
          gl_FragColor=vec4(base,1.);
        }
      `,
    });
    const terrain = new THREE.Mesh(geo, mat);
    scene.add(terrain);

    // 扫描光柱
    const beamMat = new THREE.ShaderMaterial({
      uniforms: { uTime: { value: 0 } },
      transparent: true,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
      side: THREE.DoubleSide,
      vertexShader: `
        varying vec2 vUv;
        void main(){
          vUv=uv;
          gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);
        }
      `,
      fragmentShader: `
        uniform float uTime;
        varying vec2 vUv;
        ${NOISE}
        void main(){
          float edge=1.-abs(vUv.x-.5)*2.;
          edge=pow(max(edge,0.),2.0);
          float n=vnoise(vec2(vUv.x*8.+uTime*.3,vUv.y*6.-uTime*.5));
          float a=edge*(.13+.08*n)*smoothstep(0.,.10,vUv.y)*(1.-smoothstep(.42,1.,vUv.y));
          gl_FragColor=vec4(vec3(.18,.95,.78),a);
        }
      `,
    });
    const beam = new THREE.Mesh(new THREE.CylinderGeometry(0.06, 1.15, 30, 28, 1, true), beamMat);
    beam.position.set(0, 15, 0);
    scene.add(beam);
    const beamGlow = glow(0x45e0c0, 4.6, 0.24);
    scene.add(beamGlow);

    // 卫星
    const sat = glow(0xfff2c0, 1.4, 0.9);
    scene.add(sat);
    const satTrail = new THREE.Line(
      lineGeo(circlePoints(70, 120).map(p => new V3(p.x, 0, p.y))),
      new THREE.LineBasicMaterial({ color: 0x3a7f9e, transparent: true, opacity: 0.18, blending: THREE.AdditiveBlending, depthWrite: false })
    );
    satTrail.position.y = 24;
    scene.add(satTrail);

    for (let i = 0; i < 3; i++) {
      const s = glow(0x45e0c0, 30 + i * 8, 0.05);
      s.position.set(0, 6 + i * 4, -30);
      scene.add(s);
    }

    addStars(scene, 900, 190, 1.0, 0x9bc4ff, 0.75);

    const update = (t) => {
      const a = t * 0.055 + 1.2;
      const cx = Math.cos(a) * 31;
      const cz = Math.sin(a) * 31;
      camera.position.set(cx, 13.8, cz);
      const la = a + 0.72;
      const lx = Math.cos(la) * 31;
      const lz = Math.sin(la) * 31;
      camera.lookAt(lx, 4.6, lz);
      mat.uniforms.uTime.value = t;
      mat.uniforms.uScan.value.set(lx, lz);
      beamMat.uniforms.uTime.value = t;
      beam.position.set(lx, 15, lz);
      beamGlow.position.set(lx, 3.0, lz);
      beamGlow.material.opacity = 0.20 + 0.06 * Math.sin(t * 2.2);
      const sa = t * 0.16;
      sat.position.set(Math.cos(sa) * 60, 24 + Math.sin(sa * 2.2) * 2.5, Math.sin(sa) * 60);
      satTrail.rotation.y = -sa;
    };

    return { scene, camera, update };
  }

  /* ---------------- E 天网脉冲 ---------------- */

  function buildGlobe() {
    const scene = new THREE.Scene();
    scene.background = new THREE.Color(0x000208);
    const camera = new THREE.PerspectiveCamera(45, 1, 0.1, 260);
    camera.position.set(0, 1.0, 8.8);

    const globe = new THREE.Group();
    scene.add(globe);

    const surfaceMat = new THREE.ShaderMaterial({
      vertexShader: `
        varying vec3 vN;
        varying vec3 vW;
        varying vec2 vUv;
        void main(){
          vUv=uv;
          vN=normalize(normalMatrix*normal);
          vec4 w=modelMatrix*vec4(position,1.);
          vW=w.xyz;
          gl_Position=projectionMatrix*viewMatrix*w;
        }
      `,
      fragmentShader: `
        varying vec3 vN;
        varying vec3 vW;
        varying vec2 vUv;
        ${NOISE}
        float fbm(vec2 p){
          float v=0., a=.5;
          for(int i=0;i<4;i++){ v+=a*vnoise(p); p=p*2.03+vec2(5.2,1.3); a*=.5; }
          return v;
        }
        void main(){
          vec3 N=normalize(vN);
          vec3 V=normalize(cameraPosition-vW);
          vec3 L=normalize(vec3(-.45,.55,.72));
          float diff=.34+.66*max(dot(N,L),0.);
          float land=smoothstep(.50,.58,fbm(vUv*vec2(22.,11.)+3.7));
          vec3 ocean=vec3(.004,.022,.062);
          vec3 terrain=vec3(.018,.105,.115);
          vec3 col=mix(ocean,terrain,land*.75)*diff;
          float rim=pow(1.-max(dot(N,V),0.),3.);
          col+=vec3(.05,.30,.58)*rim*.9;
          gl_FragColor=vec4(col,1.);
        }
      `,
    });
    globe.add(new THREE.Mesh(new THREE.SphereGeometry(2.15, 96, 64), surfaceMat));

    // 经纬网
    const gp = [];
    const R = 2.205;
    for (let lon = 0; lon < 360; lon += 20) {
      const a = lon * Math.PI / 180;
      for (let lat = -88; lat < 88; lat += 4) {
        const b1 = lat * Math.PI / 180;
        const b2 = (lat + 4) * Math.PI / 180;
        gp.push(
          new V3(Math.cos(b1) * Math.cos(a) * R, Math.sin(b1) * R, Math.cos(b1) * Math.sin(a) * R),
          new V3(Math.cos(b2) * Math.cos(a) * R, Math.sin(b2) * R, Math.cos(b2) * Math.sin(a) * R)
        );
      }
    }
    for (let lat = -80; lat <= 80; lat += 20) {
      const b = lat * Math.PI / 180;
      const rr = Math.cos(b) * R;
      const y = Math.sin(b) * R;
      for (let lon = 0; lon < 360; lon += 5) {
        const a1 = lon * Math.PI / 180;
        const a2 = (lon + 5) * Math.PI / 180;
        gp.push(
          new V3(Math.cos(a1) * rr, y, Math.sin(a1) * rr),
          new V3(Math.cos(a2) * rr, y, Math.sin(a2) * rr)
        );
      }
    }
    const gratGeo = new THREE.BufferGeometry().setFromPoints(gp);
    globe.add(new THREE.LineSegments(gratGeo, new THREE.LineBasicMaterial({
      color: 0x3f8fd8, transparent: true, opacity: 0.34,
      blending: THREE.AdditiveBlending, depthWrite: false,
    })));

    // 点阵地表，让球面有可辨认的细节
    const dp = [];
    for (let lat = -84; lat <= 84; lat += 5) {
      const b = lat * Math.PI / 180;
      const rr = Math.cos(b) * 2.165;
      const y = Math.sin(b) * 2.165;
      for (let lon = 0; lon < 360; lon += 5) {
        const a = lon * Math.PI / 180;
        dp.push(Math.cos(a) * rr, y, Math.sin(a) * rr);
      }
    }
    const dotGeo = new THREE.BufferGeometry();
    dotGeo.setAttribute('position', new THREE.BufferAttribute(new Float32Array(dp), 3));
    globe.add(new THREE.Points(dotGeo, new THREE.PointsMaterial({
      size: 0.017, color: 0x5fa8ff, map: GLOW_TEX, transparent: true,
      opacity: 0.40, blending: THREE.AdditiveBlending, depthWrite: false,
      fog: false, toneMapped: false,
    })));

    // 大气层：软光晕，避免几何球体留下硬边
    const atm = glow(0x2f7dff, 7.4, 0.30);
    atm.position.set(0, 0, -3.6);
    scene.add(atm);

    // 态势节点
    for (let i = 0; i < 28; i++) {
      const th = Math.random() * TAU;
      const ph = Math.acos(2 * Math.random() - 1);
      const p = new V3(
        Math.sin(ph) * Math.cos(th) * 2.23,
        Math.cos(ph) * 2.23,
        Math.sin(ph) * Math.sin(th) * 2.23
      );
      const gold = Math.random() < 0.35;
      const s = glow(gold ? 0xffd27a : 0x9fd8ff, 0.16 + Math.random() * 0.10, 0.62);
      s.position.copy(p);
      globe.add(s);
      const core = new THREE.Mesh(
        new THREE.SphereGeometry(0.022, 8, 8),
        new THREE.MeshBasicMaterial({ color: gold ? 0xffe6b0 : 0xd8efff })
      );
      core.position.copy(p);
      globe.add(core);
    }

    // 数据弧线与脉冲
    const arcs = [];
    function randomSurface() {
      const th = Math.random() * TAU;
      const ph = Math.acos(2 * Math.random() - 1);
      return new V3(Math.sin(ph) * Math.cos(th), Math.cos(ph), Math.sin(ph) * Math.sin(th));
    }
    for (let i = 0; i < 11; i++) {
      let a = randomSurface(), b = randomSurface();
      for (let k = 0; k < 10 && a.dot(b) > 0.1; k++) b = randomSurface();
      const pa = a.clone().multiplyScalar(2.17);
      const pb = b.clone().multiplyScalar(2.17);
      const mid = a.clone().add(b).normalize().multiplyScalar(2.17 + 0.65 + Math.random() * 0.75);
      const curve = new THREE.QuadraticBezierCurve3(pa, mid, pb);
      const color = i % 2 ? 0xffd27a : 0x6fd8ff;
      globe.add(new THREE.Mesh(
        new THREE.TubeGeometry(curve, 72, 0.008, 6, false),
        new THREE.MeshBasicMaterial({
          color, transparent: true, opacity: 0.72,
          blending: THREE.AdditiveBlending, depthWrite: false, toneMapped: false,
        })
      ));
      const pulse = glow(color, 0.34, 0.8);
      globe.add(pulse);
      arcs.push({ curve, pulse, offset: Math.random() });
    }

    // 扫描环
    const scan = new THREE.Mesh(
      new THREE.TorusGeometry(2.30, 0.007, 6, 220),
      new THREE.MeshBasicMaterial({
        color: 0x6fe0ff, transparent: true, opacity: 0.38,
        blending: THREE.AdditiveBlending, depthWrite: false,
      })
    );
    globe.add(scan);

    // 外轨道与卫星
    const orbit = new THREE.Group();
    orbit.rotation.x = 1.12;
    orbit.rotation.z = 0.30;
    scene.add(orbit);
    orbit.add(new THREE.Mesh(
      new THREE.TorusGeometry(2.92, 0.010, 6, 220),
      new THREE.MeshBasicMaterial({
        color: 0xd8b45e, transparent: true, opacity: 0.46,
        blending: THREE.AdditiveBlending, depthWrite: false, toneMapped: false,
      })
    ));
    const sat = new THREE.Mesh(
      new THREE.SphereGeometry(0.06, 12, 12),
      new THREE.MeshBasicMaterial({ color: 0xfff0c0 })
    );
    const satGlow = glow(0xffd27a, 0.72, 0.7);
    sat.add(satGlow);
    orbit.add(sat);

    addStars(scene, 420, 130, 0.65, 0x9db8ff, 0.55);
    const blueGlow = glow(0x2f6dff, 14, 0.30);
    blueGlow.position.set(0, 0, -6);
    scene.add(blueGlow);

    const update = (t) => {
      globe.rotation.y = t * 0.14;
      for (let i = 0; i < arcs.length; i++) {
        const arc = arcs[i];
        const u = (t * 0.12 + arc.offset) % 1;
        arc.pulse.position.copy(arc.curve.getPoint(u));
        arc.pulse.material.opacity = 0.65 + 0.35 * Math.sin(t * 3.4 + arc.offset * 9);
      }
      scan.rotation.x = 1.15 + Math.sin(t * 0.23) * 0.5;
      scan.rotation.y = t * 0.32;
      orbit.rotation.y = t * 0.26;
      const sa = t * 0.55;
      sat.position.set(Math.cos(sa) * 2.92, Math.sin(sa) * 2.92, 0);
      const ca = Math.sin(t * 0.08) * 0.22;
      camera.position.set(Math.sin(ca) * 9.4, 1.0 + Math.sin(t * 0.10) * 0.18, Math.cos(ca) * 9.4);
      camera.lookAt(0, 0, 0);
    };

    return { scene, camera, update };
  }

  /* ---------------- 06 卫星过境·目标锁定 ---------------- */

  function buildTransit() {
    const scene = new THREE.Scene();
    scene.background = new THREE.Color(0x000308);
    const camera = new THREE.PerspectiveCamera(48, 1, 0.1, 400);
    camera.position.set(0, 2.2, 12.5);
    camera.lookAt(0, -0.5, -1);

    const earthCenter = new V3(0, -24, -8);
    const earthR = 20;

    const texLoader = new THREE.TextureLoader();
    const dayTex = texLoader.load('assets/earth/earth_atmos_2048.jpg');
    const nightTex = texLoader.load('assets/earth/earth_lights_2048.png');
    const cloudTex = texLoader.load('assets/earth/earth_clouds_1024.png');
    const specTex = texLoader.load('assets/earth/earth_specular_2048.jpg');
    [dayTex, nightTex, specTex].forEach((tex) => {
      tex.anisotropy = renderer.capabilities.getMaxAnisotropy();
    });
    cloudTex.anisotropy = renderer.capabilities.getMaxAnisotropy();

    const earthMat = new THREE.ShaderMaterial({
      uniforms: {
        uTime: { value: 0 },
        uSun: { value: new V3(-0.82, 0.20, 0.52).normalize() },
        uDay: { value: dayTex },
        uNight: { value: nightTex },
        uSpec: { value: specTex },
      },
      vertexShader: `
        varying vec2 vUv;
        varying vec3 vN;
        varying vec3 vW;
        void main(){
          vUv=uv;
          vN=normalize(mat3(modelMatrix)*normal);
          vec4 w=modelMatrix*vec4(position,1.);
          vW=w.xyz;
          gl_Position=projectionMatrix*viewMatrix*w;
        }
      `,
      fragmentShader: `
        uniform float uTime;
        uniform vec3 uSun;
        uniform sampler2D uDay;
        uniform sampler2D uNight;
        uniform sampler2D uSpec;
        varying vec2 vUv;
        varying vec3 vN;
        varying vec3 vW;
        void main(){
          vec2 uv=vUv;
          vec3 N=normalize(vN);
          vec3 dayC=pow(texture2D(uDay,uv).rgb,vec3(2.2));
          vec3 nightC=pow(texture2D(uNight,uv).rgb,vec3(2.2));
          float ocean=texture2D(uSpec,uv).r;
          float diff=clamp(dot(N,uSun),-1.,1.);
          float day=smoothstep(-.12,.42,diff);
          float night=1.-smoothstep(-.22,.30,diff);

          vec3 col=dayC*(.06+.94*max(diff,0.));
          col+=nightC*night*2.35;
          float term=smoothstep(-.08,.10,diff)*(1.-smoothstep(.10,.34,diff));
          col+=vec3(.55,.20,.06)*term*.10;

          vec3 V=normalize(cameraPosition-vW);
          vec3 H=normalize(uSun+V);
          float glint=pow(max(dot(N,H),0.),52.)*ocean*day;
          col+=vec3(.58,.74,1.0)*glint*.62;

          float fres=pow(1.-max(dot(N,V),0.),3.0);
          col+=vec3(.04,.22,.48)*fres*(.40+.60*max(diff,0.));
          gl_FragColor=vec4(col,1.);
        }
      `,
    });
    const earth = new THREE.Mesh(new THREE.SphereGeometry(earthR, 160, 112), earthMat);
    earth.position.copy(earthCenter);
    earth.rotation.x = 1.18;
    earth.rotation.y = 0.35;
    scene.add(earth);

    // 云层独立球壳，比地表略快
    const cloudMat = new THREE.ShaderMaterial({
      uniforms: {
        uTime: { value: 0 },
        uSun: { value: new V3(-0.82, 0.20, 0.52).normalize() },
        uClouds: { value: cloudTex },
      },
      transparent: true,
      depthWrite: false,
      blending: THREE.NormalBlending,
      side: THREE.FrontSide,
      vertexShader: `
        varying vec2 vUv;
        varying vec3 vN;
        varying vec3 vW;
        void main(){
          vUv=uv;
          vN=normalize(mat3(modelMatrix)*normal);
          vec4 w=modelMatrix*vec4(position,1.);
          vW=w.xyz;
          gl_Position=projectionMatrix*viewMatrix*w;
        }
      `,
      fragmentShader: `
        uniform sampler2D uClouds;
        uniform vec3 uSun;
        varying vec2 vUv;
        varying vec3 vN;
        varying vec3 vW;
        void main(){
          float a=smoothstep(.08,.62,texture2D(uClouds,vUv).a)*.48;
          float diff=dot(normalize(vN),uSun);
          float lit=smoothstep(-.25,.35,diff);
          vec3 col=mix(vec3(.025,.050,.095),vec3(.92,.96,1.0),lit);
          gl_FragColor=vec4(col,a*(.15+.85*lit)*.78);
        }
      `,
    });
    const clouds = new THREE.Mesh(new THREE.SphereGeometry(earthR + 0.055, 128, 80), cloudMat);
    clouds.position.copy(earthCenter);
    clouds.rotation.x = 1.18;
    clouds.rotation.y = 0.35;
    clouds.renderOrder = 1;
    scene.add(clouds);

    const atmoMat = new THREE.ShaderMaterial({
      uniforms: {
        uSun: { value: new V3(-0.82, 0.20, 0.52).normalize() },
      },
      transparent: true,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
      side: THREE.BackSide,
      vertexShader: `
        varying vec3 vN;
        varying vec3 vW;
        void main(){
          vN=normalize(mat3(modelMatrix)*normal);
          vec4 w=modelMatrix*vec4(position,1.);
          vW=w.xyz;
          gl_Position=projectionMatrix*viewMatrix*w;
        }
      `,
      fragmentShader: `
        uniform vec3 uSun;
        varying vec3 vN;
        varying vec3 vW;
        void main(){
          vec3 N=normalize(vN);
          vec3 V=normalize(cameraPosition-vW);
          float rim=pow(1.-abs(dot(N,V)),2.8);
          float side=clamp(dot(N,uSun)*.5+.5,0.,1.);
          vec3 col=mix(vec3(.03,.12,.30),vec3(.10,.40,.82),side);
          gl_FragColor=vec4(col,rim*(.28+.46*side));
        }
      `,
    });
    const atmo = new THREE.Mesh(new THREE.SphereGeometry(earthR + 0.78, 96, 64), atmoMat);
    atmo.position.copy(earthCenter);
    scene.add(atmo);

    // 目标点：贴在地球可见弧面上
    const target = earthCenter.clone().add(new V3(0.24, 0.93, 0.28).normalize().multiplyScalar(earthR));
    target.y += 0.05;

    // 卫星轨道
    const satPath = (u) => {
      const a = u * TAU;
      return new V3(Math.cos(a) * 7.4, 4.0 + Math.sin(a) * 1.1, -5.5 + Math.sin(a) * 2.4);
    };
    const satCurvePts = [];
    for (let i = 0; i <= 160; i++) satCurvePts.push(satPath(i / 160));
    scene.add(new THREE.LineLoop(
      lineGeo(satCurvePts),
      new THREE.LineBasicMaterial({
        color: 0x2c6f92, transparent: true, opacity: 0.22,
        blending: THREE.AdditiveBlending, depthWrite: false,
      })
    ));

    const sat = new THREE.Group();
    scene.add(sat);
    const satModel = new THREE.Group();
    sat.add(satModel);

    const makeFallbackSat = () => {
      const body = new THREE.Mesh(
        new THREE.BoxGeometry(0.34, 0.24, 0.72),
        new THREE.MeshPhongMaterial({ color: 0xb8c1cc, shininess: 90, specular: 0x6a7788 })
      );
      satModel.add(body);
      for (let k = 0; k < 2; k++) {
        const panel = new THREE.Mesh(
          new THREE.BoxGeometry(1.5, 0.025, 0.55),
          new THREE.MeshPhongMaterial({ color: 0x123c68, emissive: 0x031226, shininess: 120 })
        );
        panel.position.x = (k ? 1 : -1) * 1.02;
        satModel.add(panel);
      }
    };

    if (THREE.GLTFLoader) {
      const gltfLoader = new THREE.GLTFLoader();
      if (THREE.DRACOLoader) {
        const dracoLoader = new THREE.DRACOLoader();
        dracoLoader.setDecoderPath('vendor/draco/');
        gltfLoader.setDRACOLoader(dracoLoader);
      }
      gltfLoader.load('assets/satellite/landsat8.glb', (gltf) => {
        const root = gltf.scene;
        const box = new THREE.Box3().setFromObject(root);
        const size = box.getSize(new V3());
        const center = box.getCenter(new V3());
        const maxDim = Math.max(size.x, size.y, size.z) || 1;
        const s = 3.15 / maxDim;
        root.scale.setScalar(s);
        root.position.copy(center).multiplyScalar(-s);
        root.traverse((obj) => {
          if (!obj.isMesh) return;
          obj.frustumCulled = false;
          const mats = Array.isArray(obj.material) ? obj.material : [obj.material];
          mats.forEach((m) => {
            if (!m) return;
            if (m.isMeshStandardMaterial) {
              m.metalness = Math.min(m.metalness, 0.42);
              m.roughness = Math.max(m.roughness, 0.34);
            }
            if (m.name && /solarpanel/i.test(m.name)) {
              if (m.color) m.color.setHex(0x0b203c);
              if (m.emissive) m.emissive.setHex(0x01050c);
              m.roughness = 0.38;
              m.metalness = 0.38;
            }
            m.side = THREE.FrontSide;
            m.needsUpdate = true;
          });
        });
        satModel.add(root);
      }, undefined, (err) => {
        console.warn('Landsat 8 GLB failed to load, using fallback satellite.', err);
        makeFallbackSat();
      });
    } else {
      makeFallbackSat();
    }
    sat.add(glow(0x8fd8ff, 0.30, 0.32));
    scene.add(sat);

    scene.add(new THREE.AmbientLight(0x3b4a5c, 1.0));
    const hemi = new THREE.HemisphereLight(0x9fc8ff, 0x08111c, 1.0);
    scene.add(hemi);
    const key = new THREE.DirectionalLight(0xffffff, 1.35);
    key.position.set(4, 6, 5);
    scene.add(key);
    const fill = new THREE.DirectionalLight(0x3f78ff, 0.7);
    fill.position.set(-5, -2, 3);
    scene.add(fill);

    // 扫描锥：卫星窄端，到地面变宽
    const beamGeo = new THREE.CylinderGeometry(3.25, 0.05, 1, 40, 1, true);
    beamGeo.translate(0, 0.5, 0);
    const beamMat = new THREE.ShaderMaterial({
      uniforms: { uTime: { value: 0 } },
      transparent: true,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
      side: THREE.DoubleSide,
      vertexShader: `
        varying vec2 vUv;
        varying vec3 vN;
        varying vec3 vW;
        void main(){
          vUv=uv;
          vN=normalize(mat3(modelMatrix)*normal);
          vec4 w=modelMatrix*vec4(position,1.);
          vW=w.xyz;
          gl_Position=projectionMatrix*viewMatrix*w;
        }
      `,
      fragmentShader: `
        uniform float uTime;
        varying vec2 vUv;
        varying vec3 vN;
        varying vec3 vW;
        ${NOISE}
        void main(){
          float along=vUv.y;
          float fade=pow(1.-along,1.4)*smoothstep(0.,.06,along);
          vec3 V=normalize(cameraPosition-vW);
          float fres=pow(1.-abs(dot(normalize(vN),V)),1.6);
          float n=vnoise(vec2(vUv.x*8.+uTime*.25,along*7.-uTime*.5));
          float a=(.012+.100*fres)*fade*(.55+.45*n);
          gl_FragColor=vec4(vec3(.10,.55,.86),a);
        }
      `,
    });
    const beam = new THREE.Mesh(beamGeo, beamMat);
    scene.add(beam);

    const coreGeo2 = new THREE.CylinderGeometry(0.10, 0.008, 1, 20, 1, true);
    coreGeo2.translate(0, 0.5, 0);
    const coreBeam = new THREE.Mesh(coreGeo2, new THREE.MeshBasicMaterial({
      color: 0x9fe8ff, transparent: true, opacity: 0.035,
      blending: THREE.AdditiveBlending, depthWrite: false, side: THREE.DoubleSide, toneMapped: false,
    }));
    scene.add(coreBeam);

    // 锁定框
    const reticle = new THREE.Group();
    reticle.position.copy(target);
    scene.add(reticle);
    const spin = new THREE.Group();
    reticle.add(spin);

    const S = 1.55, L = 0.48;
    const bracketPts = [];
    const seg = (x1, y1, x2, y2) => {
      bracketPts.push(new V3(x1, y1, 0), new V3(x2, y2, 0));
    };
    for (let sx = -1; sx <= 1; sx += 2) {
      for (let sy = -1; sy <= 1; sy += 2) {
        seg(sx * S, sy * S, sx * (S - L), sy * S);
        seg(sx * S, sy * S, sx * S, sy * (S - L));
      }
    }
    seg(-0.24, 0, 0.24, 0);
    seg(0, -0.24, 0, 0.24);
    spin.add(new THREE.LineSegments(lineGeo(bracketPts), new THREE.LineBasicMaterial({
      color: 0x9fe8ff, transparent: true, opacity: 0.95,
      blending: THREE.AdditiveBlending, depthWrite: false, toneMapped: false,
    })));
    const lockRing = new THREE.Mesh(
      new THREE.RingGeometry(0.72, 0.735, 64),
      new THREE.MeshBasicMaterial({
        color: 0x7fe0ff, transparent: true, opacity: 0.42,
        blending: THREE.AdditiveBlending, side: THREE.DoubleSide, depthWrite: false, toneMapped: false,
      })
    );
    spin.add(lockRing);
    const pulseRing = new THREE.Mesh(
      new THREE.RingGeometry(0.80, 0.815, 64),
      new THREE.MeshBasicMaterial({
        color: 0xffd27a, transparent: true, opacity: 0.42,
        blending: THREE.AdditiveBlending, side: THREE.DoubleSide, depthWrite: false, toneMapped: false,
      })
    );
    reticle.add(pulseRing);
    reticle.add(glow(0x9fe8ff, 0.55, 0.7));

    addStars(scene, 560, 150, 0.7, 0x9db8ff, 0.55);
    const horizon = glow(0x1e6f96, 30, 0.16);
    horizon.position.set(-10, -2.5, -26);
    scene.add(horizon);

    const YUP = new V3(0, 1, 0);
    const dir = new V3();
    const quat = new THREE.Quaternion();
    const satPos = new V3();

    const update = (t) => {
      satPos.copy(satPath(t * 0.105 + 1.6));
      sat.position.copy(satPos);
      sat.lookAt(target);
      satModel.rotation.set(-0.10, Math.PI - 0.32, 0.50 + Math.sin(t * 0.35) * 0.06);
      dir.subVectors(target, satPos);
      const len = dir.length();
      dir.normalize();
      quat.setFromUnitVectors(YUP, dir);
      beam.position.copy(satPos);
      beam.quaternion.copy(quat);
      beam.scale.set(1, len, 1);
      coreBeam.position.copy(satPos);
      coreBeam.quaternion.copy(quat);
      coreBeam.scale.set(1, len, 1);
      beamMat.uniforms.uTime.value = t;
      reticle.quaternion.copy(camera.quaternion);
      spin.rotation.z = -0.16 * t;
      const p = (t * 0.65) % 1;
      pulseRing.scale.setScalar(1 + p * 1.9);
      pulseRing.material.opacity = (1 - p) * 0.42;
      earthMat.uniforms.uTime.value = t;
      cloudMat.uniforms.uTime.value = t;
      earth.rotation.y = 0.35 + t * 0.006;
      clouds.rotation.y = 0.35 + t * 0.009;
      camera.position.x = Math.sin(t * 0.05) * 0.35;
      camera.position.y = 2.2 + Math.sin(t * 0.08) * 0.08;
      camera.lookAt(0, -0.5, -1);
    };

    return { scene, camera, update };
  }

  /* ---------------- 07 雷达警情·城市扫描 ---------------- */

  function buildRadarCity() {
    const scene = new THREE.Scene();
    scene.background = new THREE.Color(0x000206);
    scene.fog = new THREE.FogExp2(0x000206, 0.010);
    const camera = new THREE.PerspectiveCamera(42, 1, 0.1, 300);
    camera.position.set(0, 11.5, 25);
    camera.lookAt(0, 0.5, -10);

    // 地面与中央走廊
    const ground = new THREE.Mesh(
      new THREE.PlaneGeometry(220, 220),
      new THREE.MeshBasicMaterial({ color: 0x010308 })
    );
    ground.rotation.x = -Math.PI / 2;
    ground.position.y = -2.04;
    scene.add(ground);

    const roadPts = [];
    for (let z = 16; z > -58; z -= 4) {
      roadPts.push(new V3(0, -1.92, z), new V3(0, -1.92, z - 1.8));
    }
    roadPts.push(new V3(-3.2, -1.93, 16), new V3(-3.2, -1.93, -58));
    roadPts.push(new V3(3.2, -1.93, 16), new V3(3.2, -1.93, -58));
    const road = new THREE.LineSegments(lineGeo(roadPts), new THREE.LineBasicMaterial({
      color: 0x2f6b70, transparent: true, opacity: 0.30,
      blending: THREE.AdditiveBlending, depthWrite: false, toneMapped: false,
    }));
    scene.add(road);

    // 地面雷达
    const radarMat = new THREE.ShaderMaterial({
      uniforms: { uTime: { value: 0 } },
      transparent: true,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
      side: THREE.DoubleSide,
      vertexShader: `
        varying vec2 vUv;
        void main(){
          vUv=uv;
          gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);
        }
      `,
      fragmentShader: `
        uniform float uTime;
        varying vec2 vUv;
        void main(){
          vec2 q=(vUv-.5)*74.;
          float r=length(q);
          float a=atan(q.y,q.x);
          float gx=1.-smoothstep(0.,.055,abs(fract(q.x/4.)-.5));
          float gy=1.-smoothstep(0.,.055,abs(fract(q.y/4.)-.5));
          float grid=max(gx,gy)*exp(-r*.05);
          float rings=pow(.5+.5*sin(r*.85),20.)*exp(-r*.055);
          float sweep=mod(a-uTime*.55,6.28318);
          float beam=exp(-sweep*1.9)*smoothstep(0.,.03,sweep)*exp(-r*.045);
          float pulse=pow(max(sin(r*.42-uTime*1.35),0.),14.)*exp(-r*.07);
          float edge=1.-smoothstep(25.,36.,r);
          vec3 col=vec3(.04,.32,.36)*(grid*.16+rings*.38+beam*.62+pulse*.28);
          gl_FragColor=vec4(col, edge*.72);
        }
      `,
    });
    const radar = new THREE.Mesh(new THREE.PlaneGeometry(74, 74), radarMat);
    radar.rotation.x = -Math.PI / 2;
    radar.position.set(0, -1.97, -16);
    scene.add(radar);

    // 实体雷达扫掠：扇形 + 前沿亮线
    const sweepGroup = new THREE.Group();
    sweepGroup.position.set(0, -1.90, -16);
    scene.add(sweepGroup);
    const wedge = new THREE.Mesh(
      new THREE.RingGeometry(0.2, 24, 64, 1, 0, 0.60),
      new THREE.MeshBasicMaterial({
        color: 0x4fd8d0, transparent: true, opacity: 0.075,
        blending: THREE.AdditiveBlending, side: THREE.DoubleSide,
        depthWrite: false, toneMapped: false,
      })
    );
    wedge.rotation.x = -Math.PI / 2;
    sweepGroup.add(wedge);
    const sweepLine = new THREE.Line(
      lineGeo([new V3(0, 0.01, 0), new V3(24, 0.01, 0)]),
      new THREE.LineBasicMaterial({
        color: 0x9ff8ee, transparent: true, opacity: 0.55,
        blending: THREE.AdditiveBlending, depthWrite: false, toneMapped: false,
      })
    );
    sweepGroup.add(sweepLine);

    // 城市：深色体块 + 青色轮廓 + 窗点
    const city = new THREE.Group();
    scene.add(city);
    let seed = 20261122;
    const rnd = () => {
      seed = (seed * 1664525 + 1013904223) >>> 0;
      return seed / 4294967296;
    };
    const winPos = [];
    const winCol = [];
    const warm = new THREE.Color(0xffc978);
    const cold = new THREE.Color(0x7fdcff);

    for (let i = 0; i < 64; i++) {
      const side = i % 2 === 0 ? 1 : -1;
      const col = Math.floor(i / 2) % 4;
      const row = Math.floor(i / 8);
      const x = side * (6.2 + col * 4.6 + rnd() * 1.4);
      const z = -15 - row * 4.6 - rnd() * 1.8;
      const w = 1.6 + rnd() * 2.2;
      const d = 1.4 + rnd() * 1.8;
      const h = 2.0 + rnd() * 9.5;

      const box = new THREE.Mesh(
        new THREE.BoxGeometry(w, h, d),
        new THREE.MeshBasicMaterial({ color: 0x01060b })
      );
      box.position.set(x, -2 + h / 2, z);
      city.add(box);

      const edges = new THREE.LineSegments(
        new THREE.EdgesGeometry(box.geometry),
        new THREE.LineBasicMaterial({
          color: 0x1b536a, transparent: true, opacity: 0.22,
          blending: THREE.AdditiveBlending, depthWrite: false,
        })
      );
      edges.position.copy(box.position);
      city.add(edges);

      // 面向中央走廊的竖向灯带 + 临街灯带
      const stripMat = new THREE.MeshBasicMaterial({
        color: side > 0 ? 0xffb46a : 0x7fdcff,
        transparent: true, opacity: 0.28,
        blending: THREE.AdditiveBlending, depthWrite: false, toneMapped: false,
      });
      const stripH = h * (0.22 + rnd() * 0.25);
      const strip = new THREE.Mesh(new THREE.BoxGeometry(0.04, stripH, 0.04), stripMat);
      strip.position.set(x - side * (w / 2 + 0.03), -2 + stripH / 2 + 0.8, z);
      city.add(strip);

      const bandMat = new THREE.MeshBasicMaterial({
        color: 0xffb46a, transparent: true, opacity: 0.26,
        blending: THREE.AdditiveBlending, depthWrite: false, toneMapped: false,
      });
      for (let f = 1; f <= 3; f++) {
        const band = new THREE.Mesh(new THREE.BoxGeometry(w * 0.82, 0.022, 0.022), bandMat);
        band.position.set(x, -2 + h * f / 4, z + d / 2 + 0.035);
        city.add(band);
      }

      const nWin = 10 + Math.floor(rnd() * 13);
      for (let k = 0; k < nWin; k++) {
        const wy = -2 + 0.8 + rnd() * (h - 1.4);
        let wx, wz;
        const face = rnd();
        if (face < 0.55) {
          wx = x + (rnd() - 0.5) * (w - 0.4);
          wz = z + d / 2 + 0.03;
        } else if (face < 0.78) {
          wx = x - w / 2 - 0.03;
          wz = z + (rnd() - 0.5) * (d - 0.4);
        } else {
          wx = x + w / 2 + 0.03;
          wz = z + (rnd() - 0.5) * (d - 0.4);
        }
        winPos.push(wx, wy, wz);
        const c = rnd() > 0.38 ? warm : cold;
        const dim = 0.45 + rnd() * 0.55;
        winCol.push(c.r * dim, c.g * dim, c.b * dim);
      }

      if (h > 8.0 && rnd() > 0.5) {
        const beacon = glow(0xff3830, 0.42, 0.8);
        beacon.position.set(x, -2 + h + 0.25, z);
        city.add(beacon);
      }
    }

    const winGeo = new THREE.BufferGeometry();
    winGeo.setAttribute('position', new THREE.Float32BufferAttribute(winPos, 3));
    winGeo.setAttribute('color', new THREE.Float32BufferAttribute(winCol, 3));
    const wins = new THREE.Points(winGeo, new THREE.PointsMaterial({
      size: 0.40, map: GLOW_TEX, transparent: true, opacity: 0.92,
      vertexColors: true, blending: THREE.AdditiveBlending, depthWrite: false,
      sizeAttenuation: true, fog: true, toneMapped: false,
    }));
    city.add(wins);

    // 警情热点：红橙光柱 + 地面脉冲环
    const hotspots = [];
    const spots = [
      { x: 4.6, z: -16.5, ph: 0.0 },
      { x: -4.8, z: -23.0, ph: 0.7 },
      { x: 3.8, z: -30.5, ph: 1.4 },
      { x: -3.6, z: -38.0, ph: 2.1 },
    ];
    for (const sp of spots) {
      const ringMat = new THREE.MeshBasicMaterial({
        color: 0xff5a3c, transparent: true, opacity: 0.78,
        blending: THREE.AdditiveBlending, side: THREE.DoubleSide,
        depthWrite: false, toneMapped: false,
      });
      const ring = new THREE.Mesh(new THREE.RingGeometry(1.25, 1.33, 64), ringMat);
      ring.rotation.x = -Math.PI / 2;
      ring.position.set(sp.x, -1.90, sp.z);
      scene.add(ring);

      const pillarMat = new THREE.ShaderMaterial({
        uniforms: { uTime: { value: 0 }, uColor: { value: new THREE.Color(0xff5a34) } },
        transparent: true,
        blending: THREE.AdditiveBlending,
        depthWrite: false,
        side: THREE.DoubleSide,
        vertexShader: `
          varying vec2 vUv;
          void main(){
            vUv=uv;
            gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);
          }
        `,
        fragmentShader: `
          uniform float uTime;
          uniform vec3 uColor;
          varying vec2 vUv;
          ${NOISE}
          void main(){
            float vert=1.-vUv.y;
            float fade=pow(vert,1.8)*smoothstep(0.,.05,vert);
            float n=vnoise(vec2(vUv.x*10.+uTime*.5,vUv.y*6.-uTime*.8));
            float a=(.07+.38*fade)*(.45+.55*n);
            gl_FragColor=vec4(uColor,a);
          }
        `,
      });
      const pillar = new THREE.Mesh(new THREE.CylinderGeometry(0.03, 0.30, 6.2, 24, 1, true), pillarMat);
      pillar.position.set(sp.x, 1.1, sp.z);
      scene.add(pillar);

      const hg = glow(0xff4a2e, 2.6, 0.42);
      hg.position.set(sp.x, 0.1, sp.z);
      scene.add(hg);

      hotspots.push({ ring, ringMat, pillar, pillarMat, hg, ph: sp.ph });
    }

    // 巡逻光点
    const patrols = [];
    for (let i = 0; i < 4; i++) {
      const g = new THREE.Group();
      const dot = glow(0xa8e8ff, 0.36, 0.95);
      g.add(dot);
      const trailGeo = lineGeo([new V3(-1.6, 0, 0), new V3(0, 0, 0)]);
      const trail = new THREE.Line(trailGeo, new THREE.LineBasicMaterial({
        color: 0x66c8e8, transparent: true, opacity: 0.34,
        blending: THREE.AdditiveBlending, depthWrite: false, toneMapped: false,
      }));
      g.add(trail);
      scene.add(g);
      patrols.push({ g, ph: i * 1.55, z: -14 - i * 6.5 });
    }

    addStars(scene, 300, 160, 0.7, 0x9db8ff, 0.42);
    const horizonGlow = glow(0x3a6a82, 24, 0.12);
    horizonGlow.position.set(0, 2, -55);
    scene.add(horizonGlow);

    const update = (t) => {
      radarMat.uniforms.uTime.value = t;
      sweepGroup.rotation.y = -t * 0.55;
      camera.position.x = Math.sin(t * 0.04) * 1.6;
      camera.position.y = 11.5 + Math.sin(t * 0.07) * 0.18;
      camera.lookAt(0, 0.5, -10);

      hotspots.forEach((h, i) => {
        h.pillarMat.uniforms.uTime.value = t + i * 1.7;
        const p = (t * 0.55 + h.ph) % 1;
        h.ring.scale.setScalar(1 + p * 1.5);
        h.ringMat.opacity = 0.22 + (1 - p) * 0.48;
        h.hg.material.opacity = 0.24 + 0.14 * Math.sin(t * 2.1 + i * 1.9);
      });

      patrols.forEach((p, i) => {
        const a = t * 0.16 + p.ph;
        p.g.position.set(Math.sin(a) * 15.5, -1.15, p.z);
        p.g.children[0].material.opacity = 0.72 + 0.25 * Math.sin(t * 3.1 + i);
      });
    };

    return { scene, camera, update };
  }

  /* ---------------- 08 多源融合·图层流 ---------------- */

  function buildFusion() {
    const scene = new THREE.Scene();
    scene.background = new THREE.Color(0x01020a);
    const camera = new THREE.PerspectiveCamera(44, 1, 0.1, 300);
    camera.position.set(0, 6.4, 15.2);
    camera.lookAt(0, 0.8, 0);

    // 底部数据盘
    const baseMat = new THREE.ShaderMaterial({
      uniforms: { uTime: { value: 0 } },
      transparent: true,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
      side: THREE.DoubleSide,
      vertexShader: `
        varying vec2 vUv;
        void main(){
          vUv=uv;
          gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);
        }
      `,
      fragmentShader: `
        uniform float uTime;
        varying vec2 vUv;
        void main(){
          vec2 q=(vUv-.5)*30.;
          float r=length(q);
          float gx=1.-smoothstep(0.,.07,abs(fract(q.x/3.)-.5));
          float gy=1.-smoothstep(0.,.07,abs(fract(q.y/3.)-.5));
          float grid=max(gx,gy)*exp(-r*.08);
          float rings=pow(.5+.5*sin(r*2.2-uTime*.5),14.)*exp(-r*.10);
          float sweep=pow(.5+.5*sin(atan(q.y,q.x)*3.+uTime*.4),24.)*smoothstep(1.,4.,r)*exp(-r*.08);
          float edge=1.-smoothstep(12.5,15.,r);
          vec3 col=vec3(.20,.32,.52)*(grid*.30+rings*.34+sweep*.38);
          gl_FragColor=vec4(col,edge*.75);
        }
      `,
    });
    const base = new THREE.Mesh(new THREE.CircleGeometry(15, 96), baseMat);
    base.rotation.x = -Math.PI / 2;
    base.position.y = -2.4;
    scene.add(base);
    const baseRim = new THREE.Mesh(
      new THREE.TorusGeometry(14.9, 0.022, 8, 160),
      new THREE.MeshBasicMaterial({
        color: 0x6f8cff, transparent: true, opacity: 0.45,
        blending: THREE.AdditiveBlending, depthWrite: false, toneMapped: false,
      })
    );
    baseRim.rotation.x = -Math.PI / 2;
    baseRim.position.y = -2.38;
    scene.add(baseRim);

    // 三层悬浮数据图层
    const layerVert = `
      varying vec2 vUv;
      void main(){
        vUv=uv;
        gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);
      }
    `;
    const layerFrag = `
      uniform float uTime;
      uniform vec3 uColor;
      uniform float uMode;
      varying vec2 vUv;
      ${NOISE}
      float fbm(vec2 p){
        float v=0., a=.5;
        for(int i=0;i<4;i++){ v+=a*vnoise(p); p=p*2.07+vec2(3.1,5.7); a*=.5; }
        return v;
      }
      void main(){
        vec2 q=vUv-.5;
        float gridx=1.-smoothstep(0.,.035,abs(fract(vUv.x*18.)-.5));
        float gridy=1.-smoothstep(0.,.035,abs(fract(vUv.y*18.)-.5));
        float grid=max(gridx,gridy);
        vec3 col=uColor;
        float alpha=.10;

        if(uMode<.5){
          float n=fbm(vUv*vec2(8.,7.)+uTime*.015);
          col=mix(vec3(.01,.05,.09),uColor,smoothstep(.38,.66,n));
          alpha=.30+grid*.12;
        } else if(uMode<1.5){
          float s=sin((vUv.x+vUv.y)*86.+sin(vUv.y*13.)*3.+uTime*.4);
          col=uColor*(.60+.40*s);
          alpha=.24+grid*.16;
        } else {
          float poly=pow(.5+.5*sin(vUv.x*30.+sin(vUv.y*12.)*2.+uTime*.28),8.);
          col=uColor*(.35+.65*poly);
          alpha=.10+poly*.28+grid*.16;
        }

        float scan=exp(-pow((vUv.y-(.5+.5*sin(uTime*.28)))*9.,2.));
        col+=uColor*scan*.75;
        alpha+=scan*.20;
        float border=max(abs(q.x),abs(q.y))*2.;
        float frame=smoothstep(.965,.99,border);
        float hole=smoothstep(.06,.18,length(q));
        col+=uColor*frame*1.2;
        alpha+=frame*.35;
        gl_FragColor=vec4(col,alpha*.75*hole);
      }
    `;

    const layers = [];
    const layerSpecs = [
      { y: -1.15, size: 9.2, color: 0x38d8c0, mode: 0, speed: 0.12, phase: 0.2 },
      { y: 1.35, size: 8.2, color: 0x8490ff, mode: 1, speed: -0.16, phase: 1.4 },
      { y: 3.95, size: 7.0, color: 0xe8c46a, mode: 2, speed: 0.10, phase: 2.6 },
    ];
    for (const s of layerSpecs) {
      const group = new THREE.Group();
      const geo = new THREE.PlaneGeometry(s.size, s.size);
      geo.rotateX(-Math.PI / 2);
      const mat = new THREE.ShaderMaterial({
        uniforms: {
          uTime: { value: 0 },
          uColor: { value: new THREE.Color(s.color) },
          uMode: { value: s.mode },
        },
        transparent: true,
        blending: THREE.AdditiveBlending,
        depthWrite: false,
        side: THREE.DoubleSide,
        vertexShader: layerVert,
        fragmentShader: layerFrag,
      });
      const mesh = new THREE.Mesh(geo, mat);
      group.add(mesh);
      const b = s.size / 2;
      const border = new THREE.LineLoop(
        lineGeo([new V3(-b, 0, -b), new V3(b, 0, -b), new V3(b, 0, b), new V3(-b, 0, b)]),
        new THREE.LineBasicMaterial({
          color: s.color, transparent: true, opacity: 0.55,
          blending: THREE.AdditiveBlending, depthWrite: false, toneMapped: false,
        })
      );
      border.position.y = 0.004;
      group.add(border);
      group.position.y = s.y;
      group.rotation.y = s.phase;
      scene.add(group);
      layers.push({ group, mat, ...s, baseY: s.y });
    }

    // 数据流：从外圈汇入中心
    const streamPos = [];
    const streamT = [];
    const streamSeed = [];
    const streamCol = [];
    const cCyan = new THREE.Color(0x52d8e8);
    const cGold = new THREE.Color(0xffc96a);
    for (let i = 0; i < 92; i++) {
      const a = Math.random() * TAU;
      const r = 9 + Math.random() * 5;
      const y0 = -1.2 + Math.random() * 5.6;
      streamPos.push(Math.cos(a) * r, y0, Math.sin(a) * r);
      streamPos.push(Math.cos(a) * 1.05, 1.25, Math.sin(a) * 1.05);
      streamT.push(0, 1);
      const sd = Math.random();
      streamSeed.push(sd, sd);
      const c = Math.random() > 0.4 ? cCyan : cGold;
      streamCol.push(c.r, c.g, c.b, c.r, c.g, c.b);
    }
    const streamGeo = new THREE.BufferGeometry();
    streamGeo.setAttribute('position', new THREE.Float32BufferAttribute(streamPos, 3));
    streamGeo.setAttribute('aT', new THREE.Float32BufferAttribute(streamT, 1));
    streamGeo.setAttribute('aSeed', new THREE.Float32BufferAttribute(streamSeed, 1));
    streamGeo.setAttribute('aColor', new THREE.Float32BufferAttribute(streamCol, 3));
    const streamMat = new THREE.ShaderMaterial({
      uniforms: { uTime: { value: 0 } },
      transparent: true,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
      vertexShader: `
        attribute float aT;
        attribute float aSeed;
        attribute vec3 aColor;
        varying float vT;
        varying float vSeed;
        varying vec3 vColor;
        void main(){
          vT=aT; vSeed=aSeed; vColor=aColor;
          gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.);
        }
      `,
      fragmentShader: `
        uniform float uTime;
        varying float vT;
        varying float vSeed;
        varying vec3 vColor;
        void main(){
          float p=fract(vT-uTime*.22+vSeed);
          float dash=smoothstep(0.,.06,p)*(1.-smoothstep(.08,.18,p));
          float radial=smoothstep(0.,.10,vT)*(1.-smoothstep(.80,.97,vT));
          gl_FragColor=vec4(vColor,dash*radial*.75);
        }
      `,
    });
    const streams = new THREE.LineSegments(streamGeo, streamMat);
    scene.add(streams);

    // 融合核心
    const core = new THREE.Group();
    core.position.y = 1.25;
    scene.add(core);
    const orb = new THREE.Mesh(
      new THREE.SphereGeometry(0.16, 24, 20),
      new THREE.MeshBasicMaterial({ color: 0xd6ecff, toneMapped: false })
    );
    core.add(orb);
    core.add(glow(0x8fb6ff, 2.2, 0.55));
    const coreRings = [];
    const ringCols = [0xffc96a, 0x5fe0e8, 0x8f9cff];
    for (let i = 0; i < 3; i++) {
      const ring = new THREE.Mesh(
        new THREE.TorusGeometry(0.55 + i * 0.14, 0.006, 6, 120),
        new THREE.MeshBasicMaterial({
          color: ringCols[i], transparent: true, opacity: 0.62,
          blending: THREE.AdditiveBlending, depthWrite: false, toneMapped: false,
        })
      );
      ring.rotation.set(0.9 + i * 0.5, i * 0.7, 0.2 + i * 0.4);
      core.add(ring);
      coreRings.push(ring);
    }

    const beam = new THREE.Mesh(
      new THREE.CylinderGeometry(0.02, 0.16, 3.6, 18, 1, true),
      new THREE.MeshBasicMaterial({
        color: 0x6f8cff, transparent: true, opacity: 0.16,
        blending: THREE.AdditiveBlending, depthWrite: false, toneMapped: false,
      })
    );
    beam.position.y = -1.2;
    core.add(beam);

    addStars(scene, 420, 150, 0.7, 0xa7b6ff, 0.45);
    const g1 = glow(0x6b54c8, 26, 0.12);
    g1.position.set(-7, 4, -20);
    scene.add(g1);
    const g2 = glow(0x2c8ea0, 22, 0.10);
    g2.position.set(8, 0.5, -18);
    scene.add(g2);

    const update = (t) => {
      baseMat.uniforms.uTime.value = t;
      streamMat.uniforms.uTime.value = t;
      layers.forEach((l, i) => {
        l.mat.uniforms.uTime.value = t;
        l.group.rotation.y = l.phase + t * l.speed;
        l.group.position.y = l.baseY + Math.sin(t * 0.32 + i * 1.3) * 0.12;
      });
      core.rotation.y = t * 0.18;
      coreRings.forEach((r, i) => {
        r.rotation.z += 0.0035 * (i + 1);
        r.rotation.x = 0.9 + i * 0.5 + Math.sin(t * 0.28 + i) * 0.16;
      });
      const a = Math.sin(t * 0.06) * 0.5;
      camera.position.set(Math.sin(a) * 15.2, 6.4 + Math.sin(t * 0.09) * 0.22, Math.cos(a) * 15.2);
      camera.lookAt(0, 0.8, 0);
    };

    return { scene, camera, update };
  }

  /* ---------------- 启动与切换 ---------------- */

  const builders = [
    buildGate, buildSiren, buildOrrery, buildTerrain, buildGlobe,
    buildTransit, buildRadarCity, buildFusion,
  ];
  const built = [];
  for (let i = 0; i < builders.length; i++) {
    try {
      built.push(builders[i]());
    } catch (err) {
      showError(err);
      return;
    }
  }

  let active = 0;
  const nav = document.getElementById('lab-nav');
  const optIndex = document.getElementById('opt-index');
  const optName = document.getElementById('opt-name');
  const optDesc = document.getElementById('opt-desc');
  const buttons = [];

  const visibleScenes = isPicks ? PICKS : SCENES.map((_, i) => i);

  for (const sceneIndex of visibleScenes) {
    const b = document.createElement('button');
    b.type = 'button';
    b.dataset.scene = String(sceneIndex);
    b.innerHTML = `<b>${SCENES[sceneIndex].index}</b>${SCENES[sceneIndex].name}`;
    b.addEventListener('click', () => setScene(sceneIndex));
    nav.appendChild(b);
    buttons.push(b);
  }

  const hint = document.getElementById('lab-hint');
  if (hint) hint.textContent = isPicks ? '按 1–4 切换 · 点击下方方案' : '按 1–8 切换 · 点击下方方案';

  function setScene(i) {
    active = (i + SCENES.length) % SCENES.length;
    const meta = SCENES[active];
    document.documentElement.style.setProperty('--accent', meta.accent);
    optIndex.textContent = meta.index;
    optName.textContent = meta.name;
    optDesc.textContent = meta.desc;
    for (let k = 0; k < buttons.length; k++) {
      buttons[k].classList.toggle('is-active', Number(buttons[k].dataset.scene) === active);
    }
  }

  function resize() {
    const w = window.innerWidth, h = window.innerHeight;
    renderer.setSize(w, h, false);
    for (let i = 0; i < built.length; i++) {
      built[i].camera.aspect = w / h;
      built[i].camera.updateProjectionMatrix();
    }
  }
  window.addEventListener('resize', resize);

  window.addEventListener('keydown', (e) => {
    if (e.key >= '1' && e.key <= '8') {
      const n = parseInt(e.key, 10);
      if (isPicks) {
        if (n <= PICKS.length) setScene(PICKS[n - 1]);
      } else {
        setScene(n - 1);
      }
    } else if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
      const pos = visibleScenes.indexOf(active);
      if (pos < 0) return;
      const dir = e.key === 'ArrowRight' ? 1 : -1;
      setScene(visibleScenes[(pos + dir + visibleScenes.length) % visibleScenes.length]);
    }
  });

  window.__lab = { setScene };

  const start = performance.now();
  function frame(now) {
    const t = freeze !== null ? freeze : (now - start) / 1000;
    const cur = built[active];
    cur.update(t);
    renderer.render(cur.scene, cur.camera);
    requestAnimationFrame(frame);
  }

  resize();
  setScene(startScene);
  requestAnimationFrame(frame);

  function showError(err) {
    console.error(err);
    if (!errBox) return;
    errBox.hidden = false;
    errBox.textContent = '3D 初始化失败：\n' + (err && err.stack || err);
  }
})();