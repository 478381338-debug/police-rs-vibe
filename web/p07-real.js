(function () {
  'use strict';

  var stage = document.getElementById('pr-stage');
  var loading = document.getElementById('pr-loading');
  var progressEl = document.getElementById('pr-progress');
  var statusEl = document.getElementById('pr-status');
  var renderer, scene, camera, controls, model, box, center, size;
  var buildingMeshes = [], terrainMeshes = [];
  var views = {};
  var currentView = 'overview';
  var clock = new THREE.Clock();

  function setStatus(text, error) {
    statusEl.textContent = text;
    statusEl.classList.toggle('is-error', !!error);
  }

  function initThree() {
    renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    renderer.setSize(stage.clientWidth, stage.clientHeight);
    renderer.setClearColor(0xf4f6f8, 1);
    renderer.outputEncoding = THREE.sRGBEncoding;
    renderer.toneMapping = THREE.NoToneMapping;
    renderer.shadowMap.enabled = true;
    renderer.shadowMap.type = THREE.PCFSoftShadowMap;
    stage.appendChild(renderer.domElement);

    scene = new THREE.Scene();
    scene.background = new THREE.Color(0xf4f6f8);
    scene.fog = new THREE.Fog(0xf4f6f8, 7000, 18000);

    camera = new THREE.PerspectiveCamera(45, stage.clientWidth / stage.clientHeight, 5, 60000);
    camera.position.set(2400, 2200, 3000);

    controls = new THREE.OrbitControls(camera, renderer.domElement);
    controls.enableDamping = true;
    controls.dampingFactor = 0.075;
    controls.maxPolarAngle = Math.PI * 0.495;
    controls.minDistance = 260;
    controls.maxDistance = 16000;
    controls.autoRotateSpeed = 0.38;
    controls.screenSpacePanning = false;

    var hemi = new THREE.HemisphereLight(0xcfe4ff, 0x3b3326, 0.68);
    scene.add(hemi);
    var sun = new THREE.DirectionalLight(0xfff1da, 1.35);
    sun.position.set(3200, 5200, 1800);
    sun.castShadow = true;
    sun.shadow.mapSize.set(2048, 2048);
    sun.shadow.camera.near = 100;
    sun.shadow.camera.far = 16000;
    sun.shadow.camera.left = -4200;
    sun.shadow.camera.right = 4200;
    sun.shadow.camera.top = 4200;
    sun.shadow.camera.bottom = -4200;
    sun.shadow.bias = -0.0006;
    scene.add(sun);
    scene.add(sun.target);

    window.addEventListener('resize', onResize);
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
      '边缘 ' + fmt(s.edge) + ' / 屋顶 ' + fmt(s.roof) + ' / AI ' + fmt(s.yolo);
    document.getElementById('pr-model').textContent =
      meta.available ? ('GLB · ' + meta.model_mb + ' MB') : '尚未生成';
  }

  function buildViews() {
    var sx = size.x, sy = size.y, sz = size.z;
    var base = Math.max(sx, sz);
    views.overview = { target: center.clone(), dist: base * 1.02, az: 35, el: 31 };
    views.village = {
      target: new THREE.Vector3(center.x - sx * 0.24, center.y, center.z - sz * 0.20),
      dist: base * 0.33, az: 30, el: 24
    };
    views.grid = {
      target: new THREE.Vector3(center.x - sx * 0.20, center.y, center.z + sz * 0.19),
      dist: base * 0.28, az: 24, el: 23
    };
    views.quarry = {
      target: new THREE.Vector3(center.x + sx * 0.30, center.y, center.z + sz * 0.18),
      dist: base * 0.28, az: 42, el: 26
    };
  }

  function applyView(name) {
    var v = views[name] || views.overview;
    currentView = name;
    var az = v.az * Math.PI / 180;
    var el = v.el * Math.PI / 180;
    controls.target.copy(v.target);
    camera.position.set(
      v.target.x + v.dist * Math.cos(el) * Math.sin(az),
      v.target.y + v.dist * Math.sin(el),
      v.target.z + v.dist * Math.cos(el) * Math.cos(az)
    );
    camera.lookAt(v.target);
    controls.update();
    document.querySelectorAll('.pr-views button').forEach(function (b) {
      b.classList.toggle('is-on', b.getAttribute('data-view') === name);
    });
  }

  function loadModel(url) {
    var loader = new THREE.GLTFLoader();
    loader.load(url, function (gltf) {
      model = gltf.scene;
      model.traverse(function (obj) {
        if (!obj.isMesh) return;
        var n = (obj.name || '').toLowerCase();
        obj.castShadow = n.indexOf('terrain') !== 0;
        obj.receiveShadow = true;
        if (n.indexOf('terrain') === 0) {
          terrainMeshes.push(obj);
          obj.castShadow = false;
          if (obj.name === 'P07_地形侧壁' && obj.material) {
            obj.material.side = THREE.FrontSide;
            obj.material.needsUpdate = true;
          }
        } else {
          buildingMeshes.push(obj);
        }
        if (obj.material) {
          obj.material.roughness = Math.max(0.55, obj.material.roughness || 0.8);
          if (obj.material.map) {
            obj.material.map.anisotropy = renderer.capabilities.getMaxAnisotropy();
            obj.material.map.needsUpdate = true;
          }
        }
      });
      scene.add(model);
      box = new THREE.Box3().setFromObject(model);
      center = box.getCenter(new THREE.Vector3());
      size = box.getSize(new THREE.Vector3());
      buildViews();
      applyView('village');
      loading.classList.add('is-done');
      setStatus('实景模型 · ' + fmt(document.getElementById('pr-count').textContent) + ' 栋建筑');
      setTimeout(function () { loading.hidden = true; }, 500);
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

  function boot() {
    initThree();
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
      btn.addEventListener('click', function () { applyView(btn.getAttribute('data-view')); });
    });
    document.getElementById('pr-buildings').addEventListener('change', function (e) {
      buildingMeshes.forEach(function (m) { m.visible = e.target.checked; });
    });
    document.getElementById('pr-terrain').addEventListener('change', function (e) {
      terrainMeshes.forEach(function (m) { m.visible = e.target.checked; });
    });
    document.getElementById('pr-spin').addEventListener('change', function (e) {
      controls.autoRotate = e.target.checked;
    });

    (function animate() {
      requestAnimationFrame(animate);
      var dt = clock.getDelta();
      if (controls) controls.update(dt);
      if (renderer && scene && camera) renderer.render(scene, camera);
    })();
  }

  boot();
})();