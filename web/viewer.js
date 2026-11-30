// Namma Space — 3D Gaussian Splatting Spatial Viewer Engine (Phase H: Full-SH3 & GPU Sort)
import * as GaussianSplats3D from 'https://cdn.jsdelivr.net/npm/@mkkellogg/gaussian-splats-3d@0.4.7/build/gaussian-splats-3d.module.js';
import * as THREE from 'three';

export class NammaSpaceViewer {
  constructor(options = {}) {
    this.container = options.container || document.getElementById('canvas-container');
    this.loadingOverlay = document.getElementById('viewer-loading');
    this.progressFill = document.getElementById('loading-progress-fill');
    this.statusDetail = document.getElementById('loading-status-detail');
    this.errorOverlay = document.getElementById('viewer-error');
    this.errorDetail = document.getElementById('error-description-text');
    this.coordsEl = document.getElementById('viewer-coords');
    this.perfEl = document.getElementById('viewer-perf-hud');

    this.viewer = null;
    this.isRunning = false;
    this.animationFrameId = null;
    this.scenePath = options.scenePath || './scene.splat';
    this.sceneFormat = options.sceneFormat || null;
    this.camerasPath = options.camerasPath || './cameras.json';
    this.navPath = options.navPath !== undefined ? options.navPath : './nav_data.json';
    this.collisionEnabled = options.collisionEnabled !== undefined ? Boolean(options.collisionEnabled) : true;
    this.cacheBust = options.cacheBust || null;
    this.initialPose = options.initialPose || null;
    this._overviewPose = null;
    this.onLoaded = options.onLoaded || null;
    this.baseFlySpeed = 2.0;
    this.navData = null;
    this.defaultPois = [];
    this.cameraPath = [];
    this.isGliding = false;
    this._glideProgress = 0;
    this._onGlideChange = options.onGlideChange || null;
    this._onGlideProgress = options.onGlideProgress || null;
    this._onInteraction = options.onInteraction || null;
    this._navMode = options.navMode === 'walk' ? 'walk' : 'orbit';
    this._isHighDetailSH = false;
    this._splatCount = null;
    this._idleFramesRemaining = 0;
    this._activeFrames = 0;
    this._fpsWindowStart = performance.now();
    this._currentFps = null;
    this._lowFpsStreak = 0;
    this._targetDpr = Math.min(window.devicePixelRatio || 1, 2.0);
    this._currentDpr = this._targetDpr;
    this._caps = null;
    this._onControlsChange = () => {
      this._markDirty(4);
      if (this._onInteraction) this._onInteraction();
    };
    this._onResize = () => this._markDirty(3);

    this.keyState = {
      KeyW: false,
      KeyA: false,
      KeyS: false,
      KeyD: false,
      ArrowUp: false,
      ArrowDown: false,
      ArrowLeft: false,
      ArrowRight: false,
      KeyQ: false,
      KeyE: false,
      ShiftLeft: false,
      ShiftRight: false,
    };

    this._onKeyDown = (e) => {
      const tag = e.target && e.target.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
      if (Object.prototype.hasOwnProperty.call(this.keyState, e.code)) {
        this.keyState[e.code] = true;
        this.updateKeyHUD(e.code, true);
        if (this._onInteraction) this._onInteraction();
      }
    };

    this._onKeyUp = (e) => {
      const tag = e.target && e.target.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
      if (Object.prototype.hasOwnProperty.call(this.keyState, e.code)) {
        this.keyState[e.code] = false;
        this.updateKeyHUD(e.code, false);
      }
    };

    this._onBlur = () => this.resetKeyState();
    this.initKeyListeners();
  }

  initKeyListeners() {
    window.addEventListener('keydown', this._onKeyDown);
    window.addEventListener('keyup', this._onKeyUp);
    window.addEventListener('blur', this._onBlur);
  }

  resetKeyState() {
    for (const code of Object.keys(this.keyState)) {
      this.keyState[code] = false;
      this.updateKeyHUD(code, false);
    }
  }

  updateKeyHUD(code, active) {
    const keyMap = {
      KeyW: 'key-w',
      ArrowUp: 'key-w',
      KeyA: 'key-a',
      ArrowLeft: 'key-a',
      KeyS: 'key-s',
      ArrowDown: 'key-s',
      KeyD: 'key-d',
      ArrowRight: 'key-d',
      KeyQ: 'key-q',
      KeyE: 'key-e',
      ShiftLeft: 'key-shift',
      ShiftRight: 'key-shift',
    };
    const el = document.getElementById(keyMap[code]);
    if (el) {
      el.classList.toggle('key-active', active);
    }
  }

  _computeSceneFlySpeed(cameras) {
    if (!cameras || cameras.length < 2) return 2.0;
    let minX = Infinity, minY = Infinity, minZ = Infinity;
    let maxX = -Infinity, maxY = -Infinity, maxZ = -Infinity;
    const steps = [];
    for (let i = 0; i < cameras.length; i++) {
      const p = cameras[i].pos;
      if (!p) continue;
      if (p[0] < minX) minX = p[0];
      if (p[1] < minY) minY = p[1];
      if (p[2] < minZ) minZ = p[2];
      if (p[0] > maxX) maxX = p[0];
      if (p[1] > maxY) maxY = p[1];
      if (p[2] > maxZ) maxZ = p[2];
      if (i > 0 && cameras[i - 1].pos) {
        const prev = cameras[i - 1].pos;
        const d = Math.hypot(p[0] - prev[0], p[1] - prev[1], p[2] - prev[2]);
        if (d > 1e-4) steps.push(d);
      }
    }
    const diag = Math.hypot(maxX - minX, maxY - minY, maxZ - minZ);
    steps.sort((a, b) => a - b);
    const medianStep = steps.length ? steps[Math.floor(steps.length / 2)] : 0.25;
    const raw = Math.max(diag * 0.16, medianStep * 6.0);
    return Math.min(6.0, Math.max(0.6, raw));
  }

  _detectRenderCapabilities() {
    let hasExtFloat = false;
    try {
      const probe = document.createElement('canvas');
      const gl = probe.getContext('webgl2');
      hasExtFloat = Boolean(gl && gl.getExtension('EXT_color_buffer_float'));
    } catch (_) {}
    const hasSharedArray = typeof SharedArrayBuffer !== 'undefined' && Boolean(window.crossOriginIsolated);
    const maxEngineSH = GaussianSplats3D.SplatBuffer?.CompressionLevels?.[0]?.SphericalHarmonicsDegrees?.[3] ? 3 : 2;
    return {
      // Experimental GPU radix sort in gaussian-splats-3d@0.4.7 produces blank frames on ANGLE/D3D11 WebGL2;
      // multi-threaded WASM SIMD sort (via SharedArrayBuffer) renders reliably across all desktop GPUs.
      gpuAcceleratedSort: false,
      hasSharedArray,
      hasExtFloat,
      maxEngineSH,
    };
  }

  _configureRendererAndControls() {
    const renderer = this.viewer?.renderer;
    if (renderer) {
      if (typeof renderer.setClearColor === 'function') {
        renderer.setClearColor(0x14171c, 1);
      }
      const inspectDpr = Math.min(window.devicePixelRatio || 1, 2.0);
      this._targetDpr = inspectDpr;
      if (!this._currentDpr) this._currentDpr = inspectDpr;
      if (typeof renderer.setPixelRatio === 'function') {
        renderer.setPixelRatio(this._currentDpr);
      }
      if ('outputColorSpace' in renderer && THREE.SRGBColorSpace !== undefined) {
        renderer.outputColorSpace = THREE.SRGBColorSpace;
      }
      if (THREE.ACESFilmicToneMapping !== undefined) {
        renderer.toneMapping = THREE.ACESFilmicToneMapping;
        renderer.toneMappingExposure = 1.04;
      }
    }
    const controls = this.viewer?.controls;
    if (controls && typeof controls === 'object') {
      this.setNavigationMode(this._navMode);
    }
  }

  _resolveSceneFormat() {
    if (this.sceneFormat) return this.sceneFormat;
    const cleanPath = this.scenePath.split('?')[0].toLowerCase();
    if (cleanPath.endsWith('.ply')) return GaussianSplats3D.SceneFormat.Ply;
    if (cleanPath.endsWith('.ksplat')) return GaussianSplats3D.SceneFormat.KSplat;
    return GaussianSplats3D.SceneFormat.Splat;
  }

  _withCacheBust(url) {
    if (!this.cacheBust || url.startsWith('blob:')) return url;
    const sep = url.includes('?') ? '&' : '?';
    return `${url}${sep}v=${this.cacheBust}`;
  }

  async load() {
    this.hideError();
    this.showLoading('Connecting to 3D reconstruction stream...');
    console.log('[NammaViewer] Starting load()...');

    this.navData = null;
    this.defaultPois = [];

    try {
      let camPos = undefined;
      let camLookAt = undefined;
      let camUp = [0, -1, 0];

      if (this.navPath) {
        try {
          const navRes = await fetch(this._withCacheBust(this.navPath));
          if (navRes.ok) {
            const nd = await navRes.json();
            if (nd && nd.bounds && Array.isArray(nd.occupancy_grid)) {
              this.navData = nd;
              this.cameraPath = Array.isArray(nd.camera_path) ? nd.camera_path : [];
            }
          }
        } catch (_) {}
      }

      if (this.camerasPath) {
        try {
          const response = await fetch(this._withCacheBust(this.camerasPath));
          if (response.ok) {
            const cd = await response.json();
            if (cd && cd.cameras && cd.cameras.length > 0) {
              const initialIdx = cd.initial ?? Math.floor(cd.cameras.length / 2);
              const navOverview = this.navData?.pois?.find((item) => item.label === 'Overview Spawn');
              const cam = cd.overview_spawn || navOverview || cd.cameras[initialIdx] || cd.cameras[0];
              const p = cam.pos, fwd = cam.forward;
              camPos = p;
              camLookAt = [p[0] + fwd[0], p[1] + fwd[1], p[2] + fwd[2]];
              if (Array.isArray(cam.up) && cam.up.length === 3) {
                camUp = cam.up;
              }
              this.baseFlySpeed = this._computeSceneFlySpeed(cd.cameras);

              const nPois = Math.min(6, cd.cameras.length);
              for (let k = 0; k < nPois; k++) {
                const idx = nPois === 1 ? 0 : Math.round((k * (cd.cameras.length - 1)) / (nPois - 1));
                const c = k === 0 && (cd.overview_spawn || navOverview) ? (cd.overview_spawn || navOverview) : cd.cameras[idx];
                if (!c || !c.pos || !c.forward) continue;
                this.defaultPois.push({
                  id: `poi-${k + 1}`,
                  label: k === 0 ? 'Overview Spawn' : `Viewpoint ${k + 1}`,
                  pos: c.pos,
                  forward: c.forward,
                  up: c.up || [0, -1, 0],
                });
              }
            }
          }
        } catch (err) {
          console.warn('Could not read cameras.json, falling back to auto-framing.', err);
        }
      }

      if (camPos && camLookAt) {
        this._overviewPose = {
          pos: [...camPos],
          target: [...camLookAt],
          up: [...camUp],
        };
      }

      if (this.initialPose && Array.isArray(this.initialPose.pos) && Array.isArray(this.initialPose.target)) {
        camPos = this.initialPose.pos;
        camLookAt = this.initialPose.target;
        if (!this._overviewPose) {
          this._overviewPose = {
            pos: [...camPos],
            target: [...camLookAt],
            up: Array.isArray(this.initialPose.up) ? [...this.initialPose.up] : [...camUp],
          };
        }
      }

      const fmt = this._resolveSceneFormat();
      const isHighDetailSH = fmt === GaussianSplats3D.SceneFormat.Ply || fmt === GaussianSplats3D.SceneFormat.KSplat;
      this._isHighDetailSH = isHighDetailSH;
      const caps = this._detectRenderCapabilities();
      this._caps = caps;
      // Studio Master target: sphericalHarmonicsDegree: 3; guard at engine SplatBuffer ceiling for zero-crash loading
      const desiredSH = isHighDetailSH ? 3 : 0;
      const effectiveSH = Math.min(desiredSH, caps.maxEngineSH);

      const baseViewerOpts = {
        cameraUp: (this.initialPose && Array.isArray(this.initialPose.up)) ? this.initialPose.up : camUp,
        selfDrivenMode: true,
        useBuiltInControls: true,
        rootElement: this.container,
        renderMode: GaussianSplats3D.RenderMode.OnChange,
        antialiased: true,
        kernel2DSize: 0.3,
        sharedMemoryForWorkers: caps.hasSharedArray,
        enableSIMDInSort: true,
        gpuAcceleratedSort: caps.gpuAcceleratedSort,
        sphericalHarmonicsDegree: effectiveSH,
      };

      if (camPos && camLookAt) {
        baseViewerOpts.initialCameraPosition = camPos;
        baseViewerOpts.initialCameraLookAt = camLookAt;
      }

      const sceneOpts = {
        format: fmt,
        splatAlphaRemovalThreshold: 2,
        showLoadingUI: false,
        onProgress: (pct) => {
          if (this.progressFill) this.progressFill.style.width = `${pct}%`;
          if (this.statusDetail) {
            if (pct < 100) {
              const label = fmt === GaussianSplats3D.SceneFormat.Ply
                ? 'SH3 Studio PLY radiance field'
                : (fmt === GaussianSplats3D.SceneFormat.KSplat ? 'SH3 KSplat radiance field' : 'Gaussian preview records');
              this.statusDetail.textContent = `Streaming ${label}… ${pct.toFixed(0)}%`;
            } else {
              this.statusDetail.textContent = caps.gpuAcceleratedSort
                ? 'Initializing GPU-accelerated sorting buffers…'
                : 'Constructing WebAssembly sorting buffers…';
            }
          }
        },
      };
      if (isHighDetailSH) {
        sceneOpts.sphericalHarmonicsDegree = effectiveSH;
      }

      const splatUrl = this._withCacheBust(this.scenePath);
      const initViewerWithOpts = async (opts) => {
        if (this.viewer) {
          const old = this.viewer;
          this.viewer = null;
          try { await Promise.resolve(old.dispose()); } catch (_) {}
          if (this.container) this.container.innerHTML = '';
        }
        this.viewer = new GaussianSplats3D.Viewer(opts);
        this._configureRendererAndControls();
        await this.viewer.addSplatScene(splatUrl, sceneOpts);
      };

      try {
        await initViewerWithOpts({ ...baseViewerOpts });
      } catch (sortErr) {
        if (baseViewerOpts.gpuAcceleratedSort) {
          console.warn('[NammaViewer] GPU sort fallback to WASM sort:', sortErr);
          this._caps = { ...caps, gpuAcceleratedSort: false };
          await initViewerWithOpts({ ...baseViewerOpts, gpuAcceleratedSort: false });
        } else {
          throw sortErr;
        }
      }
      this._configureRendererAndControls();

      this.viewer.start();
      this.viewer.controls?.addEventListener?.('change', this._onControlsChange);
      window.addEventListener('resize', this._onResize);
      this.isRunning = true;
      this.hideLoading();
      this._splatCount = this.viewer.splatMesh?.getSplatCount?.() ?? null;
      if (!this._overviewPose) {
        this._overviewPose = this.getCurrentPose();
      }
      this._markDirty(30);
      this._updatePerfHud('Active');
      this.startTelemetryLoop();

      const splatCount = this._splatCount;
      if (this.onLoaded) {
        this.onLoaded({
          splatCount,
          isHighDetailSH,
          pois: this.getPois(),
          hasNavGrid: Boolean(this.navData && this.navData.occupancy_grid),
          hasCameraPath: this.getGlidePath().length >= 2,
        });
      }
      console.log(`NammaSpaceViewer: 3D scene loaded (${splatCount ?? '?'} splats) in RenderMode.OnChange.`);
    } catch (error) {
      console.error('NammaSpaceViewer failed to initialize:', error);
      this.showError(`Failed to load 3D Gaussian Splat scene (${this.scenePath}).\nError: ${error.message || error}`);
    }
  }

  setCollisionEnabled(enabled) {
    this.collisionEnabled = Boolean(enabled);
  }

  setNavigationMode(mode) {
    this._navMode = mode === 'walk' ? 'walk' : 'orbit';
    if (this.viewer?.controls) {
      this.viewer.controls.rotateSpeed = this._navMode === 'walk' ? 0.55 : 0.85;
      this.viewer.controls.enableDamping = true;
      this.viewer.controls.dampingFactor = this._navMode === 'walk' ? 0.12 : 0.08;
    }
    return this._navMode;
  }

  resetToOverview() {
    this.stopGlide();
    const overviewPoi = this.getPois().find((item) => item.label === 'Overview Spawn') || this.getPois()[0];
    if (this._overviewPose && this.viewer?.camera) {
      const cam = this.viewer.camera;
      const up = this._overviewPose.up || [0, -1, 0];
      cam.position.set(...this._overviewPose.pos);
      cam.up.set(up[0], up[1], up[2]);
      if (this.viewer.controls?.target) {
        this.viewer.controls.target.set(...this._overviewPose.target);
        this.viewer.controls.update?.();
      } else {
        cam.lookAt(...this._overviewPose.target);
      }
      this._markDirty(6);
      return true;
    }
    if (overviewPoi) {
      return this.jumpToPoi(overviewPoi.id);
    }
    return false;
  }

  getCurrentPose() {
    if (!this.viewer || !this.viewer.camera) return null;
    const cam = this.viewer.camera;
    const tgt = (this.viewer.controls && this.viewer.controls.target)
      ? this.viewer.controls.target
      : cam.position.clone().add(new THREE.Vector3(0, 0, -1).applyQuaternion(cam.quaternion));
    return {
      pos: [cam.position.x, cam.position.y, cam.position.z],
      target: [tgt.x, tgt.y, tgt.z],
      up: [cam.up.x, cam.up.y, cam.up.z],
    };
  }

  getGlidePath() {
    if (Array.isArray(this.cameraPath) && this.cameraPath.length >= 2) {
      return this.cameraPath;
    }
    return this.getPois();
  }

  startGlide() {
    const path = this.getGlidePath();
    if (!this.viewer || !this.viewer.camera || path.length < 2) return false;
    this.isGliding = true;
    this._glideProgress = 0;
    this._markDirty(4);
    if (this._onGlideChange) this._onGlideChange(true);
    return true;
  }

  stopGlide() {
    if (!this.isGliding) return;
    this.isGliding = false;
    if (this._onGlideProgress) this._onGlideProgress(0);
    if (this._onGlideChange) this._onGlideChange(false);
  }

  toggleGlide() {
    if (this.isGliding) {
      this.stopGlide();
      return false;
    }
    return this.startGlide();
  }

  getPois() {
    if (this.navData && Array.isArray(this.navData.pois) && this.navData.pois.length > 0) {
      return this.navData.pois;
    }
    return this.defaultPois;
  }

  jumpToPoi(poiId) {
    if (!this.viewer || !this.viewer.camera) return false;
    const poi = this.getPois().find((item) => item.id === poiId) || (typeof poiId === 'object' ? poiId : null);
    if (!poi || !Array.isArray(poi.pos) || !Array.isArray(poi.forward)) return false;

    const cam = this.viewer.camera;
    const p = poi.pos;
    const fwd = poi.forward;
    const upVec = Array.isArray(poi.up) ? poi.up : [0, -1, 0];

    cam.position.set(p[0], p[1], p[2]);
    cam.up.set(upVec[0], upVec[1], upVec[2]);
    const lookTarget = new THREE.Vector3(p[0] + fwd[0], p[1] + fwd[1], p[2] + fwd[2]);
    if (this.viewer.controls && this.viewer.controls.target) {
      this.viewer.controls.target.copy(lookTarget);
      if (typeof this.viewer.controls.update === 'function') {
        this.viewer.controls.update();
      }
    } else {
      cam.lookAt(lookTarget);
    }
    this._markDirty(4);
    return true;
  }

  _markDirty(frames = 2) {
    this._idleFramesRemaining = Math.max(this._idleFramesRemaining, frames);
    if (this.viewer && typeof this.viewer.forceRenderNextFrame === 'function') {
      this.viewer.forceRenderNextFrame();
    }
  }

  _formatCompactCount(n) {
    if (typeof n !== 'number' || !Number.isFinite(n)) return 'Loading';
    if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
    if (n >= 1_000) return `${(n / 1_000).toFixed(0)}K`;
    return n.toLocaleString();
  }

  _updatePerfHud(modeLabel) {
    if (!this.perfEl) return;
    const shTag = this._isHighDetailSH ? 'SH3' : 'Lite';
    const countPart = this._splatCount ? `${this._formatCompactCount(this._splatCount)} ${shTag}` : 'Loading';
    const fpsPart = this._currentFps !== null ? `${this._currentFps} FPS` : '-- FPS';
    const sortTag = this._caps?.gpuAcceleratedSort ? 'GPU-Sort' : 'WASM-Sort';
    this.perfEl.textContent = `${countPart} · ${fpsPart} · ${sortTag} · OnChange (${modeLabel})`;
  }

  _isOccupiedXZ(x, z) {
    const nd = this.navData;
    if (!nd || !nd.bounds || !Array.isArray(nd.occupancy_grid) || !nd.grid_size) return false;
    const lo = nd.bounds.min;
    const hi = nd.bounds.max;
    if (x < lo[0] || x > hi[0] || z < lo[2] || z > hi[2]) return true;
    const spanX = Math.max(hi[0] - lo[0], 1e-4);
    const spanZ = Math.max(hi[2] - lo[2], 1e-4);
    const gx = Math.min(nd.grid_size - 1, Math.max(0, Math.round(((x - lo[0]) / spanX) * (nd.grid_size - 1))));
    const gz = Math.min(nd.grid_size - 1, Math.max(0, Math.round(((z - lo[2]) / spanZ) * (nd.grid_size - 1))));
    const row = nd.occupancy_grid[gz];
    return Boolean(row && row[gx] === 1);
  }

  _applyNavigationConstraints(pos, delta) {
    if (!this.collisionEnabled || !this.navData || !this.navData.bounds) {
      return delta;
    }
    const b = this.navData.bounds;
    const out = new THREE.Vector3(0, delta.y, 0);
    if (this._isOccupiedXZ(pos.x, pos.z)) {
      out.x = delta.x;
      out.z = delta.z;
    } else {
      const tryX = pos.x + delta.x;
      const tryZ = pos.z + delta.z;
      if (!this._isOccupiedXZ(tryX, tryZ)) {
        out.x = delta.x;
        out.z = delta.z;
      } else {
        if (!this._isOccupiedXZ(tryX, pos.z)) out.x = delta.x;
        if (!this._isOccupiedXZ(pos.x, tryZ)) out.z = delta.z;
      }
    }
    const nextY = pos.y + out.y;
    if (nextY < b.min[1]) out.y = b.min[1] - pos.y;
    else if (nextY > b.max[1]) out.y = b.max[1] - pos.y;
    return out;
  }

  startTelemetryLoop() {
    if (this.animationFrameId) cancelAnimationFrame(this.animationFrameId);

    const fmt = (n) => (n !== undefined ? n.toFixed(3).padStart(7) : '  0.000');
    let lastTime = performance.now();

    const forward = new THREE.Vector3();
    const right = new THREE.Vector3();
    const up = new THREE.Vector3();
    const moveDelta = new THREE.Vector3();

    const tick = (now) => {
      const dt = Math.min((now - lastTime) / 1000, 0.1);
      lastTime = now;

      if (this.isRunning && this.viewer && this.viewer.camera) {
        const cam = this.viewer.camera;
        const p = cam.position;

        if (p && this.coordsEl) {
          this.coordsEl.textContent = `x:${fmt(p.x)}  y:${fmt(p.y)}  z:${fmt(p.z)}`;
        }

        let baseSpeed = this.baseFlySpeed || 2.0;
        if (this.keyState.ShiftLeft || this.keyState.ShiftRight) {
          baseSpeed *= 2.2;
        }
        const moveDist = baseSpeed * dt;

        cam.getWorldDirection(forward);
        up.copy(cam.up).normalize();
        right.crossVectors(forward, up).normalize();

        moveDelta.set(0, 0, 0);

        if (this.keyState.KeyW || this.keyState.ArrowUp) moveDelta.addScaledVector(forward, moveDist);
        if (this.keyState.KeyS || this.keyState.ArrowDown) moveDelta.addScaledVector(forward, -moveDist);
        if (this.keyState.KeyD || this.keyState.ArrowRight) moveDelta.addScaledVector(right, moveDist);
        if (this.keyState.KeyA || this.keyState.ArrowLeft) moveDelta.addScaledVector(right, -moveDist);
        if (this.keyState.KeyE) moveDelta.addScaledVector(up, moveDist);
        if (this.keyState.KeyQ) moveDelta.addScaledVector(up, -moveDist);

        let renderedThisTick = false;
        if (this.isGliding) {
          if (moveDelta.lengthSq() > 0) {
            this.stopGlide();
          } else {
            const path = this.getGlidePath();
            if (path.length >= 2) {
              this._glideProgress = (this._glideProgress + dt * 0.45) % (path.length - 1);
              if (this._onGlideProgress) {
                this._onGlideProgress(this._glideProgress / Math.max(1, path.length - 1));
              }
              const idx = Math.floor(this._glideProgress);
              const alpha = 0.5 - 0.5 * Math.cos(Math.PI * (this._glideProgress - idx));
              const w0 = path[idx];
              const w1 = path[Math.min(idx + 1, path.length - 1)];
              cam.position.set(
                w0.pos[0] + (w1.pos[0] - w0.pos[0]) * alpha,
                w0.pos[1] + (w1.pos[1] - w0.pos[1]) * alpha,
                w0.pos[2] + (w1.pos[2] - w0.pos[2]) * alpha,
              );
              const fx = w0.forward[0] + (w1.forward[0] - w0.forward[0]) * alpha;
              const fy = w0.forward[1] + (w1.forward[1] - w0.forward[1]) * alpha;
              const fz = w0.forward[2] + (w1.forward[2] - w0.forward[2]) * alpha;
              if (this.viewer.controls && this.viewer.controls.target) {
                this.viewer.controls.target.set(cam.position.x + fx, cam.position.y + fy, cam.position.z + fz);
                this.viewer.controls.update?.();
              }
              this._markDirty(2);
              renderedThisTick = true;
            } else {
              this.stopGlide();
            }
          }
        }
        if (moveDelta.lengthSq() > 0) {
          const actualDelta = this._applyNavigationConstraints(cam.position, moveDelta);
          if (actualDelta.lengthSq() > 0) {
            cam.position.add(actualDelta);
            if (this.viewer.controls && this.viewer.controls.target) {
              this.viewer.controls.target.add(actualDelta);
            }
            this._markDirty(2);
            renderedThisTick = true;
          }
        }
        if (this._idleFramesRemaining > 0) {
          this._idleFramesRemaining -= 1;
          if (this.viewer && typeof this.viewer.forceRenderNextFrame === 'function') {
            this.viewer.forceRenderNextFrame();
          }
          renderedThisTick = true;
        }
        if (renderedThisTick) {
          this._activeFrames += 1;
        }
        if (now - this._fpsWindowStart >= 500) {
          const renderer = this.viewer?.renderer;
          const nativeCap = Math.min(window.devicePixelRatio || 1, 2.0);
          const motionCap = Math.min(window.devicePixelRatio || 1, 1.5);
          if (this._activeFrames > 0) {
            this._currentFps = Math.min(240, Math.round((this._activeFrames * 1000) / Math.max(1, now - this._fpsWindowStart)));
            if (this._currentFps < 35) {
              this._lowFpsStreak += 1;
              if (this._lowFpsStreak >= 2 && this._currentDpr > motionCap && renderer?.setPixelRatio) {
                this._currentDpr = motionCap;
                renderer.setPixelRatio(this._currentDpr);
                this._markDirty(2);
              }
            } else if (this._currentFps >= 48) {
              this._lowFpsStreak = 0;
              if (this._currentDpr < nativeCap && renderer?.setPixelRatio) {
                this._currentDpr = nativeCap;
                renderer.setPixelRatio(this._currentDpr);
                this._markDirty(2);
              }
            }
            this._updatePerfHud('Active');
          } else {
            this._lowFpsStreak = 0;
            if (this._currentDpr < nativeCap && renderer?.setPixelRatio) {
              this._currentDpr = nativeCap;
              renderer.setPixelRatio(this._currentDpr);
              this._markDirty(1);
            }
            this._updatePerfHud('Idle');
          }
          this._activeFrames = 0;
          this._fpsWindowStart = now;
        }
      }
      this.animationFrameId = requestAnimationFrame(tick);
    };

    this.animationFrameId = requestAnimationFrame(tick);
  }

  showLoading(msg) {
    if (this.loadingOverlay) this.loadingOverlay.style.display = 'flex';
    if (this.statusDetail) this.statusDetail.textContent = msg || 'Loading…';
    if (this.progressFill) this.progressFill.style.width = '0%';
  }

  hideLoading() {
    if (this.loadingOverlay) this.loadingOverlay.style.display = 'none';
  }

  showError(msg) {
    this.hideLoading();
    if (this.errorOverlay) this.errorOverlay.style.display = 'flex';
    if (this.errorDetail) this.errorDetail.textContent = msg;
  }

  hideError() {
    if (this.errorOverlay) this.errorOverlay.style.display = 'none';
  }

  async dispose() {
    this.isRunning = false;
    this.resetKeyState();
    window.removeEventListener('keydown', this._onKeyDown);
    window.removeEventListener('keyup', this._onKeyUp);
    window.removeEventListener('blur', this._onBlur);
    window.removeEventListener('resize', this._onResize);
    this.viewer?.controls?.removeEventListener?.('change', this._onControlsChange);
    if (this.perfEl) this.perfEl.textContent = '';

    if (this.animationFrameId) {
      cancelAnimationFrame(this.animationFrameId);
      this.animationFrameId = null;
    }
    if (this.viewer) {
      const oldViewer = this.viewer;
      this.viewer = null;
      try {
        await Promise.resolve(oldViewer.dispose());
      } catch (_) {}
    }
    if (this.container && !this.isRunning) {
      this.container.innerHTML = '';
    }
  }
}
