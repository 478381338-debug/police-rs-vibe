(function () {
  'use strict';

  var stage = document.getElementById('pr-stage');
  var loading = document.getElementById('pr-loading');
  var progressEl = document.getElementById('pr-progress');
  var statusEl = document.getElementById('pr-status');
  var isEmbed = document.body.classList.contains('embed');

  var renderer, scene, camera, controls, model, box, center, size;
  var sunLight, hemiLight, rimLight;
  var buildingMeshes = [], terrainMeshes = [], waterMeshes = [], treeMeshes = [], warningMeshes = [];
  var views = {};
  var currentView = 'overview';
  var clock = new THREE.Clock();
  var flyAnim = null;

  var LIGHTING_PRESETS = {
    morning: {
      sunColor: 0xffe4c4, sunIntensity: 1.55, sunPos: [4200, 2600, -1800],
      hemiSky: 0xb9d8ff, hemiGround: 0x3a3228, hemiIntensity: 0.58,
      exposure: 1.04
    },
    noon: {
      sunColor: 0xfffaf0, sunIntensity: 1.42, sunPos: [1400, 5600, 1600],
      hemiSky: 0xd6e8ff, hemiGround: 0x4b4338, hemiIntensity: 0.72,
      exposure: 0.98
    },
    golden: {
      sunColor: 0xffdfba, sunIntensity: 1.72, sunPos: [3600, 2350, 2100],
      hemiSky: 0xb8d4f4, hemiGround: 0x3a3026, hemiIntensity: 0.56,
      exposure: 1.06
    }
  };

  function setStatus(text, error) {
    statusEl.textContent = text;
    statusEl.classList.toggle('is-error', !!error);
  }

  function buildProceduralEnv(rendererRef) {
    // 使用 2D Canvas 绘制等距柱状天空环境图，彻底规避 GLSL pow(0) 产生 NaN 污染 PMREM
    var cw = 256, ch = 128;
    var cv = document.createElement('canvas');
    cv.width = cw;
    cv.height = ch;
    var ctx = cv.getContext('2d');
    var grad = ctx.createLinearGradient(0, 0, 0, ch);
    if (isEmbed) {
      grad.addColorStop(0.0, '#3e6a9c');
      grad.addColorStop(0.42, '#8db0cf');
      grad.addColorStop(0.50, '#d8d0c4');
      grad.addColorStop(0.58, '#463f38');
      grad.addColorStop(1.0, '#1a2029');
    } else {
      grad.addColorStop(0.0, '#5a94d6');
      grad.addColorStop(0.42, '#c8dff2');
      grad.addColorStop(0.50, '#f3ece0');
      grad.addColorStop(0.58, '#6e6559');
      grad.addColorStop(1.0, '#36322c');
    }
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, cw, ch);
    // 太阳高光软斑（增强水体与金属屋面反射）
    var sx = cw * 0.68, sy = ch * 0.34;
    var sunG = ctx.createRadialGradient(sx, sy, 2, sx, sy, 34);
    sunG.addColorStop(0.0, 'rgba(255, 246, 224, 1.0)');
    sunG.addColorStop(0.35, 'rgba(255, 232, 194, 0.55)');
    sunG.addColorStop(1.0, 'rgba(255, 220, 175, 0.0)');
    ctx.fillStyle = sunG;
    ctx.fillRect(0, 0, cw, ch);

    var tex = new THREE.CanvasTexture(cv);
    tex.encoding = THREE.sRGBEncoding;
    tex.mapping = THREE.EquirectangularReflectionMapping;

    var pmrem = new THREE.PMREMGenerator(rendererRef);
    pmrem.compileEquirectangularShader();
    var rt = pmrem.fromEquirectangular(tex);
    tex.dispose();
    pmrem.dispose();
    return rt.texture;
  }

  function initThree() {
    renderer = new THREE.WebGLRenderer({ antialias: true, alpha: false, powerPreference: 'high-performance' });
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    renderer.setSize(stage.clientWidth, stage.clientHeight);
    var bgHex = isEmbed ? 0x0d1520 : 0xe8eef4;
    renderer.setClearColor(bgHex, 1);
    renderer.outputEncoding = THREE.sRGBEncoding;
    renderer.toneMapping = THREE.ACESFilmicToneMapping;
    renderer.toneMappingExposure = 1.06;
    renderer.shadowMap.enabled = true;
    renderer.shadowMap.type = THREE.PCFSoftShadowMap;
    stage.appendChild(renderer.domElement);

    scene = new THREE.Scene();
    scene.background = new THREE.Color(bgHex);
    scene.fog = new THREE.FogExp2(bgHex, isEmbed ? 0.000048 : 0.000052);
    scene.environment = buildProceduralEnv(renderer);

    camera = new THREE.PerspectiveCamera(42, stage.clientWidth / stage.clientHeight, 6, 45000);
    camera.position.set(1800, 1650, 2600);

    controls = new THREE.OrbitControls(camera, renderer.domElement);
    controls.enableDamping = true;
    controls.dampingFactor = 0.07;
    controls.maxPolarAngle = Math.PI * 0.485;
    controls.minDistance = 240;
    controls.maxDistance = 12000;
    controls.autoRotateSpeed = 0.35;
    controls.screenSpacePanning = false;
    controls.addEventListener('start', function () { flyAnim = null; });

    hemiLight = new THREE.HemisphereLight(0xb8d4f4, 0x3a3026, 0.56);
    scene.add(hemiLight);

    sunLight = new THREE.DirectionalLight(0xffdfba, 1.72);
    sunLight.position.set(3600, 2350, 2100);
    sunLight.castShadow = true;
    sunLight.shadow.mapSize.set(2048, 2048);
    sunLight.shadow.camera.near = 200;
    sunLight.shadow.camera.far = 12000;
    sunLight.shadow.camera.left = -2800;
    sunLight.shadow.camera.right = 2800;
    sunLight.shadow.camera.top = 2800;
    sunLight.shadow.camera.bottom = -2800;
    sunLight.shadow.bias = -0.0005;
    sunLight.shadow.normalBias = 1.2;
    scene.add(sunLight);
    scene.add(sunLight.target);

    // 柔和冷色背光轮廓光，让沙盘底座与山脊剪影在暗色指挥大屏下更有层次
    rimLight = new THREE.DirectionalLight(0x8fc3ff, isEmbed ? 0.48 : 0.25);
    rimLight.position.set(-3400, 1800, -2600);
    scene.add(rimLight);

    window.addEventListener('resize', onResize);
  }

  function applyLighting(name) {
    var p = LIGHTING_PRESETS[name] || LIGHTING_PRESETS.golden;
    if (!sunLight || !hemiLight) return;
    sunLight.color.setHex(p.sunColor);
    sunLight.intensity = p.sunIntensity;
    sunLight.position.set(p.sunPos[0], p.sunPos[1], p.sunPos[2]);
    hemiLight.color.setHex(p.hemiSky);
    hemiLight.groundColor.setHex(p.hemiGround);
    hemiLight.intensity = p.hemiIntensity;
    renderer.toneMappingExposure = p.exposure;
    document.querySelectorAll('.pr-lighting button').forEach(function (b) {
      b.classList.toggle('is-on', b.getAttribute('data-light') === name);
    });
  }

  function onResize() {
    if (!renderer) return;
    camera.aspect = stage.clientWidth / stage.clientHeight;
    camera.updateProjectionMatrix();
    renderer.setSize(stage.clientWidth, stage.clientHeight);
  }

  function fmt(n) {
    return Number(n || 0).toLocaleString('zh-CN');
  }

  function fillStats(meta) {
    document.getElementById('pr-count').textContent = fmt(meta.count);
    document.getElementById('pr-area').textContent = (Number(meta.area_m2 || 0) / 10000).toFixed(1);
    var k = meta.kinds || {};
    document.getElementById('pr-kinds').textContent =
      fmt(k.residential) + ' / ' + fmt(k.public) + ' / ' + fmt(k.industrial);
    var s = meta.sources || {};
    document.getElementById('pr-sources').textContent =
      '边缘 ' + fmt(s.edge) + ' / 屋顶 ' + fmt(s.roof) + ' / 排屋 ' + fmt(s.row) + ' / AI ' + fmt(s.yolo);
    document.getElementById('pr-model').textContent =
      meta.available ? ('GLB · ' + meta.model_mb + ' MB') : '尚未生成';
  }

  function buildViews() {
    var sx = size.x, sz = size.z;
    var base = Math.max(sx, sz);
    var y0 = center.y + size.y * 0.24;
    views.overview = { target: new THREE.Vector3(center.x, y0 - 40, center.z), dist: base * 1.12, az: 33, el: 30 };
    views.village = {
      target: new THREE.Vector3(center.x - sx * 0.27, y0 + 45, center.z - sz * 0.18),
      dist: base * 0.34, az: 28, el: 30
    };
    views.grid = {
      target: new THREE.Vector3(center.x + sx * 0.04, y0 + 35, center.z + sz * 0.02),
      dist: base * 0.36, az: 34, el: 31
    };
    views.quarry = {
      target: new THREE.Vector3(center.x + sx * 0.26, y0 + 55, center.z + sz * 0.21),
      dist: base * 0.38, az: -26, el: 33
    };
  }

  function computeCameraPos(v) {
    var az = v.az * Math.PI / 180;
    var el = v.el * Math.PI / 180;
    return new THREE.Vector3(
      v.target.x + v.dist * Math.cos(el) * Math.sin(az),
      v.target.y + v.dist * Math.sin(el),
      v.target.z + v.dist * Math.cos(el) * Math.cos(az)
    );
  }

  function applyView(name, instant) {
    var v = views[name] || views.overview;
    currentView = name;
    var dstPos = computeCameraPos(v);
    var dstTarget = v.target.clone();
    if (instant) {
      flyAnim = null;
      controls.target.copy(dstTarget);
      camera.position.copy(dstPos);
      camera.lookAt(dstTarget);
      controls.update();
    } else {
      flyAnim = {
        t: 0,
        dur: 0.72,
        startPos: camera.position.clone(),
        endPos: dstPos,
        startTarget: controls.target.clone(),
        endTarget: dstTarget
      };
    }
    document.querySelectorAll('.pr-views button').forEach(function (b) {
      b.classList.toggle('is-on', b.getAttribute('data-view') === name);
    });
  }

  function loadModel(url) {
    var loader = new THREE.GLTFLoader();
    if (typeof THREE.DRACOLoader === 'function') {
      var draco = new THREE.DRACOLoader();
      draco.setDecoderPath('/vendor/draco/');
      loader.setDRACOLoader(draco);
    }
    var maxAniso = Math.min(8, renderer.capabilities.getMaxAnisotropy());

    loader.load(url, function (gltf) {
      model = gltf.scene;
      buildingMeshes = [];
      terrainMeshes = [];
      waterMeshes = [];
      treeMeshes = [];
      warningMeshes = [];

      model.traverse(function (obj) {
        if (!obj.isMesh) return;
        var n = (obj.name || '').toLowerCase();
        var isTerrain = n.indexOf('terrain') === 0 || n.indexOf('plinth') === 0 || n.indexOf('p07_地形') === 0;
        var isWater = n.indexOf('water') === 0;
        var isTree = n.indexOf('trees') === 0;
        var isWarn = n.indexOf('warning') === 0 || n.indexOf('p07_预警') === 0;

        if (isTerrain) {
          terrainMeshes.push(obj);
          obj.castShadow = false;
          obj.receiveShadow = true;
        } else if (isWater) {
          waterMeshes.push(obj);
          obj.castShadow = false;
          obj.receiveShadow = true;
        } else if (isTree) {
          treeMeshes.push(obj);
          obj.castShadow = true;
          obj.receiveShadow = true;
        } else if (isWarn) {
          warningMeshes.push(obj);
          obj.castShadow = false;
          obj.receiveShadow = false;
        } else {
          buildingMeshes.push(obj);
          obj.castShadow = true;
          obj.receiveShadow = true;
        }

        if (obj.material) {
          var mat = obj.material;
          if (mat.aoMap && obj.geometry && !obj.geometry.attributes.uv2 && obj.geometry.attributes.uv) {
            obj.geometry.setAttribute('uv2', obj.geometry.attributes.uv);
          }
          if (mat.aoMap) {
            mat.aoMapIntensity = 0.65;
          }
          if (mat.map) {
            mat.map.anisotropy = maxAniso;
            mat.map.needsUpdate = true;
          }
          if (mat.normalMap) {
            mat.normalMap.anisotropy = maxAniso;
          }
          if (isWater) {
            mat.envMapIntensity = 1.65;
            mat.roughness = 0.09;
            mat.metalness = 0.08;
          } else if (isTerrain) {
            mat.envMapIntensity = n.indexOf('plinth') === 0 ? 0.90 : 0.48;
          } else if (isTree) {
            mat.envMapIntensity = 0.52;
          } else if (isWarn) {
            mat.emissiveIntensity = 1.4;
          } else {
            mat.envMapIntensity = 0.72;
          }
          mat.needsUpdate = true;
        }
      });

      scene.add(model);
      box = new THREE.Box3().setFromObject(model);
      center = box.getCenter(new THREE.Vector3());
      size = box.getSize(new THREE.Vector3());
      sunLight.target.position.copy(center);

      buildViews();
      applyView('overview', true);
      loading.classList.add('is-done');
      setStatus('精修实景 · ' + document.getElementById('pr-count').textContent + ' 栋建筑');
      setTimeout(function () { loading.hidden = true; }, 450);
    }, function (ev) {
      if (ev && ev.total) {
        progressEl.textContent = ' · ' + Math.round(ev.loaded / ev.total * 100) + '%';
      } else if (ev && ev.loaded) {
        progressEl.textContent = ' · ' + (ev.loaded / 1048576).toFixed(1) + ' MB';
      }
    }, function (err) {
      console.error(err);
      loading.hidden = true;
      setStatus('模型载入失败', true);
      stage.innerHTML = '<div style="position:absolute;inset:0;display:flex;align-items:center;justify-content:center;color:#ffb9a5;font-size:14px">' +
        '实景模型载入失败，请确认 p07_real.glb 已生成。</div>';
    });
  }

  function bindLayerToggle(id, getList) {
    var el = document.getElementById(id);
    if (!el) return;
    el.addEventListener('change', function (e) {
      getList().forEach(function (m) { m.visible = e.target.checked; });
    });
  }

  function boot() {
    initThree();
    applyLighting('golden');

    fetch('/api/yantai/p07/real', { cache: 'no-store' })
      .then(function (r) { return r.json(); })
      .then(function (meta) {
        fillStats(meta);
        if (!meta.available) {
          loading.hidden = true;
          setStatus('模型尚未生成', true);
          return;
        }
        loadModel(meta.model + '?v=' + Date.now());
      })
      .catch(function (err) {
        console.error(err);
        setStatus('接口不可用', true);
      });

    document.querySelectorAll('.pr-views button').forEach(function (btn) {
      btn.addEventListener('click', function () { applyView(btn.getAttribute('data-view'), false); });
    });
    document.querySelectorAll('.pr-lighting button').forEach(function (btn) {
      btn.addEventListener('click', function () { applyLighting(btn.getAttribute('data-light')); });
    });

    bindLayerToggle('pr-buildings', function () { return buildingMeshes; });
    bindLayerToggle('pr-trees', function () { return treeMeshes; });
    bindLayerToggle('pr-water', function () { return waterMeshes; });
    bindLayerToggle('pr-warnings', function () { return warningMeshes; });
    bindLayerToggle('pr-terrain', function () { return terrainMeshes; });

    document.getElementById('pr-spin').addEventListener('change', function (e) {
      controls.autoRotate = e.target.checked;
    });

    var elapsed = 0;
    (function animate() {
      requestAnimationFrame(animate);
      var dt = Math.min(clock.getDelta(), 0.05);
      elapsed += dt;

      if (flyAnim) {
        flyAnim.t += dt / flyAnim.dur;
        var k = Math.min(1, flyAnim.t);
        var ease = 1 - Math.pow(1 - k, 3);
        camera.position.lerpVectors(flyAnim.startPos, flyAnim.endPos, ease);
        controls.target.lerpVectors(flyAnim.startTarget, flyAnim.endTarget, ease);
        if (k >= 1) flyAnim = null;
      }

      // 预警变化图斑轻微呼吸高亮，增强态势研判辨识度
      if (warningMeshes.length) {
        var pulse = 1.2 + 0.45 * Math.sin(elapsed * 2.4);
        for (var i = 0; i < warningMeshes.length; i++) {
          if (warningMeshes[i].material) warningMeshes[i].material.emissiveIntensity = pulse;
        }
      }

      if (controls) controls.update(dt);
      if (renderer && scene && camera) renderer.render(scene, camera);
    })();
  }

  boot();
})();
