// Namma Space — 3D Gaussian Splatting Spatial Viewer Engine
import * as GaussianSplats3D from 'https://cdn.jsdelivr.net/npm/@mkkellogg/gaussian-splats-3d@0.4.6/build/gaussian-splats-3d.module.js';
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
    this.onLoaded = options.onLoaded || null;
    this.baseFlySpeed = 2.0;
    this.navData = null;
    this.defaultPois = [];
    this._splatCount = null;
    this._idleFramesRemaining = 0;
    this._activeFrames = 0;
    this._fpsWindowStart = performance.now();
    this._currentFps = null;
    this._onControlsChange = () => this._markDirty(4);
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

      if (this.camerasPath) {
        try {
          const response = await fetch(this._withCacheBust(this.camerasPath));
          if (response.ok) {
            const cd = await response.json();
            if (cd && cd.cameras && cd.cameras.length > 0) {
              const initialIdx = cd.initial ?? Math.floor(cd.cameras.length / 2);
              const cam = cd.cameras[initialIdx] || cd.cameras[0];
              const p = cam.pos, fwd = cam.forward;
              camPos = p;
              camLookAt = [p[0] + fwd[0], p[1] + fwd[1], p[2] + fwd[2]];
              this.baseFlySpeed = this._computeSceneFlySpeed(cd.cameras);

              const nPois = Math.min(6, cd.cameras.length);
              for (let k = 0; k < nPois; k++) {
                const idx = nPois === 1 ? 0 : Math.round((k * (cd.cameras.length - 1)) / (nPois - 1));
                const c = cd.cameras[idx];
                if (!c || !c.pos || !c.forward) continue;
                this.defaultPois.push({
                  id: `poi-${k + 1}`,
                  label: k === 0 ? 'Entry View' : `Viewpoint ${k + 1}`,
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

      if (this.navPath) {
        try {
          const navRes = await fetch(this._withCacheBust(this.navPath));
          if (navRes.ok) {
            const nd = await navRes.json();
            if (nd && nd.bounds && Array.isArray(nd.occupancy_grid)) {
              this.navData = nd;
            }
          }
        } catch (_) {}
      }

      const fmt = this._resolveSceneFormat();
      const isHighDetailSH = fmt === GaussianSplats3D.SceneFormat.Ply || fmt === GaussianSplats3D.SceneFormat.KSplat;

      const viewerOpts = {
        cameraUp: [0, -1, 0],
        selfDrivenMode: true,
        useBuiltInControls: true,
        rootElement: this.container,
        renderMode: GaussianSplats3D.RenderMode.OnChange,
        antialiased: true,
        sphericalHarmonicsDegree: isHighDetailSH ? 2 : 0,
      };

      if (camPos && camLookAt) {
        viewerOpts.initialCameraPosition = camPos;
        viewerOpts.initialCameraLookAt = camLookAt;
      }

      if (this.viewer) {
        try { this.viewer.dispose(); } catch (_) {}
        this.container.innerHTML = '';
      }

      this.viewer = new GaussianSplats3D.Viewer(viewerOpts);

      const sceneOpts = {
        format: fmt,
        splatAlphaRemovalThreshold: 2,
        showLoadingUI: false,
        onProgress: (pct) => {
          if (this.progressFill) this.progressFill.style.width = `${pct}%`;
          if (this.statusDetail) {
            if (pct < 100) {
              const label = fmt === GaussianSplats3D.SceneFormat.Ply ? 'SH2 PLY radiance field' : 'Gaussian records';
              this.statusDetail.textContent = `Streaming ${label}… ${pct.toFixed(0)}%`;
            } else {
              this.statusDetail.textContent = 'Constructing WebAssembly sorting buffers…';
            }
          }
        },
      };
      if (isHighDetailSH) {
        sceneOpts.sphericalHarmonicsDegree = 2;
      }

      const splatUrl = this._withCacheBust(this.scenePath);
      await this.viewer.addSplatScene(splatUrl, sceneOpts);

      this.viewer.start();
      this.viewer.controls?.addEventListener?.('change', this._onControlsChange);
      window.addEventListener('resize', this._onResize);
      this.isRunning = true;
      this.hideLoading();
      this._splatCount = this.viewer.splatMesh?.getSplatCount?.() ?? null;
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

  _updatePerfHud(modeLabel) {
    if (!this.perfEl) return;
    const countPart = this._splatCount ? `${this._splatCount.toLocaleString()} splats` : 'Loading splats';
    const fpsPart = this._currentFps !== null ? `${this._currentFps} FPS` : '-- FPS';
    this.perfEl.textContent = `${countPart} • ${fpsPart} • OnChange (${modeLabel})`;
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
          if (this._activeFrames > 0) {
            this._currentFps = Math.min(240, Math.round((this._activeFrames * 1000) / Math.max(1, now - this._fpsWindowStart)));
            this._updatePerfHud('Active');
          } else {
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

  dispose() {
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
      try { this.viewer.dispose(); } catch (_) {}
      this.viewer = null;
    }
    if (this.container) {
      this.container.innerHTML = '';
    }
  }
}
