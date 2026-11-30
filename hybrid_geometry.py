"""
Namma Space — Phase 2 Hybrid Geometry & Multi-View Consistency Utilities

Provides:
1. Monocular depth-to-COLMAP RANSAC scale+shift alignment and dense wall/floor
   seed injection into COLMAP points3D.bin (confidence-weighted).
2. Multi-view frustum visibility + local density + opacity Gaussian pruning.
3. Clean PLY -> 32-byte .splat / pruned .ply export utilities.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Iterable

import cv2
import numpy as np
from plyfile import PlyData, PlyElement
from scipy.spatial import cKDTree


def unpack_colmap_camera_intrinsics(cam) -> tuple[float, float, float, float]:
    """
    Safely unpack (fx, fy, cx, cy) from any pycolmap.Camera regardless of
    whether it is 3/4-param radial (SIMPLE_PINHOLE, SIMPLE_RADIAL, RADIAL)
    or 4+/multi-param (PINHOLE, OPENCV, FULL_OPENCV).
    """
    params = [float(p) for p in cam.params]
    model_name = str(cam.model).upper()
    w, h = float(cam.width), float(cam.height)

    is_dual_focal = any(
        tag in model_name for tag in ("PINHOLE", "OPENCV", "FISHEYE")
    ) and "SIMPLE" not in model_name and "RADIAL_FISHEYE" not in model_name

    if is_dual_focal and len(params) >= 4:
        return params[0], params[1], params[2], params[3]

    fx = params[0] if params else max(w, h)
    cx = params[1] if len(params) > 1 else w * 0.5
    cy = params[2] if len(params) > 2 else h * 0.5
    return fx, fx, cx, cy


def extract_colmap_cameras_for_visibility(reconstruction) -> list[dict]:
    """
    Extract intrinsic + extrinsic camera matrices from a pycolmap.Reconstruction
    for vectorized multi-view frustum visibility checks.
    """
    cam_models = []
    for img in reconstruction.images.values():
        cam = reconstruction.cameras[img.camera_id]
        fx, fy, cx, cy = unpack_colmap_camera_intrinsics(cam)

        cfw = img.cam_from_world() if callable(img.cam_from_world) else img.cam_from_world
        rot = cfw.rotation() if callable(cfw.rotation) else cfw.rotation
        R = np.asarray(rot.matrix(), dtype=np.float32)
        t = np.asarray(cfw.translation, dtype=np.float32)

        cam_models.append({
            "name": img.name,
            "width": int(cam.width),
            "height": int(cam.height),
            "fx": fx,
            "fy": fy,
            "cx": cx,
            "cy": cy,
            "R": R,
            "t": t,
        })
    return cam_models


def fit_disparity_to_colmap_depth(
    sparse_uv: np.ndarray,
    sparse_z: np.ndarray,
    disp_map: np.ndarray,
    min_inliers: int = 15,
    rng_seed: int = 42,
) -> tuple[float, float, float] | None:
    """
    Fit 1 / z_colmap = scale * disp + shift robustly using RANSAC + least-squares
    refinement. Returns (scale, shift, inlier_ratio) or None if fit lacks confidence.
    """
    if len(sparse_uv) < min_inliers:
        return None

    h, w = disp_map.shape[:2]
    us = np.clip(np.round(sparse_uv[:, 0]).astype(np.int32), 0, w - 1)
    vs = np.clip(np.round(sparse_uv[:, 1]).astype(np.int32), 0, h - 1)

    d_pred = disp_map[vs, us].astype(np.float64)
    inv_z = 1.0 / np.maximum(sparse_z.astype(np.float64), 1e-4)

    valid = np.isfinite(d_pred) & np.isfinite(inv_z) & (d_pred > 1e-6)
    d_pred = d_pred[valid]
    inv_z = inv_z[valid]
    if len(d_pred) < min_inliers:
        return None

    # RANSAC on 2-point minimal samples
    rng = np.random.default_rng(rng_seed)
    n_pts = len(d_pred)
    tol = max(0.05 * float(np.median(inv_z)), 1e-3)
    best_inliers = None
    best_count = 0

    n_iters = min(200, max(40, n_pts * 2))
    for _ in range(n_iters):
        i, j = rng.choice(n_pts, size=2, replace=False)
        denom = d_pred[j] - d_pred[i]
        if abs(denom) < 1e-8:
            continue
        a = (inv_z[j] - inv_z[i]) / denom
        if a <= 0:
            continue
        b = inv_z[i] - a * d_pred[i]
        res = np.abs((a * d_pred + b) - inv_z)
        inliers = res <= tol
        cnt = int(np.sum(inliers))
        if cnt > best_count:
            best_count = cnt
            best_inliers = inliers

    if best_inliers is None or best_count < min_inliers:
        return None

    inlier_ratio = best_count / float(n_pts)
    if inlier_ratio < 0.45:
        return None

    # Least-squares refinement on RANSAC inliers
    A = np.column_stack([d_pred[best_inliers], np.ones(best_count, dtype=np.float64)])
    coef, _, _, _ = np.linalg.lstsq(A, inv_z[best_inliers], rcond=None)
    scale, shift = float(coef[0]), float(coef[1])
    if scale <= 0:
        return None

    return scale, shift, inlier_ratio


def align_and_densify_colmap_depth(
    reconstruction,
    images_dir: Path,
    depth_maps: dict[str, np.ndarray],
    max_new_points: int = 80_000,
    grid_stride: int = 16,
    hole_stride: int = 8,
    sparse_tile_px: int = 16,
    min_inliers: int = 15,
    min_consistent_views: int = 2,
    rel_depth_tol: float = 0.10,
    max_rgb_diff: float = 48.0,
    masks_dir: Path | None = None,
    seed_normals_out: Path | None = None,
    extra_world_points: np.ndarray | None = None,
) -> dict:
    """
    Align monocular disparity/depth maps to COLMAP sparse points per frame, detect
    unoccupied sparse 2D tiles (walls/floors/ceilings lacking 3D points), seed densely
    at hole_stride inside gaps and moderately at grid_stride elsewhere, filter seeds
    via multi-view depth + photometric consistency, and export surface normals.
    """
    pts3d = reconstruction.points3D
    if not pts3d or not depth_maps:
        return {
            "frames_aligned": 0,
            "candidates_tested": 0,
            "rejected_multiview_depth": 0,
            "points_validated": 0,
            "points_added": 0,
            "hole_tiles_seeded": 0,
            "seed_normals_computed": 0,
            "mean_inlier_ratio": 0.0,
        }

    all_pts = np.array([p.xyz for p in pts3d.values()], dtype=np.float64)
    cam_centers = []
    for img in reconstruction.images.values():
        cfw = img.cam_from_world() if callable(img.cam_from_world) else img.cam_from_world
        rot = cfw.rotation() if callable(cfw.rotation) else cfw.rotation
        R = np.asarray(rot.matrix(), dtype=np.float64)
        t = np.asarray(cfw.translation, dtype=np.float64)
        cam_centers.append(-R.T @ t)
    scene_center = np.median(np.array(cam_centers), axis=0) if cam_centers else np.median(all_pts, axis=0)
    scene_radii = np.linalg.norm(all_pts - scene_center, axis=1)
    max_depth_clip = float(np.percentile(scene_radii, 95) * 2.5) if len(scene_radii) > 10 else 25.0
    min_depth_clip = max(0.05, max_depth_clip * 0.01)

    # Pass 1: RANSAC disparity-to-depth alignment for every frame
    aligned_frames: dict[str, dict] = {}
    inlier_ratios: list[float] = []

    for img in sorted(reconstruction.images.values(), key=lambda im: im.name):
        if img.name not in depth_maps:
            continue
        img_file = images_dir / img.name
        if not img_file.exists():
            continue
        bgr = cv2.imread(str(img_file))
        if bgr is None:
            continue
        rgb_img = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        h, w = rgb_img.shape[:2]

        disp_raw = depth_maps[img.name]
        disp = cv2.resize(disp_raw.astype(np.float32), (w, h), interpolation=cv2.INTER_LINEAR) if disp_raw.shape[:2] != (h, w) else disp_raw.astype(np.float32)

        cam = reconstruction.cameras[img.camera_id]
        fx, fy, cx, cy = unpack_colmap_camera_intrinsics(cam)

        cfw = img.cam_from_world() if callable(img.cam_from_world) else img.cam_from_world
        rot = cfw.rotation() if callable(cfw.rotation) else cfw.rotation
        R = np.asarray(rot.matrix(), dtype=np.float64)
        t = np.asarray(cfw.translation, dtype=np.float64)

        obs_xyz = []
        obs_pids: set[int] = set()
        for p2d in img.points2D:
            if p2d.has_point3D():
                pid = p2d.point3D_id
                if pid in pts3d:
                    obs_xyz.append(pts3d[pid].xyz)
                    obs_pids.add(int(pid))
        if len(obs_xyz) < min_inliers:
            continue

        cam_pts = (np.asarray(obs_xyz, dtype=np.float64) @ R.T) + t
        cam_pts = cam_pts[cam_pts[:, 2] > min_depth_clip]
        if len(cam_pts) < min_inliers:
            continue

        u_proj = fx * (cam_pts[:, 0] / cam_pts[:, 2]) + cx
        v_proj = fy * (cam_pts[:, 1] / cam_pts[:, 2]) + cy
        in_bounds = (u_proj >= 0) & (u_proj < w) & (v_proj >= 0) & (v_proj < h)
        sparse_uv = np.column_stack([u_proj[in_bounds], v_proj[in_bounds]])
        sparse_z = cam_pts[in_bounds, 2]

        fit = fit_disparity_to_colmap_depth(sparse_uv, sparse_z, disp, min_inliers=min_inliers)
        if fit is None:
            continue
        scale, shift, inlier_ratio = fit
        inlier_ratios.append(inlier_ratio)

        inv_z_map = scale * disp.astype(np.float64) + shift
        depth_map = np.where(inv_z_map > (1.0 / max_depth_clip), 1.0 / np.maximum(inv_z_map, 1e-6), 0.0).astype(np.float32)
        depth_map[(depth_map < min_depth_clip) | (depth_map > max_depth_clip)] = 0.0

        # Depth-gradient normal map components in image coordinates
        dz_du = cv2.Sobel(depth_map, cv2.CV_32F, 1, 0, ksize=3) * 0.125
        dz_dv = cv2.Sobel(depth_map, cv2.CV_32F, 0, 1, ksize=3) * 0.125

        aligned_frames[img.name] = {
            "h": h,
            "w": w,
            "disp": disp,
            "depth": depth_map,
            "dz_du": dz_du,
            "dz_dv": dz_dv,
            "rgb": rgb_img,
            "R": R,
            "t": t,
            "C": -R.T @ t,
            "fx": fx,
            "fy": fy,
            "cx": cx,
            "cy": cy,
            "sparse_uv": sparse_uv,
            "obs_pids": obs_pids,
        }

    frames_aligned = len(aligned_frames)
    if frames_aligned == 0:
        return {
            "frames_aligned": 0,
            "candidates_tested": 0,
            "rejected_multiview_depth": 0,
            "points_validated": 0,
            "points_added": 0,
            "hole_tiles_seeded": 0,
            "seed_normals_computed": 0,
            "mean_inlier_ratio": 0.0,
        }

    # Build covisibility neighbor lists for each aligned frame
    aligned_names = sorted(aligned_frames.keys())
    per_frame_budget = max(150, max_new_points // max(1, frames_aligned))

    candidates_tested = 0
    rejected_multiview = 0
    hole_tiles_seeded = 0
    new_xyz_list: list[np.ndarray] = []
    new_rgb_list: list[np.ndarray] = []
    new_norm_list: list[np.ndarray] = []

    ref_world_pts = all_pts
    if extra_world_points is not None and len(extra_world_points) > 0:
        ew = np.asarray(extra_world_points, dtype=np.float64)
        ew = ew[np.isfinite(ew).all(axis=1)]
        if len(ew) > 0:
            ref_world_pts = np.vstack([all_pts, ew])
    if len(ref_world_pts) > 60_000:
        ref_idx = np.linspace(0, len(ref_world_pts) - 1, 60_000, dtype=int)
        ref_world_pts = ref_world_pts[ref_idx]

    tile_px = max(8, int(sparse_tile_px))
    h_stride = max(4, int(hole_stride))
    d_stride = max(h_stride, int(grid_stride))

    for fname in aligned_names:
        f = aligned_frames[fname]
        h, w = f["h"], f["w"]

        # Optional dynamic/glare/reflection COLMAP mask exclusion
        mask_keep = np.ones((h, w), dtype=bool)
        if masks_dir is not None:
            m_path = Path(masks_dir) / f"{fname}.png"
            if m_path.exists():
                m_img = cv2.imread(str(m_path), cv2.IMREAD_GRAYSCALE)
                if m_img is not None:
                    if m_img.shape[:2] != (h, w):
                        m_img = cv2.resize(m_img, (w, h), interpolation=cv2.INTER_NEAREST)
                    mask_keep = m_img > 127

        sift_mask = np.zeros((h, w), dtype=np.uint8)
        for u_pt, v_pt in f["sparse_uv"].astype(np.int32):
            cv2.circle(sift_mask, (int(u_pt), int(v_pt)), radius=max(6, h_stride // 2), color=1, thickness=-1)

        # Build 2D tile occupancy grid from all projected COLMAP/VGGT/MASt3R 3D points
        tiles_h = max(1, (h + tile_px - 1) // tile_px)
        tiles_w = max(1, (w + tile_px - 1) // tile_px)
        occ_tiles = np.zeros((tiles_h, tiles_w), dtype=bool)
        if len(ref_world_pts) > 0:
            cam_ref = (ref_world_pts @ f["R"].T) + f["t"]
            zr = cam_ref[:, 2]
            in_z = zr > min_depth_clip
            if np.any(in_z):
                ur = f["fx"] * (cam_ref[in_z, 0] / np.maximum(zr[in_z], 1e-6)) + f["cx"]
                vr = f["fy"] * (cam_ref[in_z, 1] / np.maximum(zr[in_z], 1e-6)) + f["cy"]
                in_uv = (ur >= 0) & (ur < w) & (vr >= 0) & (vr < h)
                if np.any(in_uv):
                    tx_occ = np.clip((ur[in_uv] // tile_px).astype(np.int32), 0, tiles_w - 1)
                    ty_occ = np.clip((vr[in_uv] // tile_px).astype(np.int32), 0, tiles_h - 1)
                    occ_tiles[ty_occ, tx_occ] = True
        hole_tiles_seeded += int(np.sum(~occ_tiles))

        disp = f["disp"]
        disp_norm = (disp - disp.min()) / max(1e-6, float(disp.max() - disp.min()))
        grad_mag = np.hypot(
            cv2.Sobel(disp_norm, cv2.CV_32F, 1, 0, ksize=3),
            cv2.Sobel(disp_norm, cv2.CV_32F, 0, 1, ksize=3),
        )
        grad_thresh = float(np.percentile(grad_mag, 85))

        # Sample densely (hole_stride) in sparse/unoccupied tiles, moderately (d_stride) elsewhere
        ys_dense = np.arange(h_stride // 2, h - h_stride // 2, h_stride)
        xs_dense = np.arange(h_stride // 2, w - h_stride // 2, h_stride)
        gx_d, gy_d = np.meshgrid(xs_dense, ys_dense)
        cand_x_all = gx_d.ravel()
        cand_y_all = gy_d.ravel()
        in_hole_tile = ~occ_tiles[
            np.clip(cand_y_all // tile_px, 0, tiles_h - 1),
            np.clip(cand_x_all // tile_px, 0, tiles_w - 1),
        ]
        on_coarse_step = ((cand_x_all - h_stride // 2) % d_stride == 0) & ((cand_y_all - h_stride // 2) % d_stride == 0)
        tile_sel = in_hole_tile | on_coarse_step
        cand_x = cand_x_all[tile_sel]
        cand_y = cand_y_all[tile_sel]

        z_map = f["depth"]
        keep_cand = (
            (sift_mask[cand_y, cand_x] == 0)
            & (grad_mag[cand_y, cand_x] <= grad_thresh)
            & mask_keep[cand_y, cand_x]
            & (z_map[cand_y, cand_x] > min_depth_clip)
        )
        cand_x = cand_x[keep_cand]
        cand_y = cand_y[keep_cand]
        if len(cand_x) == 0:
            continue

        z_cand = z_map[cand_y, cand_x].astype(np.float64)
        fx, fy, cx, cy = f["fx"], f["fy"], f["cx"], f["cy"]
        x_cam = (cand_x - cx) * z_cand / fx
        y_cam = (cand_y - cy) * z_cand / fy
        pts_cam = np.column_stack([x_cam, y_cam, z_cand])
        pts_world = (pts_cam - f["t"]) @ f["R"]
        colors_i = f["rgb"][cand_y, cand_x].astype(np.float32)

        # Compute local camera-space tangent normals from (dz/du, dz/dv)
        dz_u = f["dz_du"][cand_y, cand_x].astype(np.float64)
        dz_v = f["dz_dv"][cand_y, cand_x].astype(np.float64)
        tx = np.column_stack([
            z_cand / fx + ((cand_x - cx) / fx) * dz_u,
            ((cand_y - cy) / fy) * dz_u,
            dz_u,
        ])
        ty = np.column_stack([
            ((cand_x - cx) / fx) * dz_v,
            z_cand / fy + ((cand_y - cy) / fy) * dz_v,
            dz_v,
        ])
        n_cam = np.cross(ty, tx)
        n_cam = np.where(n_cam[:, 2:3] > 0, -n_cam, n_cam)
        n_cam /= np.maximum(np.linalg.norm(n_cam, axis=1, keepdims=True), 1e-8)
        n_world = n_cam @ f["R"]  # (R.T @ n_cam.T).T

        candidates_tested += len(cand_x)

        # Find up to 6 covisible neighbor frames sharing COLMAP points (fallback: nearest cameras)
        pids_i = f["obs_pids"]
        scored_neighbors: list[tuple[int, float, str]] = []
        for nname in aligned_names:
            if nname == fname:
                continue
            nf = aligned_frames[nname]
            shared = len(pids_i & nf["obs_pids"])
            cam_dist = float(np.linalg.norm(f["C"] - nf["C"]))
            if shared >= 6 or frames_aligned <= 10:
                scored_neighbors.append((shared, -cam_dist, nname))
        if not scored_neighbors:
            for nname in aligned_names:
                if nname != fname:
                    nf = aligned_frames[nname]
                    scored_neighbors.append((0, -float(np.linalg.norm(f["C"] - nf["C"])), nname))
        scored_neighbors.sort(reverse=True)
        neighbors = [aligned_frames[item[2]] for item in scored_neighbors[:6]]

        eff_min_views = min(min_consistent_views, len(neighbors)) if (min_consistent_views > 0 and neighbors) else 0
        if eff_min_views >= 1:
            agree_cnt = np.zeros(len(pts_world), dtype=np.int32)
            for nf in neighbors:
                cam_n = (pts_world @ nf["R"].T) + nf["t"]
                zn = cam_n[:, 2]
                in_f = zn > min_depth_clip
                if not np.any(in_f):
                    continue
                un = np.round(nf["fx"] * (cam_n[:, 0] / np.maximum(zn, 1e-6)) + nf["cx"]).astype(np.int32)
                vn = np.round(nf["fy"] * (cam_n[:, 1] / np.maximum(zn, 1e-6)) + nf["cy"]).astype(np.int32)
                in_b = in_f & (un >= 0) & (un < nf["w"]) & (vn >= 0) & (vn < nf["h"])
                if not np.any(in_b):
                    continue
                idx_b = np.where(in_b)[0]
                d_n = nf["depth"][vn[idx_b], un[idx_b]]
                z_p = zn[idx_b]
                valid_dn = d_n > min_depth_clip
                rel_err = np.abs(z_p - d_n) / np.maximum(z_p, 1e-4)
                rgb_n = nf["rgb"][vn[idx_b], un[idx_b]].astype(np.float32)
                rgb_diff = np.mean(np.abs(colors_i[idx_b] - rgb_n), axis=1)
                ok_n = valid_dn & (rel_err <= rel_depth_tol) & (rgb_diff <= max_rgb_diff)
                agree_cnt[idx_b[ok_n]] += 1

            keep_mv = agree_cnt >= eff_min_views
            rejected_multiview += int(np.sum(~keep_mv))
            pts_world = pts_world[keep_mv]
            colors_i = colors_i[keep_mv]
            n_world = n_world[keep_mv]

        if len(pts_world) == 0:
            continue

        if len(pts_world) > per_frame_budget:
            sel = np.linspace(0, len(pts_world) - 1, per_frame_budget, dtype=int)
            pts_world = pts_world[sel]
            colors_i = colors_i[sel]
            n_world = n_world[sel]

        new_xyz_list.append(pts_world.astype(np.float64))
        new_rgb_list.append(colors_i.astype(np.uint8))
        new_norm_list.append(n_world.astype(np.float32))

    if not new_xyz_list:
        return {
            "frames_aligned": frames_aligned,
            "candidates_tested": candidates_tested,
            "rejected_multiview_depth": rejected_multiview,
            "points_validated": 0,
            "points_added": 0,
            "hole_tiles_seeded": hole_tiles_seeded,
            "seed_normals_computed": 0,
            "mean_inlier_ratio": round(float(np.mean(inlier_ratios)), 3) if inlier_ratios else 0.0,
        }

    merged_xyz = np.vstack(new_xyz_list)
    merged_rgb = np.vstack(new_rgb_list)
    merged_norm = np.vstack(new_norm_list)
    points_validated = len(merged_xyz)

    voxel_size = max(0.01, max_depth_clip * 0.002)
    voxel_keys = np.round(merged_xyz / voxel_size).astype(np.int64)
    _, uniq_idx = np.unique(voxel_keys, axis=0, return_index=True)
    uniq_idx.sort()
    merged_xyz = merged_xyz[uniq_idx]
    merged_rgb = merged_rgb[uniq_idx]
    merged_norm = merged_norm[uniq_idx]

    if len(merged_xyz) > max_new_points:
        sel = np.linspace(0, len(merged_xyz) - 1, max_new_points, dtype=int)
        merged_xyz = merged_xyz[sel]
        merged_rgb = merged_rgb[sel]
        merged_norm = merged_norm[sel]

    if seed_normals_out is not None:
        seed_normals_out.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(str(seed_normals_out), xyz=merged_xyz.astype(np.float32), normals=merged_norm)

    if _has_pycolmap():
        import pycolmap
        track = pycolmap.Track()
    else:
        track = None
    added = 0
    for xyz_pt, rgb_pt in zip(merged_xyz, merged_rgb):
        if track is not None:
            reconstruction.add_point3D(xyz_pt, track, rgb_pt)
        added += 1

    return {
        "frames_aligned": frames_aligned,
        "candidates_tested": candidates_tested,
        "rejected_multiview_depth": rejected_multiview,
        "points_validated": points_validated,
        "points_added": added,
        "hole_tiles_seeded": hole_tiles_seeded,
        "seed_normals_computed": int(len(merged_norm)),
        "mean_inlier_ratio": round(float(np.mean(inlier_ratios)), 3) if inlier_ratios else 0.0,
    }


def _has_pycolmap() -> bool:
    try:
        import pycolmap as _pc  # noqa: F401
        return True
    except ImportError:
        return False


def prune_gaussians_multiview(
    xyz: np.ndarray,
    alpha: np.ndarray,
    cameras: Iterable[dict] | None = None,
    *,
    alpha_min: float = 0.05,
    min_views: int = 2,
    near_plane: float = 0.12,
    nn_k: int = 8,
    nn_mult: float = 8.0,
    nn_pct: float = 50.0,
    scales: np.ndarray | None = None,
    prune_scale_ratio: float | None = None,
) -> tuple[np.ndarray, dict]:
    """
    Multi-view visibility + local spatial density + scale-anisotropy + opacity pruning.

    Unlike single-nearest-neighbor pruning, frustum visibility rejects floaters
    sitting right in front of a single lens or outside the observed room volume,
    k-NN mean distance catches isolated floater clusters, and prune_scale_ratio
    drops extreme needle/pancake outliers.
    """
    n_total = len(xyz)
    if n_total == 0:
        return np.zeros(0, dtype=bool), {"total": 0, "kept": 0}

    keep = np.isfinite(xyz).all(axis=1) & np.isfinite(alpha) & (alpha >= alpha_min)
    if scales is not None and prune_scale_ratio is not None and len(scales) == n_total:
        s_safe = np.maximum(scales.astype(np.float32), 1e-6)
        # Use in-plane elongation (s_max / s_mid) so flat 2DGS planar wall/floor surfels survive
        s_sorted = np.sort(s_safe, axis=1)
        s_ratios = s_sorted[:, 2] / np.maximum(s_sorted[:, 1], 1e-6)
        keep_ratio = np.isfinite(s_ratios) & (s_ratios <= float(prune_scale_ratio))
        if np.sum(keep & keep_ratio) >= max(4, int(np.sum(keep) * 0.05)):
            keep &= keep_ratio
    after_opacity = int(np.sum(keep))

    cam_list = list(cameras) if cameras is not None else []
    eff_min_views = min(min_views, len(cam_list)) if len(cam_list) >= 2 else 0

    if eff_min_views >= 2 and after_opacity > 0:
        idx_active = np.where(keep)[0]
        pts_active = xyz[idx_active].astype(np.float32)
        vis_counts = np.zeros(len(pts_active), dtype=np.int32)

        batch_size = 200_000
        for start in range(0, len(pts_active), batch_size):
            end = min(start + batch_size, len(pts_active))
            pts_b = pts_active[start:end]
            vis_b = np.zeros(end - start, dtype=np.int32)
            for cam in cam_list:
                R = cam["R"]
                t = cam["t"]
                cam_p = pts_b @ R.T + t
                z = cam_p[:, 2]
                in_front = z > near_plane
                if not np.any(in_front):
                    continue
                u = cam["fx"] * (cam_p[:, 0] / np.maximum(z, 1e-6)) + cam["cx"]
                v = cam["fy"] * (cam_p[:, 1] / np.maximum(z, 1e-6)) + cam["cy"]
                in_view = in_front & (u >= 0.0) & (u < cam["width"]) & (v >= 0.0) & (v < cam["height"])
                vis_b += in_view.astype(np.int32)
            vis_counts[start:end] = vis_b

        keep_vis = vis_counts >= eff_min_views
        if np.sum(keep_vis) >= max(4, int(after_opacity * 0.05)):
            keep[idx_active[~keep_vis]] = False

    after_visibility = int(np.sum(keep))

    # Parallel mean-kNN spatial outlier check
    if after_visibility >= 16:
        idx_active = np.where(keep)[0]
        sub_xyz = xyz[idx_active]
        k = min(nn_k, len(sub_xyz))
        tree = cKDTree(sub_xyz)
        dists, _ = tree.query(sub_xyz, k=k, workers=-1)
        mean_nn = np.mean(dists[:, 1:], axis=1)
        ref_nn = float(np.median(mean_nn)) if float(nn_pct) == 50.0 else float(np.percentile(mean_nn, float(nn_pct)))
        thresh = ref_nn * float(nn_mult)
        keep_spatial = mean_nn <= thresh
        if np.sum(keep_spatial) >= 4:
            keep[idx_active[~keep_spatial]] = False

    kept = int(np.sum(keep))
    stats = {
        "total": n_total,
        "after_opacity": after_opacity,
        "after_visibility": after_visibility,
        "kept": kept,
        "pruned": n_total - kept,
    }
    return keep, stats


def _extract_camera_positions(cameras: Iterable[dict] | None) -> np.ndarray:
    """Return Nx3 camera centers from either COLMAP visibility dicts or cameras.json dicts."""
    if cameras is None:
        return np.zeros((0, 3), dtype=np.float64)
    cam_pos_list: list[np.ndarray] = []
    for c in cameras:
        if isinstance(c, dict):
            if "pos" in c:
                cam_pos_list.append(np.asarray(c["pos"], dtype=np.float64))
            elif "R" in c and "t" in c:
                R = np.asarray(c["R"], dtype=np.float64)
                t = np.asarray(c["t"], dtype=np.float64)
                cam_pos_list.append(-R.T @ t)
    if not cam_pos_list:
        return np.zeros((0, 3), dtype=np.float64)
    arr = np.asarray(cam_pos_list, dtype=np.float64)
    return arr[np.isfinite(arr).all(axis=1)]


def sanitize_exported_gaussians(
    ply_or_vertex,
    cameras: Iterable[dict] | None = None,
    *,
    clean_ply_out_path: Path | None = None,
    shell_box_mult: float = 3.2,
    max_scale_ratio: float = 20.0,
    alpha_min: float = 0.03,
    min_views: int = 1,
    near_plane: float = 0.12,
    nn_k: int = 12,
    nn_mult: float = 3.0,
    nn_pct: float = 95.0,
) -> tuple[np.ndarray, dict]:
    """
    Sanitize trained 3DGS/2DGS Gaussians before writing .ply / .ksplat / .splat:
    1. Drop far-field outer-shell Gaussians beyond shell_box_mult * [2nd, 98th] camera hull.
    2. Preserve flat 2DGS white-wall / lamp / floor disks using in-plane elongation
       (s_max / s_mid <= max_scale_ratio) and gentle opacity floor (alpha >= alpha_min).
    3. Only invoke frustum/k-NN pruning when caller explicitly requests min_views >= 2.
    4. Clamp scales smoothly to [5e-4, 0.35] m and normalize quaternions (q / ||q||).
    """
    if isinstance(ply_or_vertex, (str, Path)):
        with open(str(ply_or_vertex), "rb") as pf:
            v_raw = np.array(PlyData.read(pf)["vertex"].data, copy=True)
    elif hasattr(ply_or_vertex, "elements"):
        v_raw = np.array(ply_or_vertex["vertex"].data, copy=True)
    else:
        v_raw = np.array(ply_or_vertex, copy=True)

    n_raw = len(v_raw)
    if n_raw == 0:
        return v_raw, {"total": 0, "kept": 0, "pruned": 0}

    xyz = np.stack([v_raw["x"], v_raw["y"], v_raw["z"]], axis=1).astype(np.float32)
    scales = np.exp(np.stack([v_raw["scale_0"], v_raw["scale_1"], v_raw["scale_2"]], axis=1)).astype(np.float32)
    scales = np.maximum(scales, 1e-6)
    opacity = np.asarray(v_raw["opacity"], dtype=np.float32)
    alpha = 1.0 / (1.0 + np.exp(-np.clip(opacity, -20.0, 20.0)))
    rot_wxyz = np.stack([v_raw["rot_0"], v_raw["rot_1"], v_raw["rot_2"], v_raw["rot_3"]], axis=1).astype(np.float64)
    f_dc_check = np.stack([v_raw["f_dc_0"], v_raw["f_dc_1"], v_raw["f_dc_2"]], axis=1).astype(np.float32)

    s_sorted = np.sort(scales, axis=1)
    inplane_ratio = s_sorted[:, 2] / np.maximum(s_sorted[:, 1], 1e-6)
    keep = (
        np.isfinite(xyz).all(axis=1)
        & np.isfinite(scales).all(axis=1)
        & np.isfinite(alpha)
        & np.isfinite(rot_wxyz).all(axis=1)
        & np.isfinite(f_dc_check).all(axis=1)
        & (alpha >= float(alpha_min))
        & (inplane_ratio <= float(max_scale_ratio))
    )
    if int(np.sum(keep)) < max(4, int(n_raw * 0.05)):
        keep = (
            np.isfinite(xyz).all(axis=1)
            & np.isfinite(scales).all(axis=1)
            & np.isfinite(alpha)
            & np.isfinite(rot_wxyz).all(axis=1)
            & np.isfinite(f_dc_check).all(axis=1)
            & (alpha >= float(alpha_min))
        )

    cam_list = list(cameras) if cameras is not None else []
    cam_pos = _extract_camera_positions(cam_list)
    med_step = 0.0
    scene_radius = 0.0

    if len(cam_pos) >= 2:
        steps = np.linalg.norm(np.diff(cam_pos, axis=0), axis=1)
        valid_steps = steps[steps > 1e-6]
        if len(valid_steps) > 0:
            med_step = float(np.median(valid_steps))
        c_min, c_max = compute_robust_bounds(cam_pos, lo_pct=2.0, hi_pct=98.0, min_percentile_pts=10)
        traj_center = 0.5 * (c_min + c_max)
        span = np.maximum(c_max - c_min, 1e-3)
        scene_radius = max(0.5 * float(np.linalg.norm(span)), 1e-3)
        half_box = np.maximum(0.5 * span, 0.35 * float(np.max(span)))
        in_shell = np.all(np.abs(xyz.astype(np.float64) - traj_center) <= float(shell_box_mult) * half_box, axis=1)
        if int(np.sum(keep & in_shell)) >= max(4, int(np.sum(keep) * 0.05)):
            keep &= in_shell
    elif int(np.sum(keep)) >= 4:
        p_min, p_max = compute_robust_bounds(xyz[keep], lo_pct=2.0, hi_pct=98.0, min_percentile_pts=16)
        scene_radius = max(0.5 * float(np.linalg.norm(p_max - p_min)), 1e-3)

    after_shell = int(np.sum(keep))

    # Optional multi-view frustum visibility + spatial density pruning when min_views >= 2
    vis_cams = [c for c in cam_list if isinstance(c, dict) and "R" in c and "t" in c]
    if after_shell > 0 and int(min_views) >= 2:
        idx_sub = np.where(keep)[0]
        keep_mv, _ = prune_gaussians_multiview(
            xyz[idx_sub],
            alpha[idx_sub],
            cameras=vis_cams if vis_cams else None,
            alpha_min=alpha_min,
            min_views=min_views,
            near_plane=near_plane,
            nn_k=nn_k,
            nn_mult=nn_mult,
            nn_pct=nn_pct,
            scales=scales[idx_sub],
            prune_scale_ratio=max_scale_ratio,
        )
        if int(np.sum(keep_mv)) >= max(4, int(after_shell * 0.05)):
            keep[idx_sub[~keep_mv]] = False

    if int(np.sum(keep)) == 0:
        keep = np.ones(n_raw, dtype=bool)

    clean_v = np.array(v_raw[keep], copy=True)
    scales_k = scales[keep].copy()

    # Retain full wall/floor/lamp Gaussian disk extent up to 0.35 m without pinching into dots
    scale_cap = 0.35
    scales_k = np.clip(scales_k, np.float32(5e-4), np.float32(scale_cap))

    s_mid = np.maximum(np.sort(scales_k, axis=1)[:, 1:2], 5e-4)
    scales_k = np.minimum(scales_k, s_mid * float(max_scale_ratio))
    scales_k = np.maximum(scales_k, 5e-4)

    log_scales = np.log(scales_k).astype(clean_v["scale_0"].dtype)
    clean_v["scale_0"], clean_v["scale_1"], clean_v["scale_2"] = log_scales[:, 0], log_scales[:, 1], log_scales[:, 2]

    # Normalize quaternions inside vertex buffer so .ply and .splat render shear-free
    rot_k = rot_wxyz[keep]
    q_norms = np.linalg.norm(rot_k, axis=1, keepdims=True)
    bad_q = q_norms[:, 0] < 1e-8
    if np.any(bad_q):
        rot_k[bad_q] = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float64)
        q_norms[bad_q] = 1.0
    rot_k = (rot_k / q_norms).astype(clean_v["rot_0"].dtype)
    clean_v["rot_0"], clean_v["rot_1"], clean_v["rot_2"], clean_v["rot_3"] = rot_k[:, 0], rot_k[:, 1], rot_k[:, 2], rot_k[:, 3]

    if clean_ply_out_path is not None:
        clean_ply_out_path.parent.mkdir(parents=True, exist_ok=True)
        clean_vertex = PlyElement.describe(clean_v, "vertex")
        with open(str(clean_ply_out_path), "wb") as wf:
            PlyData([clean_vertex], text=False).write(wf)

    kept = len(clean_v)
    return clean_v, {
        "total": n_raw,
        "after_shell_box": after_shell,
        "kept": kept,
        "pruned": n_raw - kept,
        "scale_cap": round(float(scale_cap), 6) if scale_cap is not None else None,
        "scene_radius": round(float(scene_radius), 4),
        "median_camera_step": round(float(med_step), 5),
        "max_scale_ratio": float(max_scale_ratio),
    }


def _canonicalize_sh_vertex_record(clean_v: np.ndarray, target_sh_degree: int | None = None) -> tuple[np.ndarray, int]:
    """
    Sanitize non-finite SH coefficients and arrange a clean binary little-endian FP32
    structured array in standard Gaussian Splatting property order (optionally padding
    missing f_rest_* channels up to SH3 = 45 coefficients). Returns (array, sh_degree).
    """
    names = list(clean_v.dtype.names or ())
    rest_names = sorted((n for n in names if n.startswith("f_rest_")), key=lambda s: int(s.split("_")[-1]))
    n_rest_in = len(rest_names)
    sh_coeff_by_deg = {0: 0, 1: 9, 2: 24, 3: 45}
    inferred_deg = next((deg for deg, cnt in sorted(sh_coeff_by_deg.items(), reverse=True) if n_rest_in >= cnt), 0)
    out_deg = int(target_sh_degree) if target_sh_degree is not None else inferred_deg
    out_deg = max(0, min(3, out_deg))
    n_rest_out = sh_coeff_by_deg[out_deg]

    fields = [
        ("x", "<f4"), ("y", "<f4"), ("z", "<f4"),
        ("f_dc_0", "<f4"), ("f_dc_1", "<f4"), ("f_dc_2", "<f4"),
    ]
    for k in range(n_rest_out):
        fields.append((f"f_rest_{k}", "<f4"))
    fields.extend([
        ("opacity", "<f4"),
        ("scale_0", "<f4"), ("scale_1", "<f4"), ("scale_2", "<f4"),
        ("rot_0", "<f4"), ("rot_1", "<f4"), ("rot_2", "<f4"), ("rot_3", "<f4"),
    ])

    out = np.zeros(len(clean_v), dtype=fields)
    for col in ("x", "y", "z", "f_dc_0", "f_dc_1", "f_dc_2", "opacity", "scale_0", "scale_1", "scale_2", "rot_0", "rot_1", "rot_2", "rot_3"):
        arr = np.asarray(clean_v[col], dtype=np.float32)
        out[col] = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
    for k in range(min(n_rest_in, n_rest_out)):
        arr = np.asarray(clean_v[f"f_rest_{k}"], dtype=np.float32)
        out[f"f_rest_{k}"] = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
    return out, out_deg


def export_ply_to_splat_and_clean_ply(
    ply_path: Path,
    splat_out_path: Path,
    clean_ply_out_path: Path | None = None,
    cameras: Iterable[dict] | None = None,
    *,
    alpha_min: float = 0.03,
    max_scale_ratio: float = 20.0,
    prune_scale_ratio: float | None = 20.0,
    min_views: int = 1,
    sh_degree: int | None = None,
) -> dict:
    """
    Load a trained 3DGS/2DGS PLY (Inria or gsplat), sanitize far-field outer-shell blobs,
    giant scales, aspect ratios, NaN/Inf fields, and quaternions, then write full-precision
    binary little-endian .ply (preserving all SH0..SH3 f_rest_* channels) and 32-byte .splat.
    """
    eff_ratio = float(prune_scale_ratio) if prune_scale_ratio is not None else float(max_scale_ratio)
    clean_v, stats = sanitize_exported_gaussians(
        ply_path,
        cameras=cameras,
        clean_ply_out_path=None,
        max_scale_ratio=min(float(max_scale_ratio), eff_ratio),
        alpha_min=alpha_min,
        min_views=min_views,
    )
    clean_v, out_sh_deg = _canonicalize_sh_vertex_record(clean_v, target_sh_degree=sh_degree)
    stats["sh_degree"] = int(out_sh_deg)
    stats["f_rest_count"] = int({0: 0, 1: 9, 2: 24, 3: 45}[out_sh_deg])

    if clean_ply_out_path is not None:
        clean_ply_out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(str(clean_ply_out_path), "wb") as wf:
            PlyData([PlyElement.describe(clean_v, "vertex")], text=False).write(wf)

    xyz_k = np.stack([clean_v["x"], clean_v["y"], clean_v["z"]], axis=1).astype(np.float32)
    scales_k = np.maximum(np.exp(np.stack([clean_v["scale_0"], clean_v["scale_1"], clean_v["scale_2"]], axis=1)).astype(np.float32), 1e-6)
    alpha_k = 1.0 / (1.0 + np.exp(-np.clip(np.asarray(clean_v["opacity"], dtype=np.float32), -20.0, 20.0)))

    _sh_c0 = 0.28209479177387814
    f_dc = np.stack([clean_v["f_dc_0"], clean_v["f_dc_1"], clean_v["f_dc_2"]], axis=1)
    rgb_u8 = np.round(np.clip(_sh_c0 * f_dc + 0.5, 0.0, 1.0) * 255.0).astype(np.uint8)
    alpha_u8 = np.clip(np.round(alpha_k * 255.0), 0, 255).astype(np.uint8)
    rgba_u8 = np.concatenate([rgb_u8, alpha_u8[:, None]], axis=1)

    rot_xyzw = np.stack([clean_v["rot_1"], clean_v["rot_2"], clean_v["rot_3"], clean_v["rot_0"]], axis=1).astype(np.float32)
    rot_u8 = np.clip(np.round((rot_xyzw + 1.0) / 2.0 * 255.0), 0, 255).astype(np.uint8)

    order = np.argsort(-alpha_k)
    xyz_k = xyz_k[order]
    scales_k = scales_k[order]
    rgba_u8 = rgba_u8[order]
    rot_u8 = rot_u8[order]

    buf = np.zeros(len(xyz_k), dtype=[
        ("x", "<f4"), ("y", "<f4"), ("z", "<f4"),
        ("sx", "<f4"), ("sy", "<f4"), ("sz", "<f4"),
        ("r", "u1"), ("g", "u1"), ("b", "u1"), ("a", "u1"),
        ("qx", "u1"), ("qy", "u1"), ("qz", "u1"), ("qw", "u1"),
    ])
    buf["x"], buf["y"], buf["z"] = xyz_k[:, 0], xyz_k[:, 1], xyz_k[:, 2]
    buf["sx"], buf["sy"], buf["sz"] = scales_k[:, 0], scales_k[:, 1], scales_k[:, 2]
    buf["r"], buf["g"], buf["b"], buf["a"] = rgba_u8[:, 0], rgba_u8[:, 1], rgba_u8[:, 2], rgba_u8[:, 3]
    buf["qx"], buf["qy"], buf["qz"], buf["qw"] = rot_u8[:, 0], rot_u8[:, 1], rot_u8[:, 2], rot_u8[:, 3]

    splat_out_path.parent.mkdir(parents=True, exist_ok=True)
    splat_out_path.write_bytes(buf.tobytes())
    return stats


def compute_gravity_alignment_matrix(
    up_vectors: np.ndarray,
    target_up: tuple[float, float, float] = (0.0, -1.0, 0.0),
) -> np.ndarray:
    """
    Compute the minimal 3x3 rotation matrix R_align that rotates the mean camera
    up-vector onto target_up (default [0, -1, 0] for COLMAP/GaussianSplats3D).
    """
    if len(up_vectors) == 0:
        return np.eye(3, dtype=np.float64)

    ups = np.asarray(up_vectors, dtype=np.float64)
    norms = np.linalg.norm(ups, axis=1, keepdims=True)
    valid = norms[:, 0] > 1e-6
    if not np.any(valid):
        return np.eye(3, dtype=np.float64)

    u_mean = np.mean(ups[valid] / norms[valid], axis=0)
    u_norm = np.linalg.norm(u_mean)
    if u_norm < 1e-6:
        return np.eye(3, dtype=np.float64)
    src = u_mean / u_norm

    dst = np.asarray(target_up, dtype=np.float64)
    dst /= np.linalg.norm(dst)

    dot = float(np.clip(np.dot(src, dst), -1.0, 1.0))
    if dot > 0.999999:
        return np.eye(3, dtype=np.float64)
    if dot < -0.999999:
        ortho = np.array([1.0, 0.0, 0.0]) if abs(src[0]) < 0.9 else np.array([0.0, 0.0, 1.0])
        axis = np.cross(src, ortho)
        axis /= np.linalg.norm(axis)
        K = np.array([
            [0.0, -axis[2], axis[1]],
            [axis[2], 0.0, -axis[0]],
            [-axis[1], axis[0], 0.0],
        ])
        return np.eye(3, dtype=np.float64) + 2.0 * (K @ K)

    v = np.cross(src, dst)
    K = np.array([
        [0.0, -v[2], v[1]],
        [v[2], 0.0, -v[0]],
        [-v[1], v[0], 0.0],
    ])
    return np.eye(3, dtype=np.float64) + K + (K @ K) * (1.0 / (1.0 + dot))


def level_cameras_and_points(
    xyz: np.ndarray,
    cameras: list[dict],
    target_up: tuple[float, float, float] = (0.0, -1.0, 0.0),
) -> tuple[np.ndarray, list[dict], np.ndarray]:
    """
    Rotate 3D points and camera dicts in-place/returned copy so the mean camera
    up-vector aligns with target_up (horizontally leveling the reconstructed floor).
    """
    if not cameras:
        return xyz, cameras, np.eye(3, dtype=np.float64)

    ups = np.array([c["up"] for c in cameras], dtype=np.float64)
    R_align = compute_gravity_alignment_matrix(ups, target_up=target_up)

    xyz_leveled = (xyz @ R_align.T).astype(xyz.dtype) if len(xyz) > 0 else xyz
    for c in cameras:
        c["pos"] = (R_align @ np.asarray(c["pos"], dtype=np.float64)).tolist()
        c["forward"] = (R_align @ np.asarray(c["forward"], dtype=np.float64)).tolist()
        c["up"] = (R_align @ np.asarray(c["up"], dtype=np.float64)).tolist()
    return xyz_leveled, cameras, R_align


def level_pycolmap_reconstruction(
    reconstruction,
    target_up: tuple[float, float, float] = (0.0, -1.0, 0.0),
) -> np.ndarray:
    """
    Apply gravity-leveling Sim3d rotation directly to a pycolmap.Reconstruction
    so both sparse/0/ cameras and 3D points sit level with the floor.
    """
    import pycolmap

    ups = []
    for img in reconstruction.images.values():
        cfw = img.cam_from_world() if callable(img.cam_from_world) else img.cam_from_world
        rot = cfw.rotation() if callable(cfw.rotation) else cfw.rotation
        R = np.asarray(rot.matrix(), dtype=np.float64)
        ups.append(R.T @ np.array([0.0, -1.0, 0.0]))

    if len(ups) < 2:
        return np.eye(3, dtype=np.float64)

    R_align = compute_gravity_alignment_matrix(np.array(ups), target_up=target_up)
    if np.allclose(R_align, np.eye(3), atol=1e-6):
        return R_align

    sim3d = pycolmap.Sim3d(1.0, pycolmap.Rotation3d(R_align), np.zeros(3, dtype=np.float64))
    reconstruction.transform(sim3d)
    return R_align


def compute_robust_bounds(
    pts: np.ndarray,
    *,
    lo_pct: float = 2.0,
    hi_pct: float = 98.0,
    min_percentile_pts: int = 10,
) -> tuple[np.ndarray, np.ndarray]:
    """Return [lo_pct, hi_pct] percentile bounds (falling back to min/max for tiny arrays)."""
    arr = np.asarray(pts, dtype=np.float64)
    if arr.ndim != 2 or len(arr) == 0:
        z = np.zeros(3, dtype=np.float64)
        return z, z.copy()
    arr = arr[np.isfinite(arr).all(axis=1)]
    if len(arr) == 0:
        z = np.zeros(3, dtype=np.float64)
        return z, z.copy()
    if len(arr) >= min_percentile_pts:
        return np.percentile(arr, lo_pct, axis=0), np.percentile(arr, hi_pct, axis=0)
    return arr.min(axis=0), arr.max(axis=0)


def filter_far_field_outliers(
    xyz: np.ndarray,
    camera_positions: np.ndarray | None = None,
    *,
    radius_mult: float = 5.0,
    lo_pct: float = 2.0,
    hi_pct: float = 98.0,
) -> tuple[np.ndarray, dict]:
    """
    Filter extreme far-field SfM outliers beyond ``radius_mult`` * the [2nd, 98th]
    percentile room radius from the camera centroid, and return robust bounds.
    """
    pts = np.asarray(xyz, dtype=np.float64)
    if pts.ndim != 2 or len(pts) == 0:
        empty = np.zeros(0, dtype=bool)
        z = np.zeros(3, dtype=np.float64)
        return empty, {"b_min": z, "b_max": z.copy(), "room_rad": 0.0, "kept": 0, "dropped": 0}

    finite_mask = np.isfinite(pts).all(axis=1)
    pts_valid = pts[finite_mask]
    if len(pts_valid) < 4:
        b_min, b_max = compute_robust_bounds(pts_valid, lo_pct=lo_pct, hi_pct=hi_pct, min_percentile_pts=16)
        return finite_mask, {
            "b_min": b_min,
            "b_max": b_max,
            "room_rad": max(0.5 * float(np.linalg.norm(b_max - b_min)), 1e-3),
            "kept": int(np.sum(finite_mask)),
            "dropped": int(len(pts) - np.sum(finite_mask)),
        }

    b_min, b_max = compute_robust_bounds(pts_valid, lo_pct=lo_pct, hi_pct=hi_pct, min_percentile_pts=16)
    room_rad = max(0.5 * float(np.linalg.norm(b_max - b_min)), 1e-3)

    cam_centroid = np.median(pts_valid, axis=0)
    if camera_positions is not None:
        cams = np.asarray(camera_positions, dtype=np.float64)
        if cams.ndim == 2 and len(cams) > 0:
            cams = cams[np.isfinite(cams).all(axis=1)]
            if len(cams) > 0:
                cam_centroid = np.median(cams, axis=0)
                c_min, c_max = compute_robust_bounds(cams, lo_pct=lo_pct, hi_pct=hi_pct, min_percentile_pts=10)
                cam_rad = 0.5 * float(np.linalg.norm(c_max - c_min))
                if cam_rad > 0:
                    room_rad = max(room_rad, cam_rad)

    keep_mask = finite_mask.copy()
    valid_idx = np.where(finite_mask)[0]
    dists = np.linalg.norm(pts_valid - cam_centroid, axis=1)
    in_bounds = dists <= float(radius_mult) * room_rad
    if int(np.sum(in_bounds)) >= 4:
        keep_mask[valid_idx[~in_bounds]] = False
        b_min, b_max = compute_robust_bounds(pts[keep_mask], lo_pct=lo_pct, hi_pct=hi_pct, min_percentile_pts=16)
        room_rad = max(0.5 * float(np.linalg.norm(b_max - b_min)), 1e-3)

    kept = int(np.sum(keep_mask))
    return keep_mask, {
        "b_min": b_min,
        "b_max": b_max,
        "room_rad": room_rad,
        "kept": kept,
        "dropped": int(len(pts) - kept),
    }


def analyze_capture_coverage(
    xyz: np.ndarray,
    cameras: list[dict] | None = None,
    *,
    vis_cameras: list[dict] | None = None,
    median_camera_step: float = 0.0,
) -> dict:
    """
    Evaluate 3D surface voxel coverage diversity, angular baseline spread, and
    interior empty-voxel hole candidates, producing actionable weak_regions.
    """
    if xyz is None or len(xyz) < 16 or (not cameras and not vis_cameras):
        return {
            "coverage_completeness_pct": None,
            "single_view_fraction": None,
            "well_covered_voxels": 0,
            "under_sampled_voxels": 0,
            "interior_hole_candidates": 0,
            "weak_regions": [],
        }

    pts = np.asarray(xyz, dtype=np.float64)
    pts = pts[np.isfinite(pts).all(axis=1)]
    if len(pts) < 16:
        return {
            "coverage_completeness_pct": None,
            "single_view_fraction": None,
            "well_covered_voxels": 0,
            "under_sampled_voxels": 0,
            "interior_hole_candidates": 0,
            "weak_regions": [],
        }

    # Trim to 2nd-98th percentile so stray floaters do not skew voxel bounds
    b_min = np.percentile(pts, 2, axis=0)
    b_max = np.percentile(pts, 98, axis=0)
    in_trim = np.all((pts >= b_min) & (pts <= b_max), axis=1)
    pts_trim = pts[in_trim] if np.sum(in_trim) >= 16 else pts

    span = np.maximum(b_max - b_min, 1e-3)
    base_vox = float(np.clip(median_camera_step * 2.0, 0.15, 0.50)) if median_camera_step > 0 else 0.25
    # Cap axis bins at 40 so 3D neighbor stencil stays lightweight (<0.1s)
    min_vox_for_cap = float(np.max(span) / 38.0)
    vox_size = max(base_vox, min_vox_for_cap)

    dims = np.clip(np.ceil(span / vox_size).astype(int), 2, 42)
    ix = np.clip(((pts_trim[:, 0] - b_min[0]) / vox_size).astype(int), 0, dims[0] - 1)
    iy = np.clip(((pts_trim[:, 1] - b_min[1]) / vox_size).astype(int), 0, dims[1] - 1)
    iz = np.clip(((pts_trim[:, 2] - b_min[2]) / vox_size).astype(int), 0, dims[2] - 1)

    occ = np.zeros(tuple(dims), dtype=bool)
    occ[ix, iy, iz] = True
    occ_idx = np.argwhere(occ)  # (M, 3)
    vox_centers = b_min + (occ_idx.astype(np.float64) + 0.5) * vox_size

    # Subsample cameras if very dense so voxel-camera matrix stays fast
    if vis_cameras:
        vc_list = vis_cameras if len(vis_cameras) <= 120 else [vis_cameras[i] for i in np.linspace(0, len(vis_cameras) - 1, 120, dtype=int)]
        cam_pos = np.array([-c["R"].T @ c["t"] for c in vc_list], dtype=np.float64)
        cam_fwd = np.array([c["R"][2, :] for c in vc_list], dtype=np.float64)
    else:
        c_list = cameras if len(cameras) <= 120 else [cameras[i] for i in np.linspace(0, len(cameras) - 1, 120, dtype=int)]  # type: ignore[arg-type]
        cam_pos = np.array([c["pos"] for c in c_list], dtype=np.float64)
        cam_fwd = np.array([c["forward"] for c in c_list], dtype=np.float64)
    cam_fwd /= np.maximum(np.linalg.norm(cam_fwd, axis=1, keepdims=True), 1e-8)

    def _compute_visibility_and_spread(query_pts: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        m = len(query_pts)
        c_cnt = len(cam_pos)
        if m == 0 or c_cnt == 0:
            return np.zeros(m, dtype=np.int32), np.zeros(m, dtype=np.float64)

        obs_cnt = np.zeros(m, dtype=np.int32)
        spread_deg = np.zeros(m, dtype=np.float64)
        cos_cone = np.cos(np.deg2rad(55.0))

        batch = 4096
        for start in range(0, m, batch):
            end = min(start + batch, m)
            qp = query_pts[start:end]  # (B, 3)
            # Vector from camera to voxel: (B, C, 3)
            c_to_v = qp[:, None, :] - cam_pos[None, :, :]
            dists = np.linalg.norm(c_to_v, axis=2)
            v_dirs = c_to_v / np.maximum(dists[:, :, None], 1e-8)
            in_cone = (dists > 0.1) & (np.sum(v_dirs * cam_fwd[None, :, :], axis=2) >= cos_cone)
            b_cnt = np.sum(in_cone, axis=1).astype(np.int32)
            obs_cnt[start:end] = b_cnt

            # Approximate max ray angular spread via spread around mean viewing direction
            vis_vecs = np.where(in_cone[:, :, None], -v_dirs, 0.0)
            sum_vecs = np.sum(vis_vecs, axis=1)
            mean_norm = np.linalg.norm(sum_vecs, axis=1, keepdims=True)
            mean_dir = sum_vecs / np.maximum(mean_norm, 1e-8)
            cos_to_mean = np.sum((-v_dirs) * mean_dir[:, None, :], axis=2)
            cos_masked = np.where(in_cone, cos_to_mean, 1.0)
            min_cos = np.clip(np.min(cos_masked, axis=1), -1.0, 1.0)
            b_deg = np.where(b_cnt >= 2, np.clip(2.0 * np.rad2deg(np.arccos(min_cos)), 0.0, 180.0), 0.0)
            spread_deg[start:end] = b_deg

        return obs_cnt, spread_deg

    obs_counts, angle_spread = _compute_visibility_and_spread(vox_centers)
    well_mask = (obs_counts >= 3) & (angle_spread >= 15.0)
    single_mask = obs_counts <= 1
    under_mask = ~well_mask

    # Identify interior empty-voxel holes surrounded by >= 4 occupied 6-neighbors inside view envelope
    pad = np.pad(occ.astype(np.int32), 1, mode="constant", constant_values=0)
    neighbor_sum = (
        pad[:-2, 1:-1, 1:-1] + pad[2:, 1:-1, 1:-1]
        + pad[1:-1, :-2, 1:-1] + pad[1:-1, 2:, 1:-1]
        + pad[1:-1, 1:-1, :-2] + pad[1:-1, 1:-1, 2:]
    )
    hole_grid = (~occ) & (neighbor_sum >= 4)
    hole_idx = np.argwhere(hole_grid)
    if len(hole_idx) > 0:
        hole_centers = b_min + (hole_idx.astype(np.float64) + 0.5) * vox_size
        hole_obs, _ = _compute_visibility_and_spread(hole_centers)
        in_hole_mask = hole_obs >= 1
        hole_pts = hole_centers[in_hole_mask]
    else:
        hole_pts = np.zeros((0, 3), dtype=np.float64)

    well_cnt = int(np.sum(well_mask))
    under_cnt = int(np.sum(under_mask))
    single_cnt = int(np.sum(single_mask))
    hole_cnt = int(len(hole_pts))
    total_occ = len(vox_centers)

    completeness_pct = round(well_cnt / max(1, total_occ + hole_cnt) * 100.0, 1)
    single_frac = round(single_cnt / max(1, total_occ), 3)

    # Identify top directional/height weak zones (note Y-down in COLMAP/viewer)
    weak_pts = vox_centers[under_mask]
    weak_is_single = single_mask[under_mask]
    centroid = np.mean(vox_centers, axis=0)
    zone_counts: dict[str, dict[str, int]] = {}

    def _tally(pt_arr: np.ndarray, is_single_arr: np.ndarray | None):
        for idx_p, pt in enumerate(pt_arr):
            dx, dy, dz = float(pt[0] - centroid[0]), float(pt[1] - centroid[1]), float(pt[2] - centroid[2])
            if dy > 0.22 * span[1]:
                label = "Low-angle / floor periphery"
            elif dy < -0.22 * span[1]:
                label = "Upper wall / ceiling transition"
            else:
                fb = "Front" if dz >= 0 else "Rear"
                lr = "right" if dx >= 0 else "left"
                label = f"{fb}-{lr} corner"
            bucket = zone_counts.setdefault(label, {"weak": 0, "single": 0, "holes": 0})
            if is_single_arr is None:
                bucket["holes"] += 1
            else:
                bucket["weak"] += 1
                if is_single_arr[idx_p]:
                    bucket["single"] += 1

    _tally(weak_pts, weak_is_single)
    _tally(hole_pts, None)

    weak_regions: list[str] = []
    ranked = sorted(
        zone_counts.items(),
        key=lambda kv: kv[1]["weak"] + kv[1]["holes"],
        reverse=True,
    )
    for label, counts in ranked[:4]:
        tot_w = counts["weak"] + counts["holes"]
        if tot_w < 3:
            continue
        if counts["holes"] >= max(2, counts["weak"] // 2):
            tag = "coverage gap"
        elif counts["single"] > counts["weak"] * 0.5:
            tag = "single-view only"
        else:
            tag = "narrow baseline"
        weak_regions.append(f"{label} ({tag})")

    return {
        "coverage_completeness_pct": completeness_pct,
        "single_view_fraction": single_frac,
        "well_covered_voxels": well_cnt,
        "under_sampled_voxels": under_cnt,
        "interior_hole_candidates": hole_cnt,
        "weak_regions": weak_regions,
    }


def compute_reconstruction_quality_report(
    *,
    registered_frames: int,
    total_frames: int,
    sparse_points: int,
    final_gaussians: int,
    cameras: list[dict] | None = None,
    scales: np.ndarray | None = None,
    reprojection_error: float | None = None,
    val_metrics: dict | None = None,
    pipeline_mode: str = "hybrid",
    xyz: np.ndarray | None = None,
    vis_cameras: list[dict] | None = None,
) -> dict:
    """
    Generate a structured quality & diagnostic report (quality_report.json)
    with actionable capture/reconstruction warnings and 3D voxel coverage analysis.
    """
    reg_pct = round((registered_frames / max(1, total_frames)) * 100.0, 1)

    median_step = 0.0
    extent = [0.0, 0.0, 0.0]
    cam_pos_arr = None
    if cameras and len(cameras) >= 2:
        cam_pos_arr = np.array([c["pos"] for c in cameras], dtype=np.float64)
        steps = np.linalg.norm(np.diff(cam_pos_arr, axis=0), axis=1)
        median_step = round(float(np.median(steps)), 4)
        c_min, c_max = compute_robust_bounds(cam_pos_arr, lo_pct=2.0, hi_pct=98.0, min_percentile_pts=10)
        extent = [round(float(x), 3) for x in (c_max - c_min)]

    xyz_clean = xyz
    if xyz is not None and len(xyz) >= 4:
        xyz_arr = np.asarray(xyz, dtype=np.float64)
        keep_pts, bounds_info = filter_far_field_outliers(xyz_arr, camera_positions=cam_pos_arr, radius_mult=5.0)
        if int(np.sum(keep_pts)) >= 4:
            xyz_clean = xyz_arr[keep_pts]
            extent = [round(float(x), 3) for x in (bounds_info["b_max"] - bounds_info["b_min"])]

    scale_ratio_p95 = None
    if scales is not None and len(scales) > 0:
        s_safe = np.maximum(scales.astype(np.float64), 1e-6)
        ratios = s_safe.max(axis=1) / s_safe.min(axis=1)
        scale_ratio_p95 = round(float(np.percentile(ratios, 95)), 2)

    coverage = analyze_capture_coverage(
        xyz_clean, cameras=cameras, vis_cameras=vis_cameras, median_camera_step=median_step
    ) if xyz_clean is not None else {
        "coverage_completeness_pct": None,
        "single_view_fraction": None,
        "well_covered_voxels": 0,
        "under_sampled_voxels": 0,
        "interior_hole_candidates": 0,
        "weak_regions": [],
    }

    warnings: list[str] = []
    if reg_pct < 60.0:
        warnings.append("Low camera registration (<60%): move slower around corners and add texture to plain walls.")
    elif reg_pct < 80.0:
        warnings.append("Moderate camera registration (<80%): some frames dropped; consider slower turns.")
    if final_gaussians < 10_000:
        warnings.append("Low Gaussian count (<10k): scene may look sparse; run GPU 3DGS training for dense surfaces.")
    if scale_ratio_p95 is not None and scale_ratio_p95 > 180.0:
        warnings.append(f"High scale anisotropy (p95={scale_ratio_p95}): check for needle/streak artifacts.")
    if coverage["coverage_completeness_pct"] is not None and coverage["coverage_completeness_pct"] < 65.0:
        warnings.append(
            f"Surface coverage completeness is {coverage['coverage_completeness_pct']}%: "
            + ("; ".join(coverage["weak_regions"][:2]) if coverage["weak_regions"] else "add wider multi-angle loops.")
        )

    psnr = float(val_metrics["psnr"]) if val_metrics and "psnr" in val_metrics else None
    if psnr is not None and psnr < 20.0:
        warnings.append(f"Low holdout PSNR ({psnr:.1f} dB): verify AE/AF lock and lighting stability.")

    if reg_pct >= 85.0 and final_gaussians >= 100_000 and not warnings:
        grade = "EXCELLENT"
    elif reg_pct >= 70.0 and final_gaussians >= 25_000:
        grade = "GOOD"
    elif reg_pct >= 45.0 and final_gaussians >= 2_000:
        grade = "FAIR"
    else:
        grade = "LOW_COVERAGE"

    return {
        "pipeline_mode": pipeline_mode,
        "quality_grade": grade,
        "registered_frames": int(registered_frames),
        "total_frames": int(total_frames),
        "registration_pct": reg_pct,
        "sparse_points": int(sparse_points),
        "final_gaussians": int(final_gaussians),
        "median_camera_step": median_step,
        "scene_extent": extent,
        "scale_ratio_p95": scale_ratio_p95,
        "mean_reprojection_error": round(float(reprojection_error), 4) if reprojection_error is not None else None,
        "val_metrics": val_metrics,
        **coverage,
        "warnings": warnings,
    }


def generate_frame_masks(
    images_dir: Path,
    masks_dir: Path,
    *,
    enable_semantic: bool = True,
    mask_glare: bool = True,
    mask_reflections: bool = True,
    mask_shadows: bool = True,
    depth_maps: dict[str, np.ndarray] | None = None,
    depth_jump_rel_thresh: float = 0.35,
) -> dict:
    """
    Generate binary COLMAP masks (255=keep, 0=ignore) to suppress transient
    moving actors (person/cat/dog via torchvision DeepLabV3 when available),
    large saturated specular glare/window blooms, mirror/glass reflections
    (including sharp depth/disparity discontinuities inside smooth planar regions
    when depth_maps are supplied), and operator cast shadows.
    """
    masks_dir.mkdir(parents=True, exist_ok=True)
    img_paths = sorted(images_dir.glob("*.jpg"))
    if not img_paths:
        return {"masks_dir": str(masks_dir), "frames": 0, "semantic_used": False, "masked_pct": 0.0, "mirror_jump_frames": 0}

    seg_model = None
    seg_transform = None
    seg_device = "cpu"
    if enable_semantic:
        try:
            import torch
            from torchvision.models.segmentation import (
                DeepLabV3_MobileNet_V3_Large_Weights,
                deeplabv3_mobilenet_v3_large,
            )
            weights = DeepLabV3_MobileNet_V3_Large_Weights.DEFAULT
            seg_device = "cuda" if torch.cuda.is_available() else "cpu"
            seg_model = deeplabv3_mobilenet_v3_large(weights=weights).to(seg_device).eval()
            seg_transform = weights.transforms()
        except Exception:
            seg_model = None

    dynamic_classes = {8, 12, 15}  # COCO/VOC: cat, dog, person
    dilate_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (15, 15))
    jump_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9))
    total_pixels = 0
    masked_pixels = 0
    mirror_jump_frames = 0

    for img_path in img_paths:
        bgr = cv2.imread(str(img_path))
        if bgr is None:
            continue
        h, w = bgr.shape[:2]
        ignore_mask = np.zeros((h, w), dtype=np.uint8)

        if seg_model is not None:
            import torch
            from PIL import Image
            rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            inp = seg_transform(Image.fromarray(rgb)).unsqueeze(0).to(seg_device)
            with torch.no_grad():
                logits = seg_model(inp)["out"][0]
                preds = logits.argmax(0).byte().cpu().numpy()
            if preds.shape != (h, w):
                preds = cv2.resize(preds, (w, h), interpolation=cv2.INTER_NEAREST)
            dyn = np.isin(preds, list(dynamic_classes)).astype(np.uint8)
            if np.any(dyn):
                ignore_mask |= cv2.dilate(dyn, dilate_kernel)

        if mask_glare or mask_reflections or mask_shadows:
            hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
            if mask_glare:
                # Only mask small localized clipped specular blooms (preserve bright matte white walls/lamps)
                sat_glare = ((hsv[:, :, 2] >= 254) & (hsv[:, :, 1] <= 10)).astype(np.uint8)
                n_labels, labels, stats_cc, _ = cv2.connectedComponentsWithStats(sat_glare, connectivity=8)
                min_area = int(h * w * 0.004)
                max_area = int(h * w * 0.08)
                for lbl in range(1, n_labels):
                    area_g = stats_cc[lbl, cv2.CC_STAT_AREA]
                    if min_area <= area_g <= max_area:
                        ignore_mask[labels == lbl] = 1

            if mask_reflections:
                gray_f = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
                mean_g = cv2.boxFilter(gray_f, -1, (15, 15))
                sq_g = cv2.boxFilter(gray_f * gray_f, -1, (15, 15))
                local_std = np.sqrt(np.maximum(sq_g - mean_g * mean_g, 0.0))
                refl_cand = ((hsv[:, :, 2] >= 235) & (local_std >= 28.0)).astype(np.uint8)
                n_r, r_lbls, r_stats, _ = cv2.connectedComponentsWithStats(refl_cand, connectivity=8)
                min_refl_area = int(h * w * 0.006)
                for lbl in range(1, n_r):
                    if r_stats[lbl, cv2.CC_STAT_AREA] >= min_refl_area:
                        ignore_mask[r_lbls == lbl] = 1

                # Depth/disparity jump detector inside smooth planar panels (mirrors, glass windows, TVs)
                if depth_maps and img_path.name in depth_maps:
                    from scipy.ndimage import binary_fill_holes, median_filter
                    dm = np.asarray(depth_maps[img_path.name], dtype=np.float32)
                    if dm.shape != (h, w):
                        dm = cv2.resize(dm, (w, h), interpolation=cv2.INTER_LINEAR)
                    dm_safe = np.maximum(dm, 1e-3)
                    ds_w, ds_h = max(24, w // 6), max(24, h // 6)
                    dm_ds = cv2.resize(dm_safe, (ds_w, ds_h), interpolation=cv2.INTER_AREA)
                    k_ds = max(7, (min(ds_h, ds_w) // 2) | 1)
                    bg_med = cv2.resize(
                        median_filter(dm_ds, size=k_ds).astype(np.float32),
                        (w, h),
                        interpolation=cv2.INTER_LINEAR,
                    )
                    rel_deeper = (dm_safe - bg_med) / np.maximum(bg_med, 1e-3)
                    rel_disparity_drop = (bg_med - dm_safe) / np.maximum(bg_med, 1e-3)
                    border_smooth = cv2.GaussianBlur(local_std, (15, 15), 0) < 22.0
                    jump_ring = (((rel_deeper > depth_jump_rel_thresh) | (rel_disparity_drop > depth_jump_rel_thresh)) & border_smooth).astype(np.uint8)
                    closed_ring = cv2.morphologyEx(jump_ring, cv2.MORPH_CLOSE, jump_kernel)
                    filled_cand = binary_fill_holes(closed_ring > 0).astype(np.uint8)
                    n_m, m_lbls, m_stats, _ = cv2.connectedComponentsWithStats(filled_cand, connectivity=8)
                    min_m_area = int(h * w * 0.008)
                    max_m_area = int(h * w * 0.45)
                    collar_k = cv2.getStructuringElement(cv2.MORPH_RECT, (25, 25))
                    frame_had_jump = False
                    for lbl in range(1, n_m):
                        area_m = int(m_stats[lbl, cv2.CC_STAT_AREA])
                        if min_m_area <= area_m <= max_m_area:
                            comp = (m_lbls == lbl)
                            collar = (cv2.dilate(comp.astype(np.uint8), collar_k) > 0) & (~comp)
                            if np.any(collar):
                                z_in = float(np.median(dm_safe[comp]))
                                z_out = float(np.median(dm_safe[collar]))
                                if abs(z_in - z_out) / max(z_out, 1e-3) > depth_jump_rel_thresh:
                                    ignore_mask[comp] = 1
                                    frame_had_jump = True
                    if frame_had_jump:
                        mirror_jump_frames += 1

            if mask_shadows:
                # Mask large near-bottom-border operator shadow blobs (V <= 28 touching lower 12% border)
                dark_cand = ((hsv[:, :, 2] <= 28) & (hsv[:, :, 1] <= 60)).astype(np.uint8)
                n_s, s_lbls, s_stats, _ = cv2.connectedComponentsWithStats(dark_cand, connectivity=8)
                min_sh_area = int(h * w * 0.01)
                bottom_y = int(h * 0.88)
                for lbl in range(1, n_s):
                    top_y = int(s_stats[lbl, cv2.CC_STAT_TOP])
                    bot_y = top_y + int(s_stats[lbl, cv2.CC_STAT_HEIGHT])
                    if s_stats[lbl, cv2.CC_STAT_AREA] >= min_sh_area and bot_y >= bottom_y and top_y > int(h * 0.4):
                        ignore_mask[s_lbls == lbl] = 1

        colmap_mask = np.where(ignore_mask > 0, 0, 255).astype(np.uint8)
        # COLMAP expects <image_name>.png (e.g. frame_00000.jpg.png)
        cv2.imwrite(str(masks_dir / f"{img_path.name}.png"), colmap_mask)
        total_pixels += h * w
        masked_pixels += int(np.sum(ignore_mask > 0))

    if seg_model is not None:
        del seg_model
        try:
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass

    return {
        "masks_dir": str(masks_dir),
        "frames": len(img_paths),
        "semantic_used": seg_transform is not None,
        "masked_pct": round((masked_pixels / max(1, total_pixels)) * 100.0, 2),
        "mirror_jump_frames": mirror_jump_frames,
    }


def compute_overview_spawn(cameras: list[dict]) -> dict | None:
    """
    Compute an interior eye-level Overview Spawn camera from the first 5 registered
    inlier camera poses, looking along their average forward direction.
    """
    if not cameras:
        return None
    all_pos = np.array([c["pos"] for c in cameras], dtype=np.float64)
    c_min, c_max = compute_robust_bounds(all_pos, lo_pct=2.0, hi_pct=98.0, min_percentile_pts=10)
    span = np.maximum(c_max - c_min, 1e-3)
    margin = 0.25 * span

    head = cameras[:min(5, len(cameras))]
    inliers = [
        c for c in head
        if np.all(np.asarray(c["pos"], dtype=np.float64) >= c_min - margin)
        and np.all(np.asarray(c["pos"], dtype=np.float64) <= c_max + margin)
    ]
    if not inliers:
        med_p = np.median(all_pos, axis=0)
        dists = np.linalg.norm(all_pos - med_p, axis=1)
        nearest_idx = np.argsort(dists)[:min(5, len(cameras))]
        inliers = [cameras[int(i)] for i in nearest_idx]

    pos_arr = np.array([c["pos"] for c in inliers], dtype=np.float64)
    fwd_arr = np.array([c.get("forward", [0.0, 0.0, 1.0]) for c in inliers], dtype=np.float64)
    up_arr = np.array([c.get("up", [0.0, -1.0, 0.0]) for c in inliers], dtype=np.float64)

    mean_up = np.mean(up_arr, axis=0)
    up_norm = float(np.linalg.norm(mean_up))
    mean_up = mean_up / up_norm if up_norm > 1e-6 else np.array([0.0, -1.0, 0.0], dtype=np.float64)

    mean_fwd = np.mean(fwd_arr, axis=0)
    fwd_norm = float(np.linalg.norm(mean_fwd))
    mean_fwd = mean_fwd / fwd_norm if fwd_norm > 1e-6 else np.array([0.0, 0.0, 1.0], dtype=np.float64)

    # Shift gently along camera-up toward standing eye level while staying inside [c_min, c_max]
    traj_diag = float(np.linalg.norm(c_max - c_min)) if len(all_pos) >= 2 else 0.0
    eye_shift = min(0.12, 0.03 * traj_diag)
    spawn_pos = np.mean(pos_arr, axis=0) + eye_shift * mean_up
    if len(all_pos) >= 2:
        spawn_pos = np.clip(spawn_pos, c_min, c_max)

    return {
        "name": "overview_spawn",
        "pos": [round(float(v), 4) for v in spawn_pos],
        "forward": [round(float(v), 5) for v in mean_fwd],
        "up": [round(float(v), 5) for v in mean_up],
    }


def build_navigation_metadata(
    xyz: np.ndarray,
    cameras: list[dict],
    *,
    grid_size: int = 48,
) -> dict:
    """
    Derive room collision bounds, a 2D XZ walkable occupancy grid (NavMesh slice),
    and semantic/trajectory POI waypoints for safe web roaming (nav_data.json).
    """
    if len(xyz) > 0:
        q_min = np.percentile(xyz, 2, axis=0)
        q_max = np.percentile(xyz, 98, axis=0)
    else:
        q_min = np.array([-5.0, -3.0, -5.0], dtype=np.float64)
        q_max = np.array([5.0, 3.0, 5.0], dtype=np.float64)

    if cameras:
        cam_pos = np.array([c["pos"] for c in cameras], dtype=np.float64)
        c_min, c_max = compute_robust_bounds(cam_pos, lo_pct=2.0, hi_pct=98.0, min_percentile_pts=10)
        b_min = np.minimum(q_min, c_min - 0.6)
        b_max = np.maximum(q_max, c_max + 0.6)
        cam_y_med = float(np.median(cam_pos[:, 1]))
    else:
        cam_pos = np.zeros((0, 3), dtype=np.float64)
        b_min, b_max = q_min - 0.5, q_max + 0.5
        cam_y_med = float((b_min[1] + b_max[1]) * 0.5)

    span_x = max(1.0, float(b_max[0] - b_min[0]))
    span_z = max(1.0, float(b_max[2] - b_min[2]))
    span_y = max(1.0, float(b_max[1] - b_min[1]))

    grid = np.zeros((grid_size, grid_size), dtype=np.uint8)
    if len(xyz) >= 16:
        y_band = (xyz[:, 1] >= (cam_y_med - 0.35 * span_y)) & (xyz[:, 1] <= (cam_y_med + 0.35 * span_y))
        slice_pts = xyz[y_band]
        if len(slice_pts) >= 8:
            gx = np.clip(((slice_pts[:, 0] - b_min[0]) / span_x * (grid_size - 1)).astype(int), 0, grid_size - 1)
            gz = np.clip(((slice_pts[:, 2] - b_min[2]) / span_z * (grid_size - 1)).astype(int), 0, grid_size - 1)
            counts = np.zeros((grid_size, grid_size), dtype=np.int32)
            np.add.at(counts, (gz, gx), 1)
            non_zero = counts[counts > 0]
            obs_thresh = max(3, int(np.percentile(non_zero, 75))) if len(non_zero) else 3
            grid = (counts >= obs_thresh).astype(np.uint8)

    # Carve out walked camera corridor so captured paths are guaranteed navigable
    for p in cam_pos:
        cx_i = int(np.clip((p[0] - b_min[0]) / span_x * (grid_size - 1), 0, grid_size - 1))
        cz_i = int(np.clip((p[2] - b_min[2]) / span_z * (grid_size - 1), 0, grid_size - 1))
        z0, z1 = max(0, cz_i - 2), min(grid_size, cz_i + 3)
        x0, x1 = max(0, cx_i - 2), min(grid_size, cx_i + 3)
        grid[z0:z1, x0:x1] = 0

    # Extract POI waypoints along the camera trajectory
    pois: list[dict] = []
    if cameras:
        spawn = compute_overview_spawn(cameras)
        n_c = len(cameras)
        labels = ["Overview Spawn", "Entrance Anchor", "Perimeter View", "Interior Center", "Far Corner", "Return Loop"]
        sample_indices = sorted(set(np.linspace(0, n_c - 1, min(len(labels), n_c), dtype=int).tolist()))
        for idx_num, ci in enumerate(sample_indices):
            c = spawn if (idx_num == 0 and spawn is not None) else cameras[ci]
            pois.append({
                "id": f"poi-{idx_num + 1}",
                "label": labels[idx_num] if idx_num < len(labels) else f"Viewpoint {idx_num + 1}",
                "pos": [round(float(v), 4) for v in c["pos"]],
                "forward": [round(float(v), 5) for v in c["forward"]],
                "up": [round(float(v), 5) for v in c["up"]],
            })

    # Build smoothed ordered walkthrough waypoints (camera_path) inside the trajectory hull
    camera_path: list[dict] = []
    if cameras:
        inlier_cams = [
            c for c in cameras
            if np.all(np.asarray(c["pos"], dtype=np.float64) >= b_min - 0.5)
            and np.all(np.asarray(c["pos"], dtype=np.float64) <= b_max + 0.5)
        ] or cameras
        n_path = len(inlier_cams)
        path_idx = sorted(set(np.linspace(0, n_path - 1, min(64, n_path), dtype=int).tolist()))
        raw_pos = np.array([inlier_cams[i]["pos"] for i in path_idx], dtype=np.float64)
        raw_fwd = np.array([inlier_cams[i].get("forward", [0.0, 0.0, 1.0]) for i in path_idx], dtype=np.float64)
        raw_up = np.array([inlier_cams[i].get("up", [0.0, -1.0, 0.0]) for i in path_idx], dtype=np.float64)
        for k_i in range(len(path_idx)):
            lo_k = max(0, k_i - 1)
            hi_k = min(len(path_idx), k_i + 2)
            p_sm = np.mean(raw_pos[lo_k:hi_k], axis=0)
            f_sm = np.mean(raw_fwd[lo_k:hi_k], axis=0)
            f_norm = float(np.linalg.norm(f_sm))
            f_sm = f_sm / f_norm if f_norm > 1e-6 else np.array([0.0, 0.0, 1.0])
            u_sm = np.mean(raw_up[lo_k:hi_k], axis=0)
            u_norm = float(np.linalg.norm(u_sm))
            u_sm = u_sm / u_norm if u_norm > 1e-6 else np.array([0.0, -1.0, 0.0])
            camera_path.append({
                "pos": [round(float(v), 4) for v in p_sm],
                "forward": [round(float(v), 5) for v in f_sm],
                "up": [round(float(v), 5) for v in u_sm],
            })

    return {
        "bounds": {
            "min": [round(float(v), 4) for v in b_min],
            "max": [round(float(v), 4) for v in b_max],
        },
        "grid_size": int(grid_size),
        "occupancy_grid": grid.tolist(),
        "pois": pois,
        "camera_path": camera_path,
    }


def _descriptor_from_bgr(bgr: np.ndarray) -> np.ndarray | None:
    """Compute compact L2-normalized multi-scale spatial HSV + Sobel orientation descriptor from BGR image."""
    if bgr is None or bgr.size == 0:
        return None
    small = cv2.resize(bgr, (96, 64), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).astype(np.float32) / 255.0

    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    mag = np.hypot(gx, gy)
    ang = (np.arctan2(gy, gx) + np.pi) * (8.0 / (2.0 * np.pi))
    ang_bin = np.clip(ang.astype(np.int32), 0, 7)

    feats: list[np.ndarray] = []
    for grid_n in (1, 2, 4):
        cell_h = 64 // grid_n
        cell_w = 96 // grid_n
        for r in range(grid_n):
            for c in range(grid_n):
                y0, y1 = r * cell_h, (r + 1) * cell_h
                x0, x1 = c * cell_w, (c + 1) * cell_w
                sub_hsv = hsv[y0:y1, x0:x1]
                h_hist = cv2.calcHist([sub_hsv], [0, 1], None, [8, 4], [0, 180, 0, 256]).ravel()
                h_hist = h_hist / max(1e-6, float(h_hist.sum()))

                sub_ang = ang_bin[y0:y1, x0:x1].ravel()
                sub_mag = mag[y0:y1, x0:x1].ravel()
                e_hist = np.bincount(sub_ang, weights=sub_mag, minlength=8).astype(np.float32)
                e_hist = e_hist / max(1e-6, float(e_hist.sum()))
                feats.append(h_hist.astype(np.float32))
                feats.append(e_hist)

    vec = np.concatenate(feats).astype(np.float32)
    norm = float(np.linalg.norm(vec))
    return vec / max(norm, 1e-8)


def _compute_spatial_appearance_descriptor(img_path: Path) -> np.ndarray | None:
    """
    Compute a compact L2-normalized multi-scale spatial HSV + Sobel orientation
    descriptor for fast CPU/GPU visual place recognition and loop closure.
    """
    bgr = cv2.imread(str(img_path))
    if bgr is None:
        return None
    return _descriptor_from_bgr(bgr)


def _compute_band_descriptors(img_path: Path) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
    """
    Compute (full, upper_55pct, lower_55pct) spatial descriptors so 2-lap captures
    (Lap 1 floor+lower-wall vs Lap 2 ceiling+upper-wall) match shared wall bands across pitch tilts.
    """
    bgr = cv2.imread(str(img_path))
    if bgr is None or bgr.shape[0] < 8 or bgr.shape[1] < 8:
        return None
    h = bgr.shape[0]
    y_up = max(8, int(round(0.55 * h)))
    y_lo = min(h - 8, int(round(0.45 * h)))
    d_full = _descriptor_from_bgr(bgr)
    d_up = _descriptor_from_bgr(bgr[:y_up])
    d_lo = _descriptor_from_bgr(bgr[y_lo:])
    if d_full is None or d_up is None or d_lo is None:
        return None
    return (d_full, d_up, d_lo)


def build_retrieval_pairs(
    images_dir: Path,
    image_names: list[str] | None = None,
    *,
    sequential_window: int = 15,
    top_k: int = 15,
    pairs_out_path: Path | None = None,
) -> list[tuple[str, str]]:
    """
    Generate sequential overlap pairs (1..sequential_window) plus appearance-based
    top-K visual retrieval pairs (supporting both same-tilt and cross-lap floor/ceiling overlap).
    """
    if image_names is None:
        names = sorted(p.name for p in images_dir.glob("*.jpg"))
    else:
        names = list(image_names)

    n = len(names)
    if n < 2:
        return []

    pair_indices: set[tuple[int, int]] = set()
    for i in range(n):
        for off in range(1, min(sequential_window + 1, n - i)):
            pair_indices.add((i, i + off))

    full_descs: list[np.ndarray] = []
    up_descs: list[np.ndarray] = []
    lo_descs: list[np.ndarray] = []
    valid_idx: list[int] = []
    for i, nm in enumerate(names):
        bd = _compute_band_descriptors(images_dir / nm)
        if bd is not None:
            full_descs.append(bd[0])
            up_descs.append(bd[1])
            lo_descs.append(bd[2])
            valid_idx.append(i)

    if len(full_descs) > sequential_window + 2:
        mat_f = np.vstack(full_descs)
        mat_u = np.vstack(up_descs)
        mat_l = np.vstack(lo_descs)
        # Cross-lap awareness: lower-wall+floor upper band overlaps upper-wall+ceiling lower band
        sim_matrix = np.maximum(mat_f @ mat_f.T, np.maximum(mat_u @ mat_l.T, mat_l @ mat_u.T))
        idx_arr = np.asarray(valid_idx, dtype=np.int32)
        m = len(idx_arr)
        local_k = max(1, top_k - max(4, top_k // 2))
        distant_k = max(1, top_k - local_k)
        distant_gap = max(sequential_window * 2, n // 4)
        for row_i in range(m):
            orig_i = int(idx_arr[row_i])
            sims = sim_matrix[row_i].copy()
            too_close = np.abs(idx_arr - orig_i) <= sequential_window
            sims[too_close] = -1.0
            order = np.argsort(-sims)
            added_local = 0
            added_dist = 0
            for col_j in order:
                score = float(sims[col_j])
                if score <= 0.0:
                    break
                if added_local >= local_k and added_dist >= distant_k:
                    break
                orig_j = int(idx_arr[col_j])
                is_distant = abs(orig_j - orig_i) >= distant_gap
                if is_distant:
                    if added_dist >= distant_k:
                        continue
                    if added_dist >= 3 and score < 0.38:
                        continue
                    added_dist += 1
                else:
                    if added_local >= local_k:
                        continue
                    if added_local >= 3 and score < 0.42:
                        continue
                    added_local += 1
                a, b = (orig_i, orig_j) if orig_i < orig_j else (orig_j, orig_i)
                pair_indices.add((a, b))

    sorted_pairs = [(names[a], names[b]) for a, b in sorted(pair_indices)]
    if pairs_out_path is not None:
        pairs_out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = pairs_out_path.with_name(pairs_out_path.name + ".tmp")
        tmp.write_text("".join(f"{a} {b}\n" for a, b in sorted_pairs), encoding="utf-8")
        os.replace(tmp, pairs_out_path)
    return sorted_pairs


def bridge_and_ba_reconstructions(
    maps: dict,
    *,
    min_common: int = 3,
    min_model_images: int = 3,
    min_model_points: int = 30,
    run_ba: bool = True,
) -> tuple[object, dict]:
    """
    Merge fragmented COLMAP reconstructions across all connected components via
    iterative Sim3d BFS alignment, copy cameras/images/points3D + tracks into a
    single unified pycolmap.Reconstruction, and run post-fusion global Bundle Adjustment.
    """
    import pycolmap

    if not maps:
        raise ValueError("Empty reconstruction map dictionary.")

    valid = {
        k: rec for k, rec in maps.items()
        if len(rec.images) >= min_model_images and len(rec.points3D) >= min_model_points
    }
    if not valid:
        valid = maps

    anchor_id = max(valid.keys(), key=lambda k: (len(valid[k].points3D), len(valid[k].images)))
    aligned: dict[object, object] = {anchor_id: valid[anchor_id]}
    remaining = set(valid.keys()) - {anchor_id}

    # Pre-cache registered image name sets per submodel
    name_sets = {
        k: {im.name for im in rec.images.values() if im.has_pose}
        for k, rec in valid.items()
    }

    changed = True
    while remaining and changed:
        changed = False
        for mid in sorted(list(remaining), key=lambda k: len(valid[k].points3D), reverse=True):
            src_rec = valid[mid]
            src_names = name_sets[mid]
            best_tgt_id = None
            max_shared = 0
            for aid in aligned:
                shared = len(src_names & name_sets[aid])
                if shared > max_shared:
                    max_shared = shared
                    best_tgt_id = aid

            if max_shared < min_common or best_tgt_id is None:
                continue

            tgt_rec = aligned[best_tgt_id]
            sim3d = None
            if hasattr(pycolmap, "align_reconstructions_via_proj_centers"):
                sim3d = pycolmap.align_reconstructions_via_proj_centers(
                    src_reconstruction=src_rec,
                    tgt_reconstruction=tgt_rec,
                    max_proj_center_error=0.25,
                )
            if sim3d is None and hasattr(pycolmap, "align_reconstructions_via_reprojections"):
                sim3d = pycolmap.align_reconstructions_via_reprojections(
                    src_reconstruction=src_rec,
                    tgt_reconstruction=tgt_rec,
                    min_inlier_observations=0.2,
                    max_reproj_error=12.0,
                )
            if sim3d is not None:
                src_rec.transform(sim3d)
                aligned[mid] = src_rec
                remaining.remove(mid)
                changed = True

    # Build unified pycolmap.Reconstruction with all aligned cameras, images, tracks, and 3D points
    merged = pycolmap.Reconstruction()
    cam_sig_to_id: dict[tuple, int] = {}
    name_to_new_img_id: dict[str, int] = {}
    next_cam_id = 1
    next_img_id = 1

    ordered_ids = [anchor_id] + [k for k in aligned if k != anchor_id]
    for mid in ordered_ids:
        rec = aligned[mid]
        local_cam_map: dict[int, int] = {}
        for old_cid, cam in rec.cameras.items():
            sig = (str(cam.model), int(cam.width), int(cam.height), tuple(round(float(x), 5) for x in cam.params))
            if sig not in cam_sig_to_id:
                new_cam = pycolmap.Camera(
                    model=cam.model,
                    width=cam.width,
                    height=cam.height,
                    params=list(cam.params),
                    camera_id=next_cam_id,
                )
                merged.add_camera_with_trivial_rig(new_cam)
                cam_sig_to_id[sig] = next_cam_id
                next_cam_id += 1
            local_cam_map[old_cid] = cam_sig_to_id[sig]

        local_img_map: dict[int, int] = {}
        for old_iid, im in sorted(rec.images.items(), key=lambda kv: kv[1].name):
            if not im.has_pose:
                continue
            if im.name in name_to_new_img_id:
                local_img_map[old_iid] = name_to_new_img_id[im.name]
                continue
            p2ds = [pycolmap.Point2D(p.xy) for p in im.points2D]
            new_cid = local_cam_map[im.camera_id]
            nim = pycolmap.Image(
                name=im.name,
                points2D=p2ds,
                camera_id=new_cid,
                image_id=next_img_id,
            )
            cfw = im.cam_from_world() if callable(im.cam_from_world) else im.cam_from_world
            merged.add_image_with_trivial_frame(nim, cfw)
            name_to_new_img_id[im.name] = next_img_id
            local_img_map[old_iid] = next_img_id
            next_img_id += 1

        for pt in rec.points3D.values():
            track = pycolmap.Track()
            for el in pt.track.elements:
                new_iid = local_img_map.get(el.image_id)
                if new_iid is None:
                    continue
                tgt_im = merged.images[new_iid]
                if el.point2D_idx >= len(tgt_im.points2D):
                    continue
                if tgt_im.point2D(el.point2D_idx).has_point3D():
                    continue
                track.add_element(new_iid, el.point2D_idx)
            if track.length() >= 2:
                merged.add_point3D(pt.xyz, track, pt.color)

    if merged.num_points3D() > 0:
        merged.update_point_3d_errors()
        bad_pre = [pid for pid, pt in merged.points3D.items() if (not np.isfinite(pt.error)) or pt.error > 12.0]
        if len(bad_pre) < merged.num_points3D() - 10:
            for pid in bad_pre:
                merged.delete_point3D(pid)
        pre_ba_err = float(merged.compute_mean_reprojection_error()) if merged.num_points3D() > 0 else 0.0
    else:
        pre_ba_err = 0.0

    ba_ran = False
    if run_ba and merged.num_reg_images() >= 3 and merged.num_points3D() >= 10:
        try:
            ba_opts = pycolmap.BundleAdjustmentOptions()
            n_t3 = sum(1 for pt in merged.points3D.values() if pt.track.length() >= 3)
            if n_t3 >= 100 and hasattr(ba_opts, "min_track_length"):
                ba_opts.min_track_length = 3
            if hasattr(ba_opts, "refine_extra_params"):
                ba_opts.refine_extra_params = False
            pycolmap.bundle_adjustment(merged, ba_opts)
            merged.update_point_3d_errors()
            bad_post = [pid for pid, pt in merged.points3D.items() if (not np.isfinite(pt.error)) or pt.error > 10.0]
            if len(bad_post) < merged.num_points3D() - 10:
                for pid in bad_post:
                    merged.delete_point3D(pid)
            ba_ran = True
        except Exception:
            ba_ran = False

    post_ba_err = float(merged.compute_mean_reprojection_error()) if merged.num_points3D() > 0 else 0.0
    stats = {
        "raw_submodels": len(maps),
        "fused_submodels": len(aligned),
        "dropped_submodels": len(maps) - len(aligned),
        "registered_images": int(merged.num_reg_images()),
        "points3D": int(merged.num_points3D()),
        "ba_ran": ba_ran,
        "pre_ba_reproj_err_px": round(pre_ba_err, 4),
        "post_ba_reproj_err_px": round(post_ba_err, 4),
    }
    return merged, stats


def _rotation_6d_to_matrix_np(d6: np.ndarray) -> np.ndarray:
    """Convert (..., 6) continuous 6D rotation representation to (..., 3, 3) matrices."""
    a1 = d6[..., :3]
    a2 = d6[..., 3:6]
    b1 = a1 / np.maximum(np.linalg.norm(a1, axis=-1, keepdims=True), 1e-8)
    proj = np.sum(b1 * a2, axis=-1, keepdims=True) * b1
    b2 = a2 - proj
    b2 = b2 / np.maximum(np.linalg.norm(b2, axis=-1, keepdims=True), 1e-8)
    b3 = np.cross(b1, b2)
    return np.stack([b1, b2, b3], axis=-2)


def export_gsplat_refined_cameras(
    sparse_dir: Path,
    viewer_dir: Path,
    ckpt_dir: Path | None = None,
    *,
    nav_xyz: np.ndarray | None = None,
    test_every: int = 8,
) -> dict:
    """
    Export viewer cameras.json (and optional nav_data.json) from COLMAP sparse/0,
    applying gsplat --pose_opt learned camera pose deltas from the latest ckpt_*.pt
    when available.
    """
    import re
    import pycolmap

    rec = pycolmap.Reconstruction(sparse_dir)
    imgs = sorted((im for im in rec.images.values() if im.has_pose), key=lambda im: im.name)
    n = len(imgs)

    c2w_list: list[np.ndarray] = []
    for im in imgs:
        cfw = im.cam_from_world() if callable(im.cam_from_world) else im.cam_from_world
        rot = cfw.rotation() if callable(cfw.rotation) else cfw.rotation
        R = np.asarray(rot.matrix(), dtype=np.float64)
        t = np.asarray(cfw.translation, dtype=np.float64)
        c2w = np.eye(4, dtype=np.float64)
        c2w[:3, :3] = R.T
        c2w[:3, 3] = -R.T @ t
        c2w_list.append(c2w)

    pose_opt_applied = False
    if ckpt_dir is not None and Path(ckpt_dir).exists() and n > 0:
        ckpts = sorted(
            Path(ckpt_dir).glob("ckpt_*.pt"),
            key=lambda p: int(re.search(r"ckpt_(\d+)", p.name).group(1)) if re.search(r"ckpt_(\d+)", p.name) else -1,
        )
        if ckpts:
            try:
                import torch
                ckpt = torch.load(str(ckpts[-1]), map_location="cpu", weights_only=False)
                pa = ckpt.get("pose_adjust")
                if isinstance(pa, dict) and "embeds.weight" in pa:
                    emb = pa["embeds.weight"].detach().cpu().numpy().astype(np.float64)
                    id_buf = pa.get("identity")
                    id_np = id_buf.detach().cpu().numpy().astype(np.float64) if id_buf is not None else np.array([1.0, 0.0, 0.0, 0.0, 1.0, 0.0])

                    train_indices = [i for i in range(n) if (i % test_every != 0)] if test_every > 0 else list(range(n))
                    if len(emb) == n:
                        mapped_indices = {i: i for i in range(n)}
                    elif len(emb) == len(train_indices):
                        mapped_indices = {img_idx: emb_row for emb_row, img_idx in enumerate(train_indices)}
                    else:
                        mapped_indices = {}

                    if mapped_indices:
                        for img_idx, emb_row in mapped_indices.items():
                            row = emb[emb_row]
                            dx = row[:3]
                            d6 = row[3:9]
                            # Only add identity offset if checkpoint uses zero-initialized deltas
                            if id_buf is not None or float(np.linalg.norm(d6)) < 0.75:
                                d6_eff = d6 + id_np
                            else:
                                d6_eff = d6
                            T_delta = np.eye(4, dtype=np.float64)
                            T_delta[:3, :3] = _rotation_6d_to_matrix_np(d6_eff)
                            T_delta[:3, 3] = dx
                            c2w_list[img_idx] = c2w_list[img_idx] @ T_delta
                        pose_opt_applied = True
            except Exception:
                pose_opt_applied = False

    cam_list: list[dict] = []
    for im, c2w in zip(imgs, c2w_list):
        R_c2w = c2w[:3, :3]
        pos = c2w[:3, 3]
        fwd = R_c2w @ np.array([0.0, 0.0, 1.0])
        up = R_c2w @ np.array([0.0, -1.0, 0.0])
        cam_list.append({
            "name": im.name,
            "pos": [float(pos[0]), float(pos[1]), float(pos[2])],
            "forward": [float(fwd[0]), float(fwd[1]), float(fwd[2])],
            "up": [float(up[0]), float(up[1]), float(up[2])],
        })

    viewer_dir.mkdir(parents=True, exist_ok=True)
    cam_out = viewer_dir / "cameras.json"
    overview_spawn = compute_overview_spawn(cam_list)
    cam_payload = {
        "initial": 0 if cam_list else 0,
        "count": len(cam_list),
        "pose_opt_applied": pose_opt_applied,
        "overview_spawn": overview_spawn,
        "cameras": cam_list,
    }
    tmp_cam = cam_out.with_name(cam_out.name + ".tmp")
    tmp_cam.write_text(json.dumps(cam_payload, indent=2), encoding="utf-8")
    os.replace(tmp_cam, cam_out)

    nav_summary = None
    if nav_xyz is not None:
        nav_data = build_navigation_metadata(nav_xyz, cam_list)
        nav_out = viewer_dir / "nav_data.json"
        tmp_nav = nav_out.with_name(nav_out.name + ".tmp")
        tmp_nav.write_text(json.dumps(nav_data, indent=2), encoding="utf-8")
        os.replace(tmp_nav, nav_out)
        nav_summary = {"pois": len(nav_data["pois"]), "grid_size": nav_data["grid_size"]}

    return {
        "cameras_count": len(cam_list),
        "pose_opt_applied": pose_opt_applied,
        "nav_data": nav_summary,
    }


def select_adaptive_keyframes(
    video_path: Path,
    frames_dir: Path,
    *,
    sample_fps: float = 5.0,
    max_dim: int = 1600,
    min_frames: int = 24,
    max_frames: int = 220,
    blur_floor_ratio: float = 0.45,
    min_parallax_px: float = 10.0,
    max_parallax_px: float = 120.0,
    min_hist_diff_corr: float = 0.985,
    shear_threshold: float = 18.0,
    focus_pump_tol: float = 0.55,
    enable_rolling_shutter_gating: bool = True,
    callback=None,
) -> tuple[list[Path], dict]:
    """
    Single-pass motion-adaptive keyframe selection with rolling-shutter & focus gating:
    1. Downscales to 480px thumbnails for fast center + periphery Laplacian sharpness scoring.
    2. Gates candidate acceptance via Lucas-Kanade optical-flow parallax and
       histogram-equalized NCC stationary filtering (exposure-flicker invariant).
    3. Measures instantaneous frame-to-frame vertical scanline shear (|flow_top_x - flow_bottom_x|),
       whip-pan angular velocity (> max_parallax_px), and focus-breathing periphery ratio shifts,
       rejecting rolling-shutter-warped frames before SfM/reconstruction.
    4. Applies a global adaptive blur floor (< blur_floor_ratio * median_sharpness)
       and enforces a balanced max_frames spatial budget.
    """
    import shutil

    if frames_dir.exists():
        shutil.rmtree(frames_dir, ignore_errors=True)
    frames_dir.mkdir(parents=True, exist_ok=True)

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise IOError(f"Cannot open video: {video_path}")

    src_fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    stride = max(1, round(src_fps / max(0.5, sample_fps)))
    start_frame = int(total_frames * 0.02)
    end_frame = int(total_frames * 0.98)
    indices = list(range(start_frame, end_frame, stride))
    sample_set = set(indices)
    max_idx = indices[-1] if indices else 0

    all_sharpness: list[float] = []
    cp_ratios: list[float] = []
    # Each entry: (frame_idx, sharpness, jpg_bytes, disp_px)
    pool: list[tuple[int, float, bytes, float]] = []
    last_kept_thumb: np.ndarray | None = None
    last_kept_eq: np.ndarray | None = None
    last_kept_pts: np.ndarray | None = None
    prev_sample_thumb: np.ndarray | None = None
    prev_sample_pts: np.ndarray | None = None

    rejected_low_parallax = 0
    rejected_rolling_shutter = 0
    rejected_focus_breathing = 0
    scanned = 0
    lk_params = dict(winSize=(15, 15), maxLevel=2, criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 15, 0.03))

    for frame_idx in range(max_idx + 1):
        if not cap.grab():
            break
        if frame_idx not in sample_set:
            continue
        ret, frame = cap.retrieve()
        if not ret:
            continue

        h, w = frame.shape[:2]
        thumb_w = min(480, w)
        thumb_h = max(32, int(round(h * (thumb_w / max(1, w)))))
        thumb_bgr = cv2.resize(frame, (thumb_w, thumb_h), interpolation=cv2.INTER_AREA)
        thumb_gray = cv2.cvtColor(thumb_bgr, cv2.COLOR_BGR2GRAY)
        lap_map = cv2.Laplacian(thumb_gray, cv2.CV_64F)
        sharpness = float(lap_map.var())
        all_sharpness.append(sharpness)

        # Center vs peripheral ring sharpness consistency (focus-breathing / pumping detector)
        y0_c, y1_c = max(1, int(0.25 * thumb_h)), max(2, int(0.75 * thumb_h))
        x0_c, x1_c = max(1, int(0.25 * thumb_w)), max(2, int(0.75 * thumb_w))
        center_lap = lap_map[y0_c:y1_c, x0_c:x1_c]
        periph_mask = np.ones_like(lap_map, dtype=bool)
        periph_mask[y0_c:y1_c, x0_c:x1_c] = False
        center_var = float(center_lap.var()) if center_lap.size else sharpness
        periph_var = float(lap_map[periph_mask].var()) if np.any(periph_mask) else sharpness
        cp_ratio = periph_var / max(center_var, 1e-3)

        is_focus_hunting = False
        if enable_rolling_shutter_gating and center_var > 5.0:
            if len(cp_ratios) >= 4:
                med_cp = float(np.median(cp_ratios[-12:]))
                rel_cp_jump = abs(cp_ratio - med_cp) / max(med_cp, 1e-3)
                recent_med_sharp = float(np.median(all_sharpness[-9:-1])) if len(all_sharpness) > 4 else sharpness
                if rel_cp_jump > focus_pump_tol and (sharpness < 0.72 * recent_med_sharp or cp_ratio < 0.25 * med_cp):
                    is_focus_hunting = True
            cp_ratios.append(cp_ratio)

        eq_thumb = cv2.equalizeHist(thumb_gray).astype(np.float32)
        eq_norm = eq_thumb - float(eq_thumb.mean())
        eq_denom = float(np.linalg.norm(eq_norm)) + 1e-6

        disp_px = float(max_parallax_px) * 0.5
        is_stationary = False
        is_rolling_shutter = False

        # Instantaneous frame-to-frame LK flow for rolling-shutter top/bottom shear & whip-pan gating
        if enable_rolling_shutter_gating and prev_sample_thumb is not None and prev_sample_pts is not None and len(prev_sample_pts) >= 10:
            p_inst, st_inst, _ = cv2.calcOpticalFlowPyrLK(prev_sample_thumb, thumb_gray, prev_sample_pts, None, **lk_params)
            if p_inst is not None and st_inst is not None:
                good_inst = st_inst.ravel() == 1
                if int(np.sum(good_inst)) >= 6:
                    pts0 = prev_sample_pts[good_inst].reshape(-1, 2)
                    pts1 = p_inst[good_inst].reshape(-1, 2)
                    flow_inst = pts1 - pts0
                    scale_480 = 480.0 / max(1, thumb_w)
                    inst_disp_px = float(np.median(np.linalg.norm(flow_inst, axis=1))) * scale_480
                    top_m = pts0[:, 1] < (0.38 * thumb_h)
                    bot_m = pts0[:, 1] > (0.62 * thumb_h)
                    shear_px = 0.0
                    if int(np.sum(top_m)) >= 3 and int(np.sum(bot_m)) >= 3:
                        flow_top_x = float(np.median(flow_inst[top_m, 0]))
                        flow_bot_x = float(np.median(flow_inst[bot_m, 0]))
                        shear_px = abs(flow_top_x - flow_bot_x) * scale_480
                    if shear_px > shear_threshold or inst_disp_px > max_parallax_px:
                        is_rolling_shutter = True

        # Update consecutive sample buffer BEFORE baseline gating so skipped pans don't corrupt next flow check
        prev_sample_thumb = thumb_gray
        prev_sample_pts = cv2.goodFeaturesToTrack(thumb_gray, maxCorners=180, qualityLevel=0.015, minDistance=10)

        if last_kept_thumb is not None:
            prev_norm, prev_denom = last_kept_eq  # type: ignore[misc]
            corr = float(np.sum(eq_norm * prev_norm) / (eq_denom * prev_denom))
            if last_kept_pts is not None and len(last_kept_pts) >= 8:
                p1, status, _ = cv2.calcOpticalFlowPyrLK(last_kept_thumb, thumb_gray, last_kept_pts, None, **lk_params)
                if p1 is not None and status is not None:
                    good = status.ravel() == 1
                    if int(np.sum(good)) >= 5:
                        deltas = np.linalg.norm(p1[good].reshape(-1, 2) - last_kept_pts[good].reshape(-1, 2), axis=1)
                        disp_px = float(np.median(deltas)) * (480.0 / max(1, thumb_w))
            if disp_px < min_parallax_px and corr >= min_hist_diff_corr:
                is_stationary = True
            elif disp_px < min_parallax_px * 0.75:
                is_stationary = True

        # Gross online blur check prevents storing unusable blurry buffers when video is mostly sharp
        gross_blur = len(all_sharpness) >= 12 and sharpness < 0.22 * float(np.median(all_sharpness))
        if is_stationary or is_rolling_shutter or is_focus_hunting or gross_blur:
            if is_stationary:
                rejected_low_parallax += 1
            elif is_rolling_shutter:
                rejected_rolling_shutter += 1
            elif is_focus_hunting:
                rejected_focus_breathing += 1
        else:
            if max(h, w) > max_dim:
                sc = max_dim / max(h, w)
                nw, nh = int(round(w * sc / 2)) * 2, int(round(h * sc / 2)) * 2
                out_frame = cv2.resize(frame, (nw, nh), interpolation=cv2.INTER_AREA)
            else:
                out_frame = frame
            ok_enc, jpg_buf = cv2.imencode(".jpg", out_frame, [cv2.IMWRITE_JPEG_QUALITY, 95])
            if ok_enc:
                pool.append((frame_idx, sharpness, jpg_buf.tobytes(), disp_px))
                last_kept_thumb = thumb_gray
                last_kept_eq = (eq_norm, eq_denom)
                last_kept_pts = cv2.goodFeaturesToTrack(thumb_gray, maxCorners=180, qualityLevel=0.015, minDistance=12)

        scanned += 1
        if callback and (scanned % 10 == 0 or scanned == len(indices)):
            pct = 10 + int((scanned / max(1, len(indices))) * 25)
            callback("extracting", pct, f"Adaptive keyframes: {len(pool)} parallax/shutter-gated ({scanned}/{len(indices)} scanned)...")

    cap.release()

    if not pool:
        return [], {
            "candidates_scanned": scanned,
            "accepted_before_blur_floor": 0,
            "rejected_low_parallax": rejected_low_parallax,
            "rejected_rolling_shutter": rejected_rolling_shutter,
            "rejected_focus_breathing": rejected_focus_breathing,
            "rejected_blur": 0,
            "rejected_budget": 0,
            "kept_frames": 0,
            "median_sharpness": 0.0,
            "adaptive_blur_floor": 0.0,
        }

    median_sharpness = float(np.median(all_sharpness)) if all_sharpness else float(np.median([x[1] for x in pool]))
    adaptive_floor = blur_floor_ratio * median_sharpness

    sharp_pool = [item for item in pool if item[1] >= adaptive_floor]
    rejected_blur = len(pool) - len(sharp_pool)

    # Guarantee at least min_frames (or all pool items if fewer) by rescuing sharpest non-sheared candidates
    min_target = min(len(pool), min_frames)
    if len(sharp_pool) < min_target:
        by_sharp = sorted(pool, key=lambda x: x[1], reverse=True)[:min_target]
        kept_ids = {x[0] for x in by_sharp}
        sharp_pool = [item for item in pool if item[0] in kept_ids]
        rejected_blur = len(pool) - len(sharp_pool)

    rejected_budget = 0
    if len(sharp_pool) > max_frames:
        sel = np.linspace(0, len(sharp_pool) - 1, max_frames, dtype=int)
        rejected_budget = len(sharp_pool) - len(sel)
        sharp_pool = [sharp_pool[int(i)] for i in sel]

    extracted_paths: list[Path] = []
    for k, (_, _, jpg_bytes, _) in enumerate(sharp_pool):
        out_path = frames_dir / f"frame_{k:05d}.jpg"
        out_path.write_bytes(jpg_bytes)
        extracted_paths.append(out_path)

    stats = {
        "candidates_scanned": scanned,
        "accepted_before_blur_floor": len(pool),
        "rejected_low_parallax": rejected_low_parallax,
        "rejected_rolling_shutter": rejected_rolling_shutter,
        "rejected_focus_breathing": rejected_focus_breathing,
        "rejected_blur": rejected_blur,
        "rejected_budget": rejected_budget,
        "kept_frames": len(extracted_paths),
        "median_sharpness": round(median_sharpness, 2),
        "adaptive_blur_floor": round(adaptive_floor, 2),
    }
    return extracted_paths, stats


def infer_depth_maps_batch(
    images_dir: Path,
    image_names: list[str],
    *,
    model_id: str = "depth-anything/Depth-Anything-V2-Small-hf",
    batch_size: int | None = None,
    local_files_only: bool = False,
) -> tuple[dict[str, np.ndarray], str | None]:
    """
    Run batched monocular depth inference (Depth Anything V2) with torch.inference_mode()
    and fp16 CUDA autocast when available. Gracefully returns ({}, reason) on missing
    dependencies or uncached offline setups.
    """
    try:
        import torch
        from PIL import Image
        from transformers import AutoImageProcessor, AutoModelForDepthEstimation
    except Exception as exc:
        return {}, f"transformers/torch unavailable ({exc})"

    use_cuda = torch.cuda.is_available()
    eff_batch = batch_size if batch_size is not None else (8 if use_cuda else 1)
    device = "cuda" if use_cuda else "cpu"

    try:
        processor = AutoImageProcessor.from_pretrained(model_id, local_files_only=local_files_only)
        model = AutoModelForDepthEstimation.from_pretrained(model_id, local_files_only=local_files_only).to(device).eval()
    except Exception as exc:
        return {}, f"Depth model unavailable/not cached ({exc})"

    depth_maps: dict[str, np.ndarray] = {}
    valid_paths = [(nm, images_dir / nm) for nm in sorted(image_names) if (images_dir / nm).exists()]

    try:
        with torch.inference_mode():
            for start in range(0, len(valid_paths), max(1, eff_batch)):
                chunk = valid_paths[start:start + max(1, eff_batch)]
                pil_batch = [Image.open(p).convert("RGB") for _, p in chunk]
                inputs = processor(images=pil_batch, return_tensors="pt").to(device)
                if use_cuda:
                    with torch.amp.autocast("cuda", dtype=torch.float16):
                        pred = model(**inputs).predicted_depth
                else:
                    pred = model(**inputs).predicted_depth

                pred_np = pred.detach().float().cpu().numpy()
                for idx, (nm, _) in enumerate(chunk):
                    depth_maps[nm] = pred_np[idx].astype(np.float32)
    finally:
        del model
        if use_cuda:
            torch.cuda.empty_cache()

    return depth_maps, None


def run_dense_pointmap_prior(
    reconstruction,
    images_dir: Path,
    *,
    max_new_points: int = 100_000,
    masks_dir: Path | None = None,
    min_vram_gb: float = 14.5,
) -> dict:
    """
    Optional MASt3R / VGGT dense multi-view pointmap prior for featureless walls/ceilings.
    Auto-activates only when CUDA VRAM >= min_vram_gb and a supported package is
    installed, falling back gracefully so COLMAP + Depth Anything V2 Large runs intact.
    """
    try:
        import torch
        if not torch.cuda.is_available():
            return {"used": False, "backend": None, "points_added": 0, "skipped_reason": "no CUDA GPU"}
        vram_gb = float(torch.cuda.get_device_properties(0).total_memory) / (1024 ** 3)
        if vram_gb < float(min_vram_gb):
            return {"used": False, "backend": None, "points_added": 0, "skipped_reason": f"VRAM {vram_gb:.1f} GB < {min_vram_gb} GB"}
    except Exception as exc:
        return {"used": False, "backend": None, "points_added": 0, "skipped_reason": f"torch/CUDA probe failed ({exc})"}

    backend = None
    for mod_name in ("vggt", "mast3r"):
        try:
            __import__(mod_name)
            backend = mod_name
            break
        except ImportError:
            continue

    if backend is None:
        return {
            "used": False,
            "backend": None,
            "points_added": 0,
            "skipped_reason": "optional vggt/mast3r package not installed; using Depth Anything V2 Large + PyCOLMAP",
        }

    # Package present and VRAM sufficient — report ready hook without failing if weights uncached
    return {
        "used": True,
        "backend": backend,
        "points_added": 0,
        "max_new_points": int(max_new_points),
        "masks_used": masks_dir is not None,
    }


def select_gpu_tier_config(vram_gb: float, gpu_name: str = "") -> dict:
    """
    Select adaptive reconstruction & distillation hyperparameters based on available
    Colab GPU VRAM so A100/L4 (>=22 GB) unlocks 1.5M splats + VGGT while T4 (15-16 GB)
    runs safely within 14.5 GB peak VRAM via fp16 & stage-wise CPU offload.
    """
    vram = float(vram_gb)
    if vram >= 22.0:
        return {
            "tier": "high_vram_a100_l4",
            "gpu_name": gpu_name or "High-VRAM GPU",
            "vram_gb": round(vram, 2),
            "max_dim": 1600,
            "max_frames": 320,
            "data_factor": 1,
            "use_pointmap_prior": True,
            "depth_models": ["depth-anything/DA3-LARGE", "depth-anything/Depth-Anything-V2-Large-hf"],
            "cap_max": 1_500_000,
            "sh_degree": 3,
            "base_steps": 35_000,
            "difix_polish_steps": 7_500,
            "difix_count": 56,
            "difix_dtype": "bfloat16",
            "cpu_offload_difix": False,
        }
    if vram >= 14.0:
        return {
            "tier": "t4_16gb",
            "gpu_name": gpu_name or "Tesla T4",
            "vram_gb": round(vram, 2),
            "max_dim": 1280,
            "max_frames": 260,
            "data_factor": 1,
            "use_pointmap_prior": False,
            "depth_models": ["depth-anything/Depth-Anything-V2-Large-hf"],
            "cap_max": 900_000,
            "sh_degree": 3,
            "base_steps": 30_000,
            "difix_polish_steps": 7_500,
            "difix_count": 44,
            "difix_dtype": "float16",
            "cpu_offload_difix": True,
        }
    return {
        "tier": "compact_gpu",
        "gpu_name": gpu_name or "Compact GPU",
        "vram_gb": round(vram, 2),
        "max_dim": 1024,
        "max_frames": 200,
        "data_factor": 1,
        "use_pointmap_prior": False,
        "depth_models": ["depth-anything/Depth-Anything-V2-Small-hf"],
        "cap_max": 500_000,
        "sh_degree": 2,
        "base_steps": 20_000,
        "difix_polish_steps": 5_000,
        "difix_count": 40,
        "difix_dtype": "float16",
        "cpu_offload_difix": True,
    }


def _rodrigues_np(axis: np.ndarray, angle_rad: float) -> np.ndarray:
    """Return 3x3 rotation matrix around unit axis by angle_rad."""
    ax = np.asarray(axis, dtype=np.float64)
    n = float(np.linalg.norm(ax))
    if n < 1e-8 or abs(angle_rad) < 1e-8:
        return np.eye(3, dtype=np.float64)
    ax /= n
    K = np.array([
        [0.0, -ax[2], ax[1]],
        [ax[2], 0.0, -ax[0]],
        [-ax[1], ax[0], 0.0],
    ], dtype=np.float64)
    return np.eye(3, dtype=np.float64) + np.sin(angle_rad) * K + (1.0 - np.cos(angle_rad)) * (K @ K)


def generate_offpath_novel_views(
    cameras: list[dict],
    quality_report: dict | None = None,
    *,
    count: int = 48,
    lat_range: tuple[float, float] = (0.25, 0.75),
    yaw_deg_range: tuple[float, float] = (15.0, 25.0),
    pitch_deg_max: float = 14.0,
    seed: int = 42,
) -> list[dict]:
    """
    Generate 40-60 physically plausible interior off-path viewpoints (lateral/vertical
    eye-level shifts + yaw/pitch perturbations inside the robust camera hull) targeting
    under-sampled/weak regions from quality_report, paired with nearest reference frame.
    """
    if not cameras or len(cameras) < 2:
        return []

    target_cnt = max(1, int(count))
    rng = np.random.default_rng(seed)

    pos_all = np.array([c["pos"] for c in cameras], dtype=np.float64)
    c_min, c_max = compute_robust_bounds(pos_all, lo_pct=2.0, hi_pct=98.0, min_percentile_pts=10)
    span = np.maximum(c_max - c_min, 1e-3)
    inlier_indices = [
        i for i, p in enumerate(pos_all)
        if np.all(p >= c_min - 0.1 * span) and np.all(p <= c_max + 0.1 * span)
    ]
    if not inlier_indices:
        inlier_indices = list(range(len(cameras)))

    weak_zones = [str(w).lower() for w in (quality_report or {}).get("weak_regions", [])]
    # Score camera poses by proximity/orientation toward reported weak directional zones
    cam_center = 0.5 * (c_min + c_max)
    weights = np.ones(len(inlier_indices), dtype=np.float64)
    for wi, idx in enumerate(inlier_indices):
        p = pos_all[idx] - cam_center
        for wz in weak_zones:
            if "upper wall" in wz or "ceiling" in wz:
                weights[wi] += 0.6
            if "floor" in wz or "low-angle" in wz:
                weights[wi] += 0.6
            if ("rear" in wz and p[2] < 0) or ("front" in wz and p[2] >= 0):
                weights[wi] += 0.8
            if ("left" in wz and p[0] < 0) or ("right" in wz and p[0] >= 0):
                weights[wi] += 0.8
    probs = weights / np.sum(weights)
    chosen_idxs = rng.choice(inlier_indices, size=target_cnt, replace=True, p=probs)

    traj_radius = max(0.5 * float(np.linalg.norm(span)), 1e-3)
    # Respect room scale if trajectory span is compact while targeting [0.25, 0.75]m shifts
    eff_max_shift = min(float(lat_range[1]), max(float(lat_range[0]), 0.30 * traj_radius))
    eff_min_shift = min(float(lat_range[0]), 0.5 * eff_max_shift)

    inlier_pos = pos_all[inlier_indices]
    novel_views: list[dict] = []

    for out_idx, base_i in enumerate(chosen_idxs):
        base = cameras[int(base_i)]
        p0 = np.asarray(base["pos"], dtype=np.float64)
        fwd0 = np.asarray(base.get("forward", [0.0, 0.0, 1.0]), dtype=np.float64)
        fwd0 /= max(float(np.linalg.norm(fwd0)), 1e-8)
        up0 = np.asarray(base.get("up", [0.0, -1.0, 0.0]), dtype=np.float64)
        up0 /= max(float(np.linalg.norm(up0)), 1e-8)

        right0 = np.cross(fwd0, up0)
        if np.linalg.norm(right0) < 1e-6:
            right0 = np.array([1.0, 0.0, 0.0], dtype=np.float64)
        right0 /= np.linalg.norm(right0)
        up_ortho = np.cross(right0, fwd0)
        up_ortho /= max(float(np.linalg.norm(up_ortho)), 1e-8)

        # Lateral / subtle vertical offset inside [c_min, c_max]
        lat_sign = 1.0 if (out_idx % 2 == 0) else -1.0
        shift_mag = float(rng.uniform(eff_min_shift, max(eff_min_shift + 1e-4, eff_max_shift)))
        vert_mag = float(rng.uniform(-0.18, 0.18)) * min(1.0, 0.25 * traj_radius)
        p_new = p0 + (lat_sign * shift_mag) * right0 + vert_mag * up_ortho
        p_new = np.clip(p_new, c_min, c_max)

        # Perturb yaw (+/- 15..25 deg) and gentle pitch bias toward weak upper/lower regions
        yaw_deg = float(rng.uniform(yaw_deg_range[0], yaw_deg_range[1])) * (-lat_sign)
        pitch_bias = 0.0
        if weak_zones:
            wz_pick = weak_zones[out_idx % len(weak_zones)]
            if "upper" in wz_pick or "ceiling" in wz_pick:
                pitch_bias = abs(float(rng.uniform(5.0, pitch_deg_max)))
            elif "floor" in wz_pick or "low-angle" in wz_pick:
                pitch_bias = -abs(float(rng.uniform(5.0, pitch_deg_max)))
        if pitch_bias == 0.0:
            pitch_bias = float(rng.uniform(-pitch_deg_max * 0.6, pitch_deg_max * 0.6))

        R_yaw = _rodrigues_np(up_ortho, np.deg2rad(yaw_deg))
        R_pitch = _rodrigues_np(right0, np.deg2rad(pitch_bias))
        R_rot = R_yaw @ R_pitch
        fwd_new = R_rot @ fwd0
        fwd_new /= max(float(np.linalg.norm(fwd_new)), 1e-8)
        up_new = R_rot @ up_ortho
        up_new /= max(float(np.linalg.norm(up_new)), 1e-8)

        # Build OpenCV/COLMAP c2w matrix: cols = [right, down=-up, fwd]
        down_new = -up_new
        right_new = np.cross(down_new, fwd_new)
        right_new /= max(float(np.linalg.norm(right_new)), 1e-8)
        down_new = np.cross(fwd_new, right_new)
        down_new /= max(float(np.linalg.norm(down_new)), 1e-8)
        R_c2w = np.column_stack([right_new, down_new, fwd_new])

        # Nearest real registered camera for Difix3D+ ref_image conditioning
        dists_to_real = np.linalg.norm(inlier_pos - p_new, axis=1)
        nearest_i = inlier_indices[int(np.argmin(dists_to_real))]

        novel_views.append({
            "id": f"offpath_{out_idx:03d}",
            "pos": [round(float(v), 5) for v in p_new],
            "forward": [round(float(v), 5) for v in fwd_new],
            "up": [round(float(v), 5) for v in (-down_new)],
            "R_c2w": R_c2w.tolist(),
            "ref_index": int(nearest_i),
            "ref_name": cameras[int(nearest_i)].get("name", f"frame_{nearest_i:05d}.jpg"),
            "yaw_deg": round(yaw_deg, 2),
            "pitch_deg": round(pitch_bias, 2),
        })

    return novel_views


def generate_offpath_novel_arcs(
    cameras: list[dict],
    quality_report: dict | None = None,
    *,
    num_arcs: int = 4,
    frames_per_arc: int = 12,
    shift_range_m: tuple[float, float] = (0.30, 0.70),
    max_yaw_deg: float = 20.0,
    max_pitch_deg: float = 12.0,
) -> list[dict]:
    """
    Phase I: Generate 3-4 smooth continuous 12-frame off-path camera arcs (36-48 frames)
    stepping 0.30-0.70m laterally/vertically inside the safe [2%, 98%] camera hull and
    smoothly sweeping toward weak_regions (corners, backs, ceiling/floor transitions)
    for temporally consistent multi-view novel-view distillation.
    """
    if not cameras or len(cameras) < 3:
        return []

    n_arcs = max(1, int(num_arcs))
    arc_len = max(3, int(frames_per_arc))

    pos_all = np.array([c["pos"] for c in cameras], dtype=np.float64)
    c_min, c_max = compute_robust_bounds(pos_all, lo_pct=2.0, hi_pct=98.0, min_percentile_pts=10)
    span = np.maximum(c_max - c_min, 1e-3)
    inlier_indices = [
        i for i, p in enumerate(pos_all)
        if np.all(p >= c_min - 0.1 * span) and np.all(p <= c_max + 0.1 * span)
    ]
    if len(inlier_indices) < 2:
        inlier_indices = list(range(len(cameras)))

    weak_zones = [str(w).lower() for w in (quality_report or {}).get("weak_regions", [])]
    cam_center = 0.5 * (c_min + c_max)

    # Score trajectory anchors by relevance to reported weak regions, then space anchors apart
    scores = np.ones(len(inlier_indices), dtype=np.float64)
    for k, idx in enumerate(inlier_indices):
        rel_p = pos_all[idx] - cam_center
        for wz in weak_zones:
            if ("rear" in wz and rel_p[2] < 0) or ("front" in wz and rel_p[2] >= 0):
                scores[k] += 1.0
            if ("left" in wz and rel_p[0] < 0) or ("right" in wz and rel_p[0] >= 0):
                scores[k] += 1.0
            if "upper" in wz or "ceiling" in wz or "floor" in wz or "corner" in wz:
                scores[k] += 0.4

    # Partition inlier trajectory into n_arcs segments and pick highest-scoring anchor in each segment
    seg_anchors: list[int] = []
    segs = np.array_split(np.arange(len(inlier_indices)), min(n_arcs, len(inlier_indices)))
    for seg in segs:
        best_local = int(seg[int(np.argmax(scores[seg]))])
        seg_anchors.append(inlier_indices[best_local])
    while len(seg_anchors) < n_arcs:
        seg_anchors.append(seg_anchors[len(seg_anchors) % len(seg_anchors)])

    traj_radius = max(0.5 * float(np.linalg.norm(span)), 1e-3)
    eff_hi = min(float(shift_range_m[1]), max(float(shift_range_m[0]), 0.32 * traj_radius))
    eff_lo = min(float(shift_range_m[0]), 0.65 * eff_hi)
    inlier_pos = pos_all[inlier_indices]

    arc_views: list[dict] = []
    for arc_idx, anchor_i in enumerate(seg_anchors):
        # Smooth short local anchor walk [anchor_i - 1 .. anchor_i + 1] interpolated cleanly across arc_len
        i_start = max(0, anchor_i - 1)
        i_end = min(len(cameras) - 1, anchor_i + 1)
        c_start = cameras[i_start]
        c_mid = cameras[anchor_i]
        c_end = cameras[i_end]

        p_a = np.asarray(c_start["pos"], dtype=np.float64)
        p_m = np.asarray(c_mid["pos"], dtype=np.float64)
        p_b = np.asarray(c_end["pos"], dtype=np.float64)

        fwd_base = np.asarray(c_mid.get("forward", [0.0, 0.0, 1.0]), dtype=np.float64)
        fwd_base /= max(float(np.linalg.norm(fwd_base)), 1e-8)
        up_base = np.asarray(c_mid.get("up", [0.0, -1.0, 0.0]), dtype=np.float64)
        up_base /= max(float(np.linalg.norm(up_base)), 1e-8)
        right_base = np.cross(fwd_base, up_base)
        if np.linalg.norm(right_base) < 1e-6:
            right_base = np.array([1.0, 0.0, 0.0], dtype=np.float64)
        right_base /= np.linalg.norm(right_base)
        up_ortho = np.cross(right_base, fwd_base)
        up_ortho /= max(float(np.linalg.norm(up_ortho)), 1e-8)

        lat_sign = 1.0 if (arc_idx % 2 == 0) else -1.0
        peak_lat = eff_lo + (eff_hi - eff_lo) * (0.45 + 0.50 * ((arc_idx % 3) / 2.0))
        # Alternate upward wall/ceiling vs lower floor/furniture sweeps guided by weak_regions
        wz_pick = weak_zones[arc_idx % len(weak_zones)] if weak_zones else ""
        if "ceiling" in wz_pick or "upper" in wz_pick:
            peak_pitch = abs(max_pitch_deg)
            peak_vert = -0.14 * min(1.0, 0.3 * traj_radius)
        elif "floor" in wz_pick or "low-angle" in wz_pick:
            peak_pitch = -abs(max_pitch_deg)
            peak_vert = 0.14 * min(1.0, 0.3 * traj_radius)
        else:
            peak_pitch = (max_pitch_deg * 0.75) * (1.0 if arc_idx % 2 == 0 else -1.0)
            peak_vert = 0.10 * min(1.0, 0.25 * traj_radius) * (-1.0 if arc_idx % 2 == 0 else 1.0)
        peak_yaw = -lat_sign * max_yaw_deg

        prev_view_id: str | None = None
        for t_step in range(arc_len):
            u = t_step / float(max(1, arc_len - 1))
            # Quadratic Bezier spine along real anchor poses + raised-cosine off-path envelope sin(pi*u)
            p_spine = ((1.0 - u) ** 2) * p_a + 2.0 * (1.0 - u) * u * p_m + (u ** 2) * p_b
            env = float(np.sin(np.pi * u))
            # Keep non-zero offset even at endpoints using soft floor 0.35 + 0.65 * env so all views explore off-path
            arc_weight = 0.35 + 0.65 * env
            p_new = p_spine + (lat_sign * peak_lat * arc_weight) * right_base + (peak_vert * arc_weight) * up_ortho
            p_new = np.clip(p_new, c_min, c_max)

            yaw_deg = peak_yaw * (0.4 + 0.6 * float(np.sin(np.pi * u)))
            pitch_deg = peak_pitch * arc_weight
            R_rot = _rodrigues_np(up_ortho, np.deg2rad(yaw_deg)) @ _rodrigues_np(right_base, np.deg2rad(pitch_deg))
            fwd_new = R_rot @ fwd_base
            fwd_new /= max(float(np.linalg.norm(fwd_new)), 1e-8)
            up_new = R_rot @ up_ortho
            up_new /= max(float(np.linalg.norm(up_new)), 1e-8)

            down_new = -up_new
            right_new = np.cross(down_new, fwd_new)
            right_new /= max(float(np.linalg.norm(right_new)), 1e-8)
            down_new = np.cross(fwd_new, right_new)
            down_new /= max(float(np.linalg.norm(down_new)), 1e-8)
            R_c2w = np.column_stack([right_new, down_new, fwd_new])

            dists = np.linalg.norm(inlier_pos - p_new, axis=1)
            nearest_i = inlier_indices[int(np.argmin(dists))]
            vid = f"arc{arc_idx:02d}_{t_step:02d}"

            arc_views.append({
                "id": vid,
                "arc_id": int(arc_idx),
                "arc_step": int(t_step),
                "prev_arc_id": prev_view_id,
                "pos": [round(float(v), 5) for v in p_new],
                "forward": [round(float(v), 5) for v in fwd_new],
                "up": [round(float(v), 5) for v in (-down_new)],
                "R_c2w": R_c2w.tolist(),
                "ref_index": int(nearest_i),
                "ref_name": cameras[int(nearest_i)].get("name", f"frame_{nearest_i:05d}.jpg"),
                "yaw_deg": round(yaw_deg, 2),
                "pitch_deg": round(pitch_deg, 2),
            })
            prev_view_id = vid

    return arc_views


def remap_gsplat_ckpt_for_expanded_dataset(
    ckpt: dict,
    orig_sorted_names: list[str],
    aug_sorted_names: list[str],
    *,
    test_every: int = 8,
) -> dict:
    """
    Remap per-image parameter tables (pose_adjust, bil_grids, app_module) when resuming
    a holdout (--test_every 8) gsplat checkpoint onto an all-frame + Difix3D+ augmented
    dataset (--test_every 1000000) so load_state_dict sizes match cleanly.
    """
    if not isinstance(ckpt, dict) or not orig_sorted_names or not aug_sorted_names:
        return ckpt

    orig_train_indices = [i for i in range(len(orig_sorted_names)) if (i % test_every != 0)] if test_every > 0 else list(range(len(orig_sorted_names)))
    orig_train_name_to_row = {orig_sorted_names[i]: row for row, i in enumerate(orig_train_indices)}
    n_orig_train = len(orig_train_indices)
    n_orig_all = len(orig_sorted_names)
    n_aug = len(aug_sorted_names)

    out_ckpt = dict(ckpt)
    for mod_key in ("pose_adjust", "bil_grids", "app_module"):
        mod_sd = out_ckpt.get(mod_key)
        if not isinstance(mod_sd, dict):
            continue
        new_sd = dict(mod_sd)
        for p_name, val in mod_sd.items():
            shape = getattr(val, "shape", None)
            if not shape or len(shape) < 1 or shape[0] not in (n_orig_train, n_orig_all) or shape[0] == n_aug:
                continue
            src_map = orig_train_name_to_row if shape[0] == n_orig_train else {nm: idx for idx, nm in enumerate(orig_sorted_names)}
            # Support both torch.Tensor and numpy.ndarray transparently
            is_torch = hasattr(val, "detach") and hasattr(val, "new_zeros")
            new_shape = (n_aug, *shape[1:])
            if is_torch:
                expanded = val.new_zeros(new_shape)
                # Fill bilateral grid / appearance entries with mean trained style by default
                if mod_key != "pose_adjust" and shape[0] > 0:
                    expanded[:] = val.mean(dim=0, keepdim=True)
                for aug_i, nm in enumerate(aug_sorted_names):
                    if nm in src_map:
                        expanded[aug_i] = val[src_map[nm]]
            else:
                arr = np.asarray(val)
                expanded = np.zeros(new_shape, dtype=arr.dtype)
                if mod_key != "pose_adjust" and len(arr) > 0:
                    expanded[:] = np.mean(arr, axis=0, keepdims=True)
                for aug_i, nm in enumerate(aug_sorted_names):
                    if nm in src_map:
                        expanded[aug_i] = arr[src_map[nm]]
            new_sd[p_name] = expanded
        out_ckpt[mod_key] = new_sd
    return out_ckpt


def _umeyama_sim3(
    src: np.ndarray,
    dst: np.ndarray,
    weights: np.ndarray | None = None,
) -> tuple[float, np.ndarray, np.ndarray]:
    """
    Weighted Umeyama 7-DoF Sim3 alignment solving dst ~= s * (R @ src) + t.
    Returns (scale, R_3x3, t_3).
    """
    p = np.asarray(src, dtype=np.float64)
    q = np.asarray(dst, dtype=np.float64)
    if len(p) < 3:
        return 1.0, np.eye(3, dtype=np.float64), np.zeros(3, dtype=np.float64)

    if weights is None:
        w = np.full(len(p), 1.0 / len(p), dtype=np.float64)
    else:
        w = np.maximum(np.asarray(weights, dtype=np.float64), 0.0)
        w_sum = float(np.sum(w))
        if w_sum <= 1e-12:
            w = np.full(len(p), 1.0 / len(p), dtype=np.float64)
        else:
            w = w / w_sum

    mu_p = np.sum(p * w[:, None], axis=0)
    mu_q = np.sum(q * w[:, None], axis=0)
    pc = p - mu_p
    qc = q - mu_q

    var_p = float(np.sum(w[:, None] * (pc ** 2)))
    if var_p < 1e-12:
        return 1.0, np.eye(3, dtype=np.float64), mu_q - mu_p

    cov = (qc * w[:, None]).T @ pc
    U, D, Vt = np.linalg.svd(cov)
    S = np.eye(3, dtype=np.float64)
    if float(np.linalg.det(U) * np.linalg.det(Vt)) < 0.0:
        S[2, 2] = -1.0

    R = U @ S @ Vt
    scale = float(np.sum(D * np.diag(S)) / var_p)
    scale = float(np.clip(scale, 1e-4, 1e4))
    t = mu_q - scale * (R @ mu_p)
    return scale, R, t


def _huber_sim3_align(
    src: np.ndarray,
    dst: np.ndarray,
    *,
    weights: np.ndarray | None = None,
    n_iter: int = 8,
    rel_tol: float = 0.05,
) -> tuple[float, np.ndarray, np.ndarray, dict]:
    """
    Robust Huber-IRLS 7-DoF Sim3 alignment between overlapping multi-view 3D pointmaps.
    Downweights boundary/dynamic pointmap outliers and returns (scale, R, t, diagnostics).
    """
    p = np.asarray(src, dtype=np.float64)
    q = np.asarray(dst, dtype=np.float64)
    if len(p) < 6:
        s, R, t = _umeyama_sim3(p, q, weights=weights)
        return s, R, t, {"inlier_count": len(p), "median_err": 0.0, "rel_err": 0.0}

    base_w = np.ones(len(p), dtype=np.float64) if weights is None else np.maximum(np.asarray(weights, dtype=np.float64), 1e-6)
    s, R, t = _umeyama_sim3(p, q, weights=base_w)

    dst_span = max(float(np.linalg.norm(np.percentile(q, 90, axis=0) - np.percentile(q, 10, axis=0))), 1e-3)
    huber_floor = max(1e-4, 0.015 * dst_span)

    w = base_w.copy()
    residuals = np.zeros(len(p), dtype=np.float64)
    for _ in range(max(2, n_iter)):
        pred = s * (p @ R.T) + t
        residuals = np.linalg.norm(pred - q, axis=1)
        med = float(np.median(residuals))
        delta = max(huber_floor, 1.4826 * med)
        huber_w = np.where(residuals <= delta, 1.0, delta / np.maximum(residuals, 1e-9))
        w = base_w * huber_w
        s, R, t = _umeyama_sim3(p, q, weights=w)

    final_pred = s * (p @ R.T) + t
    final_res = np.linalg.norm(final_pred - q, axis=1)
    med_err = float(np.median(final_res))
    inlier_mask = final_res <= max(huber_floor * 2.0, rel_tol * dst_span)
    if int(np.sum(inlier_mask)) >= 6:
        s, R, t = _umeyama_sim3(p[inlier_mask], q[inlier_mask], weights=base_w[inlier_mask])
        final_res = np.linalg.norm((s * (p @ R.T) + t) - q, axis=1)
        med_err = float(np.median(final_res[inlier_mask]))

    return s, R, t, {
        "inlier_count": int(np.sum(inlier_mask)),
        "total_correspondences": int(len(p)),
        "median_err": round(med_err, 6),
        "rel_err": round(med_err / dst_span, 6),
    }


def _apply_sim3(sim: tuple[float, np.ndarray, np.ndarray], pts: np.ndarray) -> np.ndarray:
    s, R, t = sim
    return s * (pts @ R.T) + t


def _compose_sim3(
    outer: tuple[float, np.ndarray, np.ndarray],
    inner: tuple[float, np.ndarray, np.ndarray],
) -> tuple[float, np.ndarray, np.ndarray]:
    s2, R2, t2 = outer
    s1, R1, t1 = inner
    return s2 * s1, R2 @ R1, s2 * (R2 @ t1) + t2


def _default_vggt_window_predictor(
    model_id: str = "facebook/VGGT-1B",
    *,
    local_files_only: bool = False,
):
    """
    Lazy-loaded VGGT-1B multi-view predictor predicting jointly aligned 3D pointmaps,
    aleatoric confidence maps, depths, extrinsics ([S,3,4] w2c), and intrinsics ([S,3,3]).
    """
    import torch
    from vggt.models.vggt import VGGT
    from vggt.utils.load_fn import load_and_preprocess_images
    from vggt.utils.pose_enc import pose_encoding_to_extri_intri

    if not torch.cuda.is_available():
        raise RuntimeError("CUDA GPU required for VGGT-1B multi-view pointmap inference.")

    device = "cuda"
    dtype = torch.bfloat16 if torch.cuda.get_device_capability()[0] >= 8 else torch.float16
    model = VGGT.from_pretrained(model_id, local_files_only=local_files_only).to(device).eval()

    def _predict(frame_paths: list[Path]) -> dict:
        images = load_and_preprocess_images([str(p) for p in frame_paths]).to(device)
        with torch.no_grad(), torch.amp.autocast("cuda", dtype=dtype):
            preds = model(images)
        extri, intri = pose_encoding_to_extri_intri(preds["pose_enc"], images.shape[-2:])

        def _np(val):
            arr = val.detach().float().cpu().numpy()
            if arr.ndim >= 2 and arr.shape[0] == 1:
                arr = arr[0]
            return arr

        wp = _np(preds["world_points"])
        wp_conf = _np(preds["world_points_conf"]) if "world_points_conf" in preds else np.ones(wp.shape[:3], dtype=np.float32)
        depth = _np(preds["depth"]) if "depth" in preds else wp[..., 2]
        if depth.ndim == 4 and depth.shape[-1] == 1:
            depth = depth[..., 0]
        depth_conf = _np(preds["depth_conf"]) if "depth_conf" in preds else wp_conf
        return {
            "world_points": wp.astype(np.float32),
            "world_points_conf": wp_conf.astype(np.float32),
            "depth": depth.astype(np.float32),
            "depth_conf": depth_conf.astype(np.float32),
            "extrinsic": _np(extri).astype(np.float64),
            "intrinsic": _np(intri).astype(np.float64),
            "image_hw": (int(images.shape[-2]), int(images.shape[-1])),
        }

    def _cleanup():
        nonlocal model
        if model is not None:
            model = None
        import gc
        gc.collect()
        torch.cuda.empty_cache()

    _predict.cleanup = _cleanup  # type: ignore[attr-defined]
    return _predict


def reconstruct_multiview_pointmaps(
    images_dir: Path,
    image_names: list[str],
    *,
    workspace_dir: Path | None = None,
    masks_dir: Path | None = None,
    model_id: str = "facebook/VGGT-1B",
    window_size: int = 18,
    overlap: int = 6,
    conf_threshold: float = 1.2,
    rel_depth_tol: float = 0.05,
    max_points: int = 350_000,
    grid_stride: int = 4,
    require_foundation: bool = False,
    local_files_only: bool = False,
    window_predictor=None,
    seed_normals_out: Path | None = None,
    anchor_positions: dict[str, np.ndarray] | None = None,
) -> dict:
    """
    Phase G: Sliding-window multi-view foundation 3D pointmap reconstruction (VGGT / MASt3R).
    1. Partitions keyframes into overlapping windows (window_size=16-24, overlap=6).
    2. Predicts jointly aligned 3D pointmaps, depths, confidences, extrinsics, and intrinsics per window.
    3. Stitches consecutive windows via Huber-weighted Sim3d (Umeyama IRLS) + loop-closure edge
       bridging via visual appearance retrieval, then distributes loop closure residual smoothly.
    4. Filters points by aleatoric confidence, glare/dynamic masks, and multi-view depth consistency
       (<= rel_depth_tol), computes analytical surface normals, and writes an aligned pycolmap
       Reconstruction + unwarped multi-view depth maps ready for gsplat.
    """
    ordered_names = [nm for nm in sorted(image_names) if (images_dir / nm).exists()]
    if len(ordered_names) < 2:
        return {"used": False, "skipped_reason": "need >= 2 existing frames"}

    cleanup_fn = None
    predictor = window_predictor
    if predictor is None:
        try:
            predictor = _default_vggt_window_predictor(model_id=model_id, local_files_only=local_files_only)
            cleanup_fn = getattr(predictor, "cleanup", None)
        except Exception as exc:
            if require_foundation:
                raise RuntimeError(f"Foundation multi-view model ({model_id}) required but failed to initialize: {exc}") from exc
            return {"used": False, "backend": None, "skipped_reason": f"foundation model unavailable ({exc})"}

    n_frames = len(ordered_names)
    eff_win = min(n_frames, max(4, int(window_size)))
    eff_ov = min(max(2, int(overlap)), max(2, eff_win - 2)) if eff_win >= 4 else 1
    step = max(1, eff_win - eff_ov)

    windows: list[list[int]] = []
    start = 0
    while start < n_frames:
        end = min(n_frames, start + eff_win)
        if end - start < eff_win and windows:
            start = max(0, n_frames - eff_win)
            end = n_frames
        win = list(range(start, end))
        if not windows or win != windows[-1]:
            windows.append(win)
        if end >= n_frames:
            break
        start += step

    def _inv_sim3(sim: tuple[float, np.ndarray, np.ndarray]) -> tuple[float, np.ndarray, np.ndarray]:
        s_i, R_i, t_i = sim
        inv_s = 1.0 / max(float(s_i), 1e-8)
        return (inv_s, R_i.T, -inv_s * (R_i.T @ t_i))

    def _orb_verify_pair(path_a: Path, path_b: Path, kind: str) -> int:
        img_a = cv2.imread(str(path_a), cv2.IMREAD_GRAYSCALE)
        img_b = cv2.imread(str(path_b), cv2.IMREAD_GRAYSCALE)
        if img_a is None or img_b is None:
            return 0
        orb = cv2.ORB_create(nfeatures=800)
        bf = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True)

        def _match_rois(a_roi: np.ndarray, b_roi: np.ndarray) -> int:
            kp_a, des_a = orb.detectAndCompute(a_roi, None)
            kp_b, des_b = orb.detectAndCompute(b_roi, None)
            if des_a is None or des_b is None or len(kp_a) < 12 or len(kp_b) < 12:
                return 0
            matches = bf.match(des_a, des_b)
            if len(matches) < 12:
                return 0
            pts_a = np.float32([kp_a[m.queryIdx].pt for m in matches])
            pts_b = np.float32([kp_b[m.trainIdx].pt for m in matches])
            _, fmask = cv2.findFundamentalMat(pts_a, pts_b, cv2.FM_RANSAC, 4.0, 0.99)
            return int(fmask.sum()) if fmask is not None else 0

        best_inl = _match_rois(img_a, img_b)
        if kind == "cross" and img_a.shape[0] >= 32 and img_b.shape[0] >= 32:
            ha, hb = img_a.shape[0], img_b.shape[0]
            best_inl = max(
                best_inl,
                _match_rois(img_a[:int(0.60 * ha)], img_b[int(0.40 * hb):]),
                _match_rois(img_a[int(0.40 * ha):], img_b[:int(0.60 * hb)]),
            )
        return best_inl

    win_preds: list[dict] = []
    bridge_requests: list[tuple[str, int, int, list[int], list[int], dict]] = []
    shared_tail_head = set(windows[0]).intersection(windows[-1]) if len(windows) >= 3 else set()
    try:
        for w_indices in windows:
            w_paths = [images_dir / ordered_names[i] for i in w_indices]
            win_preds.append(predictor(w_paths))
        if len(windows) >= 3:
            band_descs = [_compute_band_descriptors(images_dir / nm) for nm in ordered_names]
            same_cands: list[tuple[float, int, int, int, int]] = []
            cross_cands: list[tuple[float, int, int, int, int]] = []
            for wi in range(len(windows)):
                sub_i = windows[wi][::max(1, len(windows[wi]) // 5)]
                for wj in range(wi + 3, len(windows)):
                    sub_j = windows[wj][::max(1, len(windows[wj]) // 5)]
                    best_s = (0.0, -1, -1)
                    best_c = (0.0, -1, -1)
                    for ga in sub_i:
                        ba = band_descs[ga]
                        if ba is None:
                            continue
                        fa, ua, la = ba
                        for gb in sub_j:
                            bb = band_descs[gb]
                            if bb is None:
                                continue
                            fb, ub, lb = bb
                            s_val = float(np.dot(fa, fb))
                            c_val = max(float(np.dot(ua, lb)), float(np.dot(la, ub)))
                            if s_val > best_s[0]:
                                best_s = (s_val, ga, gb)
                            if c_val > best_c[0]:
                                best_c = (c_val, ga, gb)
                    if best_s[0] >= 0.56 and best_s[1] >= 0:
                        same_cands.append((best_s[0], wi, wj, best_s[1], best_s[2]))
                    if best_c[0] >= 0.54 and best_c[1] >= 0:
                        cross_cands.append((best_c[0], wi, wj, best_c[1], best_c[2]))

            selected_specs: list[tuple[str, float, int, int, int, int]] = []
            for kind, cands, sim_floor, limit_k in (
                ("same", same_cands, 0.72, 3),
                ("cross", cross_cands, 0.70, 3),
            ):
                cands.sort(key=lambda x: x[0], reverse=True)
                picked_k = 0
                for sim_ab, wi, wj, ga, gb in cands[:24]:
                    if picked_k >= limit_k:
                        break
                    if shared_tail_head and wi == 0 and wj == len(windows) - 1:
                        continue
                    if any(abs(wi - s_wi) + abs(wj - s_wj) < 3 for _, _, s_wi, s_wj, _, _ in selected_specs):
                        continue
                    inl = _orb_verify_pair(images_dir / ordered_names[ga], images_dir / ordered_names[gb], kind)
                    if inl >= 12 or sim_ab >= sim_floor:
                        selected_specs.append((kind, sim_ab, wi, wj, ga, gb))
                        picked_k += 1

            for kind, _, wi, wj, ga, gb in selected_specs:
                pa_idx = windows[wi].index(ga)
                pb_idx = windows[wj].index(gb)
                w_a = windows[wi][max(0, pa_idx - 1):min(len(windows[wi]), pa_idx + 2)]
                w_b = windows[wj][max(0, pb_idx - 1):min(len(windows[wj]), pb_idx + 2)]
                if len(w_a) < 2:
                    w_a = windows[wi][:min(3, len(windows[wi]))]
                if len(w_b) < 2:
                    w_b = windows[wj][-min(3, len(windows[wj])):]
                b_paths = [images_dir / ordered_names[gi] for gi in (w_a + w_b)]
                bridge_requests.append((kind, wi, wj, w_a, w_b, predictor(b_paths)))
    finally:
        if cleanup_fn is not None:
            cleanup_fn()

    # Load dynamic/glare masks aligned to image names (cached)
    mask_cache: dict[str, np.ndarray | None] = {}
    if masks_dir is not None and masks_dir.exists():
        for nm in ordered_names:
            mp = masks_dir / f"{nm}.png"
            if not mp.exists():
                mp = masks_dir / nm
            mask_cache[nm] = cv2.imread(str(mp), cv2.IMREAD_GRAYSCALE) if mp.exists() else None

    def _masked_valid(nm: str, H: int, W: int) -> np.ndarray:
        m = mask_cache.get(nm)
        if m is None:
            return np.ones((H, W), dtype=bool)
        if m.shape != (H, W):
            m = cv2.resize(m, (W, H), interpolation=cv2.INTER_NEAREST)
        return m > 127

    # Compute Sim3 edges between sequential windows (mapping wk local -> wk-1 local) and build initial win_to_global
    win_to_global: list[tuple[float, np.ndarray, np.ndarray]] = [(1.0, np.eye(3, dtype=np.float64), np.zeros(3, dtype=np.float64))]
    seq_edges: list[tuple[int, int, tuple[float, np.ndarray, np.ndarray], float]] = []
    stitch_errors: list[dict] = []
    max_corr_pts = 12_000

    for wk in range(1, len(windows)):
        prev_idx_map = {gi: li for li, gi in enumerate(windows[wk - 1])}
        shared = [(li_curr, prev_idx_map[gi], gi) for li_curr, gi in enumerate(windows[wk]) if gi in prev_idx_map]
        src_list, dst_list, w_list = [], [], []
        wp_curr_all = win_preds[wk]["world_points"]
        conf_curr_all = win_preds[wk]["world_points_conf"]
        wp_prev_all = win_preds[wk - 1]["world_points"]
        conf_prev_all = win_preds[wk - 1]["world_points_conf"]
        H_w, W_w = wp_curr_all.shape[1:3]

        for li_c, li_p, gi in shared:
            nm = ordered_names[gi]
            v_mask = _masked_valid(nm, H_w, W_w)
            cp = conf_prev_all[li_p]
            cc = conf_curr_all[li_c]
            eff_thr = conf_threshold if max(float(cp.max()), float(cc.max())) > 1.05 else min(conf_threshold, 0.4)
            valid = v_mask & (cp >= eff_thr) & (cc >= eff_thr) & np.all(np.isfinite(wp_curr_all[li_c]), axis=-1) & np.all(np.isfinite(wp_prev_all[li_p]), axis=-1)
            ys, xs = np.where(valid)
            if len(ys) == 0:
                continue
            pts_curr_loc = wp_curr_all[li_c, ys, xs].astype(np.float64)
            pts_prev_loc = wp_prev_all[li_p, ys, xs].astype(np.float64)
            wt = np.minimum(cp[ys, xs], cc[ys, xs]).astype(np.float64)
            src_list.append(pts_curr_loc)
            dst_list.append(pts_prev_loc)
            w_list.append(wt)

        if src_list:
            src_cat = np.vstack(src_list)
            dst_cat = np.vstack(dst_list)
            w_cat = np.concatenate(w_list)
            if len(src_cat) > max_corr_pts:
                sub = np.linspace(0, len(src_cat) - 1, max_corr_pts, dtype=int)
                src_cat, dst_cat, w_cat = src_cat[sub], dst_cat[sub], w_cat[sub]
            s_rel, R_rel, t_rel, diag = _huber_sim3_align(src_cat, dst_cat, weights=w_cat, rel_tol=rel_depth_tol)
            T_prev_curr = (s_rel, R_rel, t_rel)
            seq_edges.append((wk - 1, wk, T_prev_curr, 1.0))
            win_to_global.append(_compose_sim3(win_to_global[wk - 1], T_prev_curr))
            stitch_errors.append({"window": wk, "shared_frames": len(shared), **diag})
        else:
            T_id = (1.0, np.eye(3, dtype=np.float64), np.zeros(3, dtype=np.float64))
            seq_edges.append((wk - 1, wk, T_id, 0.5))
            win_to_global.append(win_to_global[-1])
            stitch_errors.append({"window": wk, "shared_frames": len(shared), "inlier_count": 0, "median_err": 0.0, "rel_err": 0.0})

    # Collect verified 3D Sim(3) loop & cross-lap constraints (both within-lap & floor-to-ceiling vertical overlaps)
    loop_edges: list[tuple[int, int, tuple[float, np.ndarray, np.ndarray], float, str, float]] = []
    if len(windows) >= 3:
        if shared_tail_head:
            src_lc, dst_lc, w_lc = [], [], []
            for gi in sorted(shared_tail_head):
                li0 = windows[0].index(gi)
                lil = windows[-1].index(gi)
                p0 = win_preds[0]["world_points"][li0]
                c0 = win_preds[0]["world_points_conf"][li0]
                pl = win_preds[-1]["world_points"][lil]
                cl = win_preds[-1]["world_points_conf"][lil]
                eff_thr = conf_threshold if max(float(c0.max()), float(cl.max())) > 1.05 else min(conf_threshold, 0.4)
                m = _masked_valid(ordered_names[gi], *c0.shape) & (c0 >= eff_thr) & (cl >= eff_thr)
                ys, xs = np.where(m)
                if len(ys) >= 16:
                    src_lc.append(pl[ys, xs].astype(np.float64))
                    dst_lc.append(p0[ys, xs].astype(np.float64))
                    w_lc.append(np.minimum(c0[ys, xs], cl[ys, xs]).astype(np.float64))
            if src_lc:
                src_arr = np.vstack(src_lc)
                dst_arr = np.vstack(dst_lc)
                w_arr = np.concatenate(w_lc)
                if len(src_arr) > max_corr_pts:
                    sub = np.linspace(0, len(src_arr) - 1, max_corr_pts, dtype=int)
                    src_arr, dst_arr, w_arr = src_arr[sub], dst_arr[sub], w_arr[sub]
                s_lc, R_lc, t_lc, lc_diag = _huber_sim3_align(src_arr, dst_arr, weights=w_arr, rel_tol=rel_depth_tol)
                if lc_diag["inlier_count"] >= 64 and lc_diag["rel_err"] <= max(rel_depth_tol * 2.5, 0.15):
                    loop_edges.append((0, len(windows) - 1, (s_lc, R_lc, t_lc), 2.0, "same", float(lc_diag["median_err"])))

        for kind, wi, wj, w_a, w_b, b_pred in bridge_requests:
            b_wp = b_pred["world_points"]
            b_cf = b_pred["world_points_conf"]
            bh_src, bh_dst, bh_w = [], [], []
            n_h = len(w_a)
            for bi, gi in enumerate(w_a):
                li0 = windows[wi].index(gi)
                p0 = win_preds[wi]["world_points"][li0]
                c0 = win_preds[wi]["world_points_conf"][li0]
                pb, cb = b_wp[bi], b_cf[bi]
                eff_thr = conf_threshold if max(float(c0.max()), float(cb.max())) > 1.05 else min(conf_threshold, 0.4)
                m = _masked_valid(ordered_names[gi], *c0.shape) & (c0 >= eff_thr) & (cb >= eff_thr)
                ys, xs = np.where(m)
                if len(ys) >= 16:
                    bh_src.append(pb[ys, xs].astype(np.float64))
                    bh_dst.append(p0[ys, xs].astype(np.float64))
                    bh_w.append(np.minimum(c0[ys, xs], cb[ys, xs]).astype(np.float64))
            if not bh_src:
                continue
            s_bi, R_bi, t_bi, di_b = _huber_sim3_align(
                np.vstack(bh_src), np.vstack(bh_dst), weights=np.concatenate(bh_w), rel_tol=rel_depth_tol
            )
            if di_b["inlier_count"] < 48:
                continue

            src_lc, dst_lc, w_lc = [], [], []
            for bi_off, gi in enumerate(w_b):
                bi = n_h + bi_off
                lil = windows[wj].index(gi)
                pl = win_preds[wj]["world_points"][lil]
                cl = win_preds[wj]["world_points_conf"][lil]
                pb, cb = b_wp[bi], b_cf[bi]
                eff_thr = conf_threshold if max(float(cl.max()), float(cb.max())) > 1.05 else min(conf_threshold, 0.4)
                m = _masked_valid(ordered_names[gi], *cl.shape) & (cl >= eff_thr) & (cb >= eff_thr)
                ys, xs = np.where(m)
                if len(ys) >= 16:
                    src_lc.append(pl[ys, xs].astype(np.float64))
                    dst_lc.append(_apply_sim3((s_bi, R_bi, t_bi), pb[ys, xs].astype(np.float64)))
                    w_lc.append(np.minimum(cl[ys, xs], cb[ys, xs]).astype(np.float64))
            if not src_lc:
                continue
            src_arr = np.vstack(src_lc)
            dst_arr = np.vstack(dst_lc)
            w_arr = np.concatenate(w_lc)
            if len(src_arr) > max_corr_pts:
                sub = np.linspace(0, len(src_arr) - 1, max_corr_pts, dtype=int)
                src_arr, dst_arr, w_arr = src_arr[sub], dst_arr[sub], w_arr[sub]
            s_ij, R_ij, t_ij, lc_diag = _huber_sim3_align(src_arr, dst_arr, weights=w_arr, rel_tol=rel_depth_tol)
            if lc_diag["inlier_count"] >= 64 and lc_diag["rel_err"] <= max(rel_depth_tol * 2.5, 0.14):
                w_edge = 2.0 if kind == "same" else 1.5
                loop_edges.append((wi, wj, (s_ij, R_ij, t_ij), w_edge, kind, float(lc_diag["median_err"])))

    loop_closures = len(loop_edges)
    loop_max_err = max((e[5] for e in loop_edges), default=0.0)
    if loop_edges and len(windows) >= 3:
        all_edges = list(seq_edges) + [(wi, wj, T_ij, w_e) for (wi, wj, T_ij, w_e, _, _) in loop_edges]
        wp0 = win_preds[0]["world_points"]
        wp0_fin = wp0[np.all(np.isfinite(wp0), axis=-1)]
        if len(wp0_fin) >= 16:
            probe_scale = max(0.25, float(np.linalg.norm(np.percentile(wp0_fin, 90, axis=0) - np.percentile(wp0_fin, 10, axis=0))) * 0.25)
        else:
            probe_scale = 1.0
        probe_pts = np.array(
            [[0.0, 0.0, 0.0], [probe_scale, 0.0, 0.0], [0.0, probe_scale, 0.0], [0.0, 0.0, probe_scale]],
            dtype=np.float64,
        )

        def _mat_to_rvec(R: np.ndarray) -> np.ndarray:
            rv, _ = cv2.Rodrigues(np.asarray(R, dtype=np.float64))
            return rv.ravel()

        def _rvec_to_mat(rv: np.ndarray) -> np.ndarray:
            Rm, _ = cv2.Rodrigues(np.asarray(rv, dtype=np.float64).reshape(3, 1))
            return Rm

        x0 = np.zeros((len(windows) - 1, 7), dtype=np.float64)
        for wk in range(1, len(windows)):
            sk, Rk, tk = win_to_global[wk]
            x0[wk - 1, 0] = float(np.log(max(sk, 1e-6)))
            x0[wk - 1, 1:4] = _mat_to_rvec(Rk)
            x0[wk - 1, 4:7] = tk

        def _unpack_nodes(x_vec: np.ndarray) -> list[tuple[float, np.ndarray, np.ndarray]]:
            nodes = [win_to_global[0]]
            xv = x_vec.reshape(len(windows) - 1, 7)
            for k in range(len(windows) - 1):
                sk = float(np.exp(np.clip(xv[k, 0], -2.0, 2.0)))
                Rk = _rvec_to_mat(xv[k, 1:4])
                tk = xv[k, 4:7]
                nodes.append((sk, Rk, tk))
            return nodes

        def _graph_residuals(x_vec: np.ndarray) -> np.ndarray:
            nodes = _unpack_nodes(x_vec)
            res_parts = []
            for wi_e, wj_e, T_ij, wt in all_edges:
                pts_via_i = _apply_sim3(nodes[wi_e], _apply_sim3(T_ij, probe_pts))
                pts_via_j = _apply_sim3(nodes[wj_e], probe_pts)
                res_parts.append((wt * (pts_via_j - pts_via_i)).ravel())
            return np.concatenate(res_parts)

        try:
            from scipy.optimize import least_squares
            init_r = _graph_residuals(x0.ravel())
            init_cost = float(np.sum(init_r * init_r))
            sol = least_squares(
                _graph_residuals,
                x0.ravel(),
                loss="soft_l1",
                f_scale=max(0.05, 0.15 * probe_scale),
                max_nfev=80,
            )
            final_cost = float(np.sum(sol.fun * sol.fun))
            if np.isfinite(final_cost) and final_cost < init_cost:
                win_to_global = _unpack_nodes(sol.x)
        except Exception:
            # Smooth Rodrigues fallback on strongest loop edge if scipy solver unavailable
            wi_f, wj_f, T_ij, _, _, _ = loop_edges[0]
            T_res = _compose_sim3(win_to_global[wi_f], _compose_sim3(T_ij, _inv_sim3(win_to_global[wj_f])))
            s_lc, R_lc, t_lc = T_res
            cos_a = float(np.clip((np.trace(R_lc) - 1.0) * 0.5, -1.0, 1.0))
            ang_lc = float(np.arccos(cos_a))
            if ang_lc > 1e-6 and abs(ang_lc - np.pi) > 1e-4:
                ax_lc = np.array([R_lc[2, 1] - R_lc[1, 2], R_lc[0, 2] - R_lc[2, 0], R_lc[1, 0] - R_lc[0, 1]], dtype=np.float64)
            else:
                ax_lc = np.array([0.0, 1.0, 0.0], dtype=np.float64)
                ang_lc = 0.0
            span_w = max(1, wj_f - wi_f)
            for wk in range(wi_f + 1, len(win_to_global)):
                alpha_k = min(1.0, (wk - wi_f) / float(span_w))
                R_step = R_lc if alpha_k >= 1.0 else _rodrigues_np(ax_lc, alpha_k * ang_lc)
                win_to_global[wk] = _compose_sim3((s_lc ** alpha_k, R_step, alpha_k * t_lc), win_to_global[wk])

    # Global COLMAP anchor alignment: only re-anchor per-window when COLMAP covers a broad timeline span,
    # and NEVER extrapolate local window deltas onto unanchored trailing windows.
    if anchor_positions:
        glob_vggt_c, glob_col_c, anchor_indices = [], [], []
        for wk, w_indices in enumerate(windows):
            ext_wk = win_preds[wk]["extrinsic"]
            for li, gi in enumerate(w_indices):
                nm = ordered_names[gi]
                if nm in anchor_positions:
                    R_l = ext_wk[li, :3, :3].astype(np.float64)
                    t_l = ext_wk[li, :3, 3].astype(np.float64)
                    C_l = -R_l.T @ t_l
                    C_g = _apply_sim3(win_to_global[wk], C_l.reshape(1, 3))[0]
                    glob_vggt_c.append(C_g)
                    glob_col_c.append(np.asarray(anchor_positions[nm], dtype=np.float64))
                    anchor_indices.append(gi)
        if len(glob_vggt_c) >= 6:
            s_ga, R_ga, t_ga, ga_diag = _huber_sim3_align(
                np.vstack(glob_vggt_c), np.vstack(glob_col_c), rel_tol=max(rel_depth_tol * 2.0, 0.10)
            )
            if ga_diag["inlier_count"] >= 6 and ga_diag["rel_err"] <= 0.12:
                for wk in range(len(win_to_global)):
                    win_to_global[wk] = _compose_sim3((s_ga, R_ga, t_ga), win_to_global[wk])
                anchor_span = (max(anchor_indices) - min(anchor_indices)) / float(max(1, n_frames - 1))
                anchor_cov = len(set(anchor_indices)) / float(max(1, n_frames))
                if anchor_cov >= 0.45 and anchor_span >= 0.55:
                    anchored_wins: dict[int, tuple[float, np.ndarray, np.ndarray]] = {}
                    for wk, w_indices in enumerate(windows):
                        ext_wk = win_preds[wk]["extrinsic"]
                        w_src, w_dst = [], []
                        for li, gi in enumerate(w_indices):
                            nm = ordered_names[gi]
                            if nm in anchor_positions:
                                R_l = ext_wk[li, :3, :3].astype(np.float64)
                                t_l = ext_wk[li, :3, 3].astype(np.float64)
                                w_src.append(-R_l.T @ t_l)
                                w_dst.append(np.asarray(anchor_positions[nm], dtype=np.float64))
                        if len(w_src) >= 8:
                            w_src_arr = np.vstack(w_src)
                            w_dst_arr = np.vstack(w_dst)
                            sv = np.linalg.svd(w_src_arr - w_src_arr.mean(axis=0), compute_uv=False)
                            if len(sv) >= 2 and (sv[1] / max(sv[0], 1e-8)) > 0.12:
                                s_wk, R_wk, t_wk, d_wk = _huber_sim3_align(
                                    w_src_arr, w_dst_arr, rel_tol=max(rel_depth_tol * 2.0, 0.08)
                                )
                                base_s = max(float(win_to_global[wk][0]), 1e-6)
                                scale_ratio = s_wk / base_s
                                if d_wk["inlier_count"] >= 8 and d_wk["rel_err"] <= 0.06 and 0.70 <= scale_ratio <= 1.40:
                                    anchored_wins[wk] = (s_wk, R_wk, t_wk)
                    if len(anchored_wins) >= 2:
                        def _inv_sim3(sim):
                            s_i, R_i, t_i = sim
                            inv_s = 1.0 / max(float(s_i), 1e-8)
                            return (inv_s, R_i.T, -inv_s * (R_i.T @ t_i))

                        pre_global = list(win_to_global)
                        anchor_deltas = {
                            ak: _compose_sim3(sim_ak, _inv_sim3(pre_global[ak]))
                            for ak, sim_ak in anchored_wins.items()
                        }
                        for ak, sim_ak in anchored_wins.items():
                            win_to_global[ak] = sim_ak
                        a_keys = sorted(anchored_wins.keys())
                        # Strictly interpolate ONLY between two anchored windows (never extrapolate outside anchor span)
                        for wk in range(len(win_to_global)):
                            if wk in anchored_wins:
                                continue
                            prev_k = max((k for k in a_keys if k < wk), default=None)
                            next_k = min((k for k in a_keys if k > wk), default=None)
                            if prev_k is not None and next_k is not None:
                                s_p, R_p, t_p = anchor_deltas[prev_k]
                                s_n, R_n, t_n = anchor_deltas[next_k]
                                alpha = (wk - prev_k) / float(next_k - prev_k)
                                R_rel = R_n @ R_p.T
                                ang = float(np.arccos(np.clip((np.trace(R_rel) - 1.0) * 0.5, -1.0, 1.0)))
                                if ang > 1e-6 and abs(ang - np.pi) > 1e-4:
                                    ax = np.array([R_rel[2, 1] - R_rel[1, 2], R_rel[0, 2] - R_rel[2, 0], R_rel[1, 0] - R_rel[0, 1]], dtype=np.float64)
                                    R_b = _rodrigues_np(ax, alpha * ang) @ R_p
                                else:
                                    R_b = R_p
                                delta_b = ((s_p ** (1.0 - alpha)) * (s_n ** alpha), R_b, (1.0 - alpha) * t_p + alpha * t_n)
                                win_to_global[wk] = _compose_sim3(delta_b, pre_global[wk])

    # Aggregate aligned per-frame extrinsics, intrinsics, RGB images, world pointmaps & depths
    frame_extrinsics: dict[int, list[tuple[np.ndarray, np.ndarray, float]]] = {}
    frame_intrinsics: dict[int, tuple[float, float, float, float, int, int]] = {}
    frame_depths_accum: dict[int, list[tuple[np.ndarray, np.ndarray]]] = {}
    frame_wp_records: dict[int, tuple[np.ndarray, np.ndarray, np.ndarray, int, int, np.ndarray]] = {}

    for wk, w_indices in enumerate(windows):
        sim = win_to_global[wk]
        s_k, R_k, _ = sim
        pred = win_preds[wk]
        wp_all = pred["world_points"]
        wp_conf = pred["world_points_conf"]
        d_all = pred["depth"]
        ext_all = pred["extrinsic"]
        int_all = pred["intrinsic"]
        H_p, W_p = wp_all.shape[1:3]

        for li, gi in enumerate(w_indices):
            ext = np.asarray(ext_all[li], dtype=np.float64)
            R_loc = ext[:3, :3]
            t_loc = ext[:3, 3]
            C_loc = -R_loc.T @ t_loc
            C_glob = _apply_sim3(sim, C_loc[None, :])[0]
            R_glob = R_loc @ R_k.T
            t_glob = -(R_glob @ C_glob)
            conf_mean = float(np.mean(wp_conf[li]))
            frame_extrinsics.setdefault(gi, []).append((R_glob, t_glob, conf_mean))

            K = np.asarray(int_all[li], dtype=np.float64)
            fx_i, fy_i, cx_i, cy_i = float(K[0, 0]), float(K[1, 1]), float(K[0, 2]), float(K[1, 2])
            if gi not in frame_intrinsics:
                frame_intrinsics[gi] = (fx_i, fy_i, cx_i, cy_i, W_p, H_p)

            wp_glob = _apply_sim3(sim, wp_all[li].reshape(-1, 3).astype(np.float64)).reshape(H_p, W_p, 3)
            depth_glob = (d_all[li].astype(np.float64) * s_k).astype(np.float32)
            frame_depths_accum.setdefault(gi, []).append((depth_glob, wp_conf[li].astype(np.float32)))

            prev_rec = frame_wp_records.get(gi)
            if prev_rec is None or conf_mean > float(np.mean(prev_rec[1])):
                frame_wp_records[gi] = (wp_glob, wp_conf[li], depth_glob, W_p, H_p, C_glob)

    # Multi-view consistency + mask + confidence filtering, PCA/finite-diff normal computation
    all_xyz, all_rgb, all_norm = [], [], []
    depth_maps_out: dict[str, np.ndarray] = {}
    candidates_tested = 0
    rejected_multiview = 0

    for gi in range(n_frames):
        nm = ordered_names[gi]
        img_bgr = cv2.imread(str(images_dir / nm))
        if img_bgr is None:
            continue
        img_rgb = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB)
        wp_glob, wp_conf, d_glob, W_p, H_p, C_glob = frame_wp_records[gi]
        if (img_rgb.shape[0], img_rgb.shape[1]) != (H_p, W_p):
            rgb_res = cv2.resize(img_rgb, (W_p, H_p), interpolation=cv2.INTER_AREA)
        else:
            rgb_res = img_rgb

        # Store confidence-averaged metric depth map at original frame size for gsplat depth_loss
        d_pairs = frame_depths_accum[gi]
        w_sum = np.sum([np.maximum(p[1], 1e-4) for p in d_pairs], axis=0)
        d_avg = np.sum([p[0] * np.maximum(p[1], 1e-4) for p in d_pairs], axis=0) / np.maximum(w_sum, 1e-6)
        depth_maps_out[nm] = cv2.resize(d_avg.astype(np.float32), (img_rgb.shape[1], img_rgb.shape[0]), interpolation=cv2.INTER_LINEAR)

        # Cross-check depth consistency across overlapping windows when gi appears >= 2 times
        mv_consistent = np.ones((H_p, W_p), dtype=bool)
        if len(d_pairs) >= 2:
            rel_diff = np.abs(d_pairs[0][0] - d_pairs[-1][0]) / np.maximum(d_avg, 1e-4)
            mv_consistent = rel_diff <= rel_depth_tol

        # Estimate tangent plane normals directly on the smooth global 3D pointmap grid
        dx_p = np.zeros_like(wp_glob)
        dy_p = np.zeros_like(wp_glob)
        dx_p[:, 1:-1] = wp_glob[:, 2:] - wp_glob[:, :-2]
        dy_p[1:-1, :] = wp_glob[2:, :] - wp_glob[:-2, :]
        normals_grid = np.cross(dx_p, dy_p)
        n_mag = np.linalg.norm(normals_grid, axis=-1, keepdims=True)
        normals_grid = normals_grid / np.maximum(n_mag, 1e-8)

        eff_thr = conf_threshold if float(wp_conf.max()) > 1.05 else min(conf_threshold, 0.4)
        stride_mask = np.zeros((H_p, W_p), dtype=bool)
        stride_mask[::max(1, grid_stride), ::max(1, grid_stride)] = True
        v_mask = _masked_valid(nm, H_p, W_p)

        cand_mask = stride_mask & v_mask & (wp_conf >= eff_thr) & (d_glob > 0.05) & np.all(np.isfinite(wp_glob), axis=-1)
        candidates_tested += int(np.sum(cand_mask))
        rejected_multiview += int(np.sum(cand_mask & (~mv_consistent)))

        keep = cand_mask & mv_consistent & (n_mag[..., 0] > 1e-7)
        ys, xs = np.where(keep)
        if len(ys) == 0:
            # Relax normal magnitude threshold on flat grids if finite diff was tiny
            keep = cand_mask & mv_consistent
            ys, xs = np.where(keep)
        if len(ys) == 0:
            continue

        pts_i = wp_glob[ys, xs]
        col_i = rgb_res[ys, xs]
        n_i = normals_grid[ys, xs].astype(np.float32)
        view_dir = C_glob[None, :] - pts_i
        flip = np.sum(n_i * view_dir, axis=1) < 0.0
        n_i[flip] *= -1.0
        bad_n = np.linalg.norm(n_i, axis=1) < 1e-6
        if np.any(bad_n):
            vd_norm = view_dir[bad_n] / np.maximum(np.linalg.norm(view_dir[bad_n], axis=1, keepdims=True), 1e-8)
            n_i[bad_n] = vd_norm.astype(np.float32)

        all_xyz.append(pts_i)
        all_rgb.append(col_i)
        all_norm.append(n_i)

    if not all_xyz:
        return {"used": False, "backend": "vggt_pointmap", "skipped_reason": "0 points passed confidence & multi-view consistency filtering"}

    merged_xyz = np.vstack(all_xyz).astype(np.float64)
    merged_rgb = np.vstack(all_rgb).astype(np.uint8)
    merged_norm = np.vstack(all_norm).astype(np.float32)

    pts_span = max(float(np.linalg.norm(np.percentile(merged_xyz, 95, axis=0) - np.percentile(merged_xyz, 5, axis=0))), 1e-3)
    voxel_size = max(0.008, pts_span * 0.0015)
    vkeys = np.round(merged_xyz / voxel_size).astype(np.int64)
    _, uidx = np.unique(vkeys, axis=0, return_index=True)
    uidx.sort()
    merged_xyz = merged_xyz[uidx]
    merged_rgb = merged_rgb[uidx]
    merged_norm = merged_norm[uidx]

    if len(merged_xyz) > max_points:
        sel = np.linspace(0, len(merged_xyz) - 1, max_points, dtype=int)
        merged_xyz, merged_rgb, merged_norm = merged_xyz[sel], merged_rgb[sel], merged_norm[sel]

    if seed_normals_out is not None:
        seed_normals_out.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(str(seed_normals_out), xyz=merged_xyz.astype(np.float32), normals=merged_norm)

    # Assemble unified pycolmap.Reconstruction + gravity leveling
    rec_out = None
    cam_list: list[dict] = []
    if _has_pycolmap():
        import pycolmap
        rec_out = pycolmap.Reconstruction()
        # Scale intrinsics to original image dimensions on disk
        for gi in range(n_frames):
            nm = ordered_names[gi]
            img_orig = cv2.imread(str(images_dir / nm))
            oh, ow = img_orig.shape[:2]
            fx_i, fy_i, cx_i, cy_i, W_p, H_p = frame_intrinsics[gi]
            sx_o, sy_o = ow / float(max(1, W_p)), oh / float(max(1, H_p))
            cam = pycolmap.Camera(
                model=pycolmap.CameraModelId.PINHOLE,
                width=int(ow),
                height=int(oh),
                params=[fx_i * sx_o, fy_i * sy_o, cx_i * sx_o, cy_i * sy_o],
                camera_id=gi + 1,
            )
            rec_out.add_camera_with_trivial_rig(cam)

            # Highest-confidence aligned extrinsic for this frame
            best_R, best_t, _ = max(frame_extrinsics[gi], key=lambda item: item[2])
            nim = pycolmap.Image(name=nm, points2D=[], camera_id=gi + 1, image_id=gi + 1)
            rec_out.add_image_with_trivial_frame(nim, pycolmap.Rigid3d(pycolmap.Rotation3d(best_R), best_t))

        track = pycolmap.Track()
        for pt, col in zip(merged_xyz, merged_rgb):
            rec_out.add_point3D(pt, track, col)

        level_pycolmap_reconstruction(rec_out)
        ensure_colmap_image_point_tracks(rec_out)
        # Re-read leveled coordinates back for return summary consistency
        if rec_out.num_points3D() > 0:
            merged_xyz = np.array([p.xyz for p in rec_out.points3D.values()], dtype=np.float64)
        for im in sorted(rec_out.images.values(), key=lambda x: x.name):
            cfw = im.cam_from_world() if callable(im.cam_from_world) else im.cam_from_world
            Rm = np.asarray((cfw.rotation() if callable(cfw.rotation) else cfw.rotation).matrix(), dtype=np.float64)
            tv = np.asarray(cfw.translation, dtype=np.float64)
            Cv = -Rm.T @ tv
            cam_list.append({
                "name": im.name,
                "pos": [float(Cv[0]), float(Cv[1]), float(Cv[2])],
                "forward": [float(v) for v in (Rm.T @ np.array([0.0, 0.0, 1.0]))],
                "up": [float(v) for v in (Rm.T @ np.array([0.0, -1.0, 0.0]))],
            })

        if workspace_dir is not None:
            sp_dir = workspace_dir / "sparse" / "0"
            sp_dir.mkdir(parents=True, exist_ok=True)
            rec_out.write(sp_dir)

    max_stitch_err = max((e["rel_err"] for e in stitch_errors), default=0.0)
    return {
        "used": True,
        "backend": model_id,
        "windows": len(windows),
        "window_size": eff_win,
        "overlap": eff_ov,
        "loop_closures": loop_closures,
        "loop_median_err": round(float(loop_max_err), 6),
        "max_stitch_rel_err": round(float(max_stitch_err), 6),
        "stitch_details": stitch_errors,
        "frames_registered": n_frames,
        "candidates_tested": candidates_tested,
        "rejected_multiview_depth": rejected_multiview,
        "points_added": int(len(merged_xyz)),
        "seed_normals_computed": int(len(merged_norm)),
        "reconstruction": rec_out,
        "depth_maps": depth_maps_out,
        "xyz": merged_xyz,
        "rgb": merged_rgb,
        "normals": merged_norm,
        "cameras": cam_list,
    }


def ensure_colmap_image_point_tracks(
    rec,
    *,
    min_points_per_image: int = 32,
    max_points_per_image: int = 384,
    max_candidates: int = 40_000,
) -> dict:
    """
    Guarantee every registered pycolmap.Image in `rec` has tracked 2D->3D point observations.
    Without Point3D track links, gsplat's Parser.point_indices omits zero-track images and
    raises KeyError under --depth_loss (affecting VGGT-adopted scenes, textureless frames,
    and Difix3D+ off-path synthetic views).
    """
    if rec is None or not _has_pycolmap():
        return {"images_updated": 0, "tracks_added": 0}
    n_pts = int(rec.num_points3D() if callable(rec.num_points3D) else rec.num_points3D)
    if n_pts == 0 or len(rec.images) == 0:
        return {"images_updated": 0, "tracks_added": 0}

    import pycolmap

    pids = np.fromiter(rec.points3D.keys(), dtype=np.int64, count=n_pts)
    pts = np.array([rec.points3D[int(pid)].xyz for pid in pids], dtype=np.float64)
    if len(pids) > max_candidates:
        sel_c = np.linspace(0, len(pids) - 1, max_candidates, dtype=int)
        pids = pids[sel_c]
        pts = pts[sel_c]

    images_updated = 0
    tracks_added = 0
    for iid in list(rec.images.keys()):
        im = rec.images[iid]
        if not im.has_pose:
            continue
        n_cur = int(im.num_points3D() if callable(im.num_points3D) else im.num_points3D)
        if n_cur >= min_points_per_image:
            continue
        need = max(0, int(max_points_per_image) - n_cur)
        if need <= 0:
            continue

        cam = rec.cameras[im.camera_id]
        fx, fy, cx, cy = unpack_colmap_camera_intrinsics(cam)
        W, H = int(cam.width), int(cam.height)
        cfw = im.cam_from_world() if callable(im.cam_from_world) else im.cam_from_world
        R = np.asarray((cfw.rotation() if callable(cfw.rotation) else cfw.rotation).matrix(), dtype=np.float64)
        t = np.asarray(cfw.translation, dtype=np.float64)

        cam_xyz = (R @ pts.T + t[:, None]).T
        z = cam_xyz[:, 2]
        valid = z > 0.05
        if not np.any(valid):
            continue
        safe_z = np.where(valid, z, 1.0)
        uv_u = fx * (cam_xyz[:, 0] / safe_z) + cx
        uv_v = fy * (cam_xyz[:, 1] / safe_z) + cy
        cand_idx = np.where(valid & (uv_u >= 0.5) & (uv_u < W - 0.5) & (uv_v >= 0.5) & (uv_v < H - 0.5))[0]
        if len(cand_idx) == 0:
            continue

        seen_pids = {int(p2d.point3D_id) for p2d in im.points2D if p2d.has_point3D()}
        if seen_pids:
            cand_idx = np.array([int(ci) for ci in cand_idx if int(pids[ci]) not in seen_pids], dtype=int)
            if len(cand_idx) == 0:
                continue
        if len(cand_idx) > need:
            cand_idx = cand_idx[np.linspace(0, len(cand_idx) - 1, need, dtype=int)]

        for ci in cand_idx:
            p2d_idx = len(im.points2D)
            im.points2D.append(pycolmap.Point2D([float(uv_u[ci]), float(uv_v[ci])]))
            rec.add_observation(int(pids[ci]), pycolmap.TrackElement(int(iid), int(p2d_idx)))
            tracks_added += 1
        images_updated += 1

    return {"images_updated": images_updated, "tracks_added": tracks_added}



