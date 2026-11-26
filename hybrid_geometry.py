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
    grid_stride: int = 24,
    min_inliers: int = 15,
    min_consistent_views: int = 2,
    rel_depth_tol: float = 0.08,
    max_rgb_diff: float = 48.0,
    masks_dir: Path | None = None,
    seed_normals_out: Path | None = None,
) -> dict:
    """
    Align monocular disparity maps (e.g., Depth Anything V2) to COLMAP sparse
    points per frame, filter seeds using multi-view depth + photometric reprojection
    consistency across covisible neighbors, compute local surface normals from depth
    gradients, and inject validated wall/floor seeds into reconstruction.points3D.
    """
    pts3d = reconstruction.points3D
    if not pts3d or not depth_maps:
        return {
            "frames_aligned": 0,
            "candidates_tested": 0,
            "rejected_multiview_depth": 0,
            "points_validated": 0,
            "points_added": 0,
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
            "seed_normals_computed": 0,
            "mean_inlier_ratio": 0.0,
        }

    # Build covisibility neighbor lists for each aligned frame
    aligned_names = sorted(aligned_frames.keys())
    per_frame_budget = max(150, max_new_points // max(1, frames_aligned))

    candidates_tested = 0
    rejected_multiview = 0
    new_xyz_list: list[np.ndarray] = []
    new_rgb_list: list[np.ndarray] = []
    new_norm_list: list[np.ndarray] = []

    for fname in aligned_names:
        f = aligned_frames[fname]
        h, w = f["h"], f["w"]

        # Optional dynamic/glare COLMAP mask exclusion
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
            cv2.circle(sift_mask, (int(u_pt), int(v_pt)), radius=max(8, grid_stride // 2), color=1, thickness=-1)

        disp = f["disp"]
        disp_norm = (disp - disp.min()) / max(1e-6, float(disp.max() - disp.min()))
        grad_mag = np.hypot(
            cv2.Sobel(disp_norm, cv2.CV_32F, 1, 0, ksize=3),
            cv2.Sobel(disp_norm, cv2.CV_32F, 0, 1, ksize=3),
        )
        grad_thresh = float(np.percentile(grad_mag, 85))

        ys = np.arange(grid_stride // 2, h - grid_stride // 2, grid_stride)
        xs = np.arange(grid_stride // 2, w - grid_stride // 2, grid_stride)
        grid_x, grid_y = np.meshgrid(xs, ys)
        cand_x = grid_x.ravel()
        cand_y = grid_y.ravel()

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
        s_ratios = s_safe.max(axis=1) / s_safe.min(axis=1)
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


def export_ply_to_splat_and_clean_ply(
    ply_path: Path,
    splat_out_path: Path,
    clean_ply_out_path: Path | None = None,
    cameras: Iterable[dict] | None = None,
    *,
    alpha_min: float = 0.05,
    max_scale_ratio: float = 300.0,
    prune_scale_ratio: float | None = None,
) -> dict:
    """
    Load a trained 3DGS PLY (Inria or gsplat), prune floaters via multi-view
    consistency + optional scale-ratio outlier rejection, and write opaque-sorted .splat.
    """
    ply = PlyData.read(str(ply_path))
    v = ply["vertex"]
    n_raw = len(v)

    xyz = np.stack([v["x"], v["y"], v["z"]], axis=1).astype(np.float32)
    scales = np.exp(np.stack([v["scale_0"], v["scale_1"], v["scale_2"]], axis=1)).astype(np.float32)
    scales = np.maximum(scales, 1e-6)
    opacity = np.array(v["opacity"], dtype=np.float32)
    alpha = 1.0 / (1.0 + np.exp(-np.clip(opacity, -20.0, 20.0)))

    keep, stats = prune_gaussians_multiview(
        xyz,
        alpha,
        cameras=cameras,
        alpha_min=alpha_min,
        scales=scales,
        prune_scale_ratio=prune_scale_ratio,
    )
    if stats["kept"] == 0:
        keep = np.ones(n_raw, dtype=bool)
        stats["kept"] = n_raw

    s_min = scales.min(axis=1, keepdims=True)
    scales = np.minimum(scales, s_min * max_scale_ratio)

    if clean_ply_out_path is not None:
        clean_ply_out_path.parent.mkdir(parents=True, exist_ok=True)
        clean_vertex = PlyElement.describe(v.data[keep], "vertex")
        PlyData([clean_vertex], text=False).write(str(clean_ply_out_path))

    xyz_k = xyz[keep]
    scales_k = scales[keep]
    alpha_k = alpha[keep]

    _sh_c0 = 0.28209479177387814
    f_dc = np.stack([v["f_dc_0"], v["f_dc_1"], v["f_dc_2"]], axis=1)[keep]
    rgb_u8 = np.round(np.clip(_sh_c0 * f_dc + 0.5, 0.0, 1.0) * 255.0).astype(np.uint8)
    alpha_u8 = np.clip(np.round(alpha_k * 255.0), 0, 255).astype(np.uint8)
    rgba_u8 = np.concatenate([rgb_u8, alpha_u8[:, None]], axis=1)

    rot_raw = np.stack([v["rot_1"], v["rot_2"], v["rot_3"], v["rot_0"]], axis=1).astype(np.float64)[keep]
    norms = np.linalg.norm(rot_raw, axis=1, keepdims=True)
    rot_norm = (rot_raw / np.where(norms < 1e-8, 1.0, norms)).astype(np.float32)
    rot_u8 = np.clip(np.round((rot_norm + 1.0) / 2.0 * 255.0), 0, 255).astype(np.uint8)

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
) -> dict:
    """
    Generate binary COLMAP masks (255=keep, 0=ignore) to suppress transient
    moving actors (person/cat/dog via torchvision DeepLabV3 when available) and
    large saturated specular glare blooms (via HSV connected components).
    """
    masks_dir.mkdir(parents=True, exist_ok=True)
    img_paths = sorted(images_dir.glob("*.jpg"))
    if not img_paths:
        return {"masks_dir": str(masks_dir), "frames": 0, "semantic_used": False, "masked_pct": 0.0}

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
    total_pixels = 0
    masked_pixels = 0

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

        if mask_glare:
            hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
            sat_glare = ((hsv[:, :, 2] >= 252) & (hsv[:, :, 1] <= 18)).astype(np.uint8)
            n_labels, labels, stats_cc, _ = cv2.connectedComponentsWithStats(sat_glare, connectivity=8)
            min_area = int(h * w * 0.005)
            for lbl in range(1, n_labels):
                if stats_cc[lbl, cv2.CC_STAT_AREA] >= min_area:
                    ignore_mask[labels == lbl] = 1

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
        n_c = len(cameras)
        labels = ["Overview Spawn", "Entrance Anchor", "Perimeter View", "Interior Center", "Far Corner", "Return Loop"]
        sample_indices = sorted(set(np.linspace(0, n_c - 1, min(len(labels), n_c), dtype=int).tolist()))
        for idx_num, ci in enumerate(sample_indices):
            c = cameras[ci]
            pois.append({
                "id": f"poi-{idx_num + 1}",
                "label": labels[idx_num] if idx_num < len(labels) else f"Viewpoint {idx_num + 1}",
                "pos": [round(float(v), 4) for v in c["pos"]],
                "forward": [round(float(v), 5) for v in c["forward"]],
                "up": [round(float(v), 5) for v in c["up"]],
            })

    return {
        "bounds": {
            "min": [round(float(v), 4) for v in b_min],
            "max": [round(float(v), 4) for v in b_max],
        },
        "grid_size": int(grid_size),
        "occupancy_grid": grid.tolist(),
        "pois": pois,
    }


def _compute_spatial_appearance_descriptor(img_path: Path) -> np.ndarray | None:
    """
    Compute a compact L2-normalized multi-scale spatial HSV + Sobel orientation
    descriptor for fast CPU/GPU visual place recognition and loop closure.
    """
    bgr = cv2.imread(str(img_path))
    if bgr is None:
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
    # Spatial pyramid grids: 1x1 global + 2x2 quadrants + 4x4 layout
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
    top-K visual retrieval pairs to reliably close indoor walkthrough loops.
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

    descs: list[np.ndarray] = []
    valid_idx: list[int] = []
    for i, nm in enumerate(names):
        d = _compute_spatial_appearance_descriptor(images_dir / nm)
        if d is not None:
            descs.append(d)
            valid_idx.append(i)

    if len(descs) > sequential_window + 2:
        mat = np.vstack(descs)  # (M, D), L2 normalized
        sim_matrix = mat @ mat.T
        idx_arr = np.asarray(valid_idx, dtype=np.int32)
        m = len(idx_arr)
        for row_i in range(m):
            orig_i = int(idx_arr[row_i])
            sims = sim_matrix[row_i].copy()
            too_close = np.abs(idx_arr - orig_i) <= sequential_window
            sims[too_close] = -1.0
            order = np.argsort(-sims)
            added_k = 0
            for col_j in order:
                score = float(sims[col_j])
                if score <= 0.0:
                    break
                if added_k >= top_k:
                    break
                if added_k >= 5 and score < 0.40:
                    break
                orig_j = int(idx_arr[col_j])
                a, b = (orig_i, orig_j) if orig_i < orig_j else (orig_j, orig_i)
                pair_indices.add((a, b))
                added_k += 1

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
    cam_payload = {
        "initial": len(cam_list) // 2 if cam_list else 0,
        "count": len(cam_list),
        "pose_opt_applied": pose_opt_applied,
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
    max_parallax_px: float = 85.0,
    min_hist_diff_corr: float = 0.985,
    callback=None,
) -> tuple[list[Path], dict]:
    """
    Single-pass motion-adaptive keyframe selection:
    1. Downscales to 480px thumbnails for fast Laplacian sharpness scoring.
    2. Gates candidate acceptance via Lucas-Kanade optical-flow parallax and
       histogram-equalized NCC stationary filtering (exposure-flicker invariant).
    3. Applies a global adaptive blur floor (< blur_floor_ratio * median_sharpness)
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
    # Each entry: (frame_idx, sharpness, jpg_bytes, disp_px)
    pool: list[tuple[int, float, bytes, float]] = []
    last_kept_thumb: np.ndarray | None = None
    last_kept_eq: np.ndarray | None = None
    last_kept_pts: np.ndarray | None = None

    rejected_low_parallax = 0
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
        sharpness = float(cv2.Laplacian(thumb_gray, cv2.CV_64F).var())
        all_sharpness.append(sharpness)

        eq_thumb = cv2.equalizeHist(thumb_gray).astype(np.float32)
        eq_norm = eq_thumb - float(eq_thumb.mean())
        eq_denom = float(np.linalg.norm(eq_norm)) + 1e-6

        disp_px = float(max_parallax_px)
        is_stationary = False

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
                    else:
                        disp_px = float(max_parallax_px)
            if disp_px < min_parallax_px and corr >= min_hist_diff_corr:
                is_stationary = True
            elif disp_px < min_parallax_px * 0.75:
                is_stationary = True

        # Gross online blur check prevents storing unusable blurry buffers when video is mostly sharp
        gross_blur = len(all_sharpness) >= 12 and sharpness < 0.22 * float(np.median(all_sharpness))
        if is_stationary or gross_blur:
            if is_stationary:
                rejected_low_parallax += 1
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
            callback("extracting", pct, f"Adaptive keyframes: {len(pool)} parallax-gated ({scanned}/{len(indices)} scanned)...")

    cap.release()

    if not pool:
        return [], {
            "candidates_scanned": scanned,
            "accepted_before_blur_floor": 0,
            "rejected_low_parallax": rejected_low_parallax,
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

    # Guarantee at least min_frames (or all pool items if fewer) by rescuing sharpest candidates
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

