"""
Namma Space — Autonomous Local 3D Reconstruction Pipeline
Converts a smartphone walkthrough video directly into a solid 3D Gaussian Splat model
(scene.splat + cameras.json) without any cloud or Colab dependency.
"""

import os
import sys
import time
import json
import shutil
import sqlite3
from pathlib import Path
import cv2
import numpy as np
from scipy.spatial import cKDTree
from scipy.spatial.transform import Rotation
import pycolmap


def extract_video_frames(
    video_path: Path,
    frames_dir: Path,
    target_fps: float = 2.5,
    max_dim: int = 1600,
    callback=None,
    *,
    return_stats: bool = False,
    max_frames: int = 220,
    enable_rolling_shutter_gating: bool = True,
) -> list[Path] | tuple[list[Path], dict]:
    """
    Extracts sharp, motion-adaptive keyframes using downscaled 480px Laplacian
    variance, Lucas-Kanade parallax gating, and rolling-shutter scanline shear +
    focus-breathing rejection.
    """
    import hybrid_geometry

    sample_fps = max(target_fps * 2.0, 5.0)
    extracted_paths, kf_stats = hybrid_geometry.select_adaptive_keyframes(
        video_path,
        frames_dir,
        sample_fps=sample_fps,
        max_dim=max_dim,
        max_frames=max_frames,
        enable_rolling_shutter_gating=enable_rolling_shutter_gating,
        callback=callback,
    )
    if return_stats:
        return extracted_paths, kf_stats
    return extracted_paths


def _extract_and_dedup_colmap_points(merged_rec, all_cam_list: list[dict], cam_centers_by_id: dict[int, np.ndarray]):
    """Extract COLMAP 3D points, drop far-field outliers, and deduplicate on a robust voxel grid."""
    import hybrid_geometry

    pts = merged_rec.points3D
    if not pts:
        return (
            np.zeros((0, 3), dtype=np.float32),
            np.zeros((0, 3), dtype=np.uint8),
            np.zeros(0, dtype=np.int32),
            np.zeros((0, 3), dtype=np.float32),
            0.0,
        )

    n_pts = len(pts)
    fused_xyz = np.empty((n_pts, 3), dtype=np.float32)
    fused_rgb = np.empty((n_pts, 3), dtype=np.uint8)
    fused_track_lens = np.empty(n_pts, dtype=np.int32)
    view_centroids = np.zeros((n_pts, 3), dtype=np.float32)
    fallback_center = (
        np.mean(list(cam_centers_by_id.values()), axis=0)
        if cam_centers_by_id else np.zeros(3, dtype=np.float64)
    )
    for i, p in enumerate(pts.values()):
        fused_xyz[i] = p.xyz
        fused_rgb[i] = p.color
        tlen = len(p.track.elements)
        # Multi-view validated depth seeds have empty COLMAP track -> mark weight 3
        fused_track_lens[i] = tlen if tlen > 0 else 3
        obs_cams = [cam_centers_by_id[el.image_id] for el in p.track.elements if el.image_id in cam_centers_by_id]
        view_centroids[i] = np.mean(obs_cams, axis=0) if obs_cams else fallback_center

    c_arr = np.array([c["pos"] for c in all_cam_list], dtype=np.float64) if len(all_cam_list) >= 2 else np.zeros((0, 3), dtype=np.float64)

    # Filter extreme far-field SfM outliers (> 5x [2nd, 98th] percentile room radius from camera centroid)
    in_room_mask, bounds_info = hybrid_geometry.filter_far_field_outliers(
        fused_xyz, camera_positions=c_arr if len(c_arr) else None, radius_mult=5.0
    )
    if int(np.sum(in_room_mask)) >= 4 and bounds_info["dropped"] > 0:
        fused_xyz = fused_xyz[in_room_mask]
        fused_rgb = fused_rgb[in_room_mask]
        fused_track_lens = fused_track_lens[in_room_mask]
        view_centroids = view_centroids[in_room_mask]

    # Scale-normalized 3D voxel deduplication using [2nd, 98th] percentile span anchored to median camera step
    robust_pos_span = float(np.linalg.norm(bounds_info["b_max"] - bounds_info["b_min"]))
    if len(c_arr) >= 2:
        step_norms = np.linalg.norm(np.diff(c_arr, axis=0), axis=1)
        med_step = float(np.median(step_norms)) if len(step_norms) else 0.0
    else:
        med_step = 0.0

    if med_step > 0 and robust_pos_span > 0:
        voxel_size = max(1e-4, min(robust_pos_span * 0.0005, med_step * 0.06))
    elif robust_pos_span > 0:
        voxel_size = max(1e-4, robust_pos_span * 0.0005)
    elif med_step > 0:
        voxel_size = max(1e-4, med_step * 0.06)
    else:
        voxel_size = 0.005

    voxel_keys = np.round(fused_xyz / voxel_size).astype(np.int64)
    _, unique_idx = np.unique(voxel_keys, axis=0, return_index=True)
    unique_idx.sort()
    return (
        fused_xyz[unique_idx],
        fused_rgb[unique_idx],
        fused_track_lens[unique_idx],
        view_centroids[unique_idx],
        voxel_size,
    )


def solve_camera_poses_colmap(
    images_dir: Path,
    workspace_dir: Path,
    callback=None,
    *,
    enable_local_depth: bool = True,
) -> dict:
    """Solves 360 camera trajectory using pycolmap with visual retrieval, Sim3d BFS bridging, and Global BA."""
    if workspace_dir.exists():
        shutil.rmtree(workspace_dir, ignore_errors=True)
    workspace_dir.mkdir(parents=True, exist_ok=True)
    db_path = workspace_dir / "database.db"

    n_images = len(list(images_dir.glob("*.jpg")))
    if n_images < 3:
        raise ValueError(f"Too few frames ({n_images}) extracted from video.")

    import hybrid_geometry

    t_masks0 = time.time()
    if callback:
        callback("features", 38, f"Generating glare/dynamic masks & extracting 8,192 SIFT keypoints across {n_images} frames...")

    masks_dir = workspace_dir / "masks"
    hybrid_geometry.generate_frame_masks(images_dir, masks_dir, enable_semantic=False, mask_glare=True)
    masks_s = round(time.time() - t_masks0, 2)

    use_gpu = bool(getattr(pycolmap, "has_cuda", False))

    t_feat0 = time.time()
    reader_opts = pycolmap.ImageReaderOptions()
    reader_opts.camera_model = "SIMPLE_RADIAL"
    reader_opts.mask_path = masks_dir

    extract_opts = pycolmap.FeatureExtractionOptions()
    extract_opts.sift.max_num_features = 8192
    extract_opts.sift.peak_threshold = 0.004
    extract_opts.sift.first_octave = -1
    extract_opts.use_gpu = use_gpu
    if not use_gpu and hasattr(extract_opts, "num_threads"):
        extract_opts.num_threads = min(4, max(1, (os.cpu_count() or 2) // 3))

    pycolmap.extract_features(
        database_path=db_path,
        image_path=images_dir,
        camera_mode=pycolmap.CameraMode.SINGLE,
        reader_options=reader_opts,
        extraction_options=extract_opts,
    )
    features_s = round(time.time() - t_feat0, 2)

    t_match0 = time.time()
    if callback:
        callback("matching", 52, "Matching continuous 360 trajectory with visual loop closure...")

    match_opts = pycolmap.FeatureMatchingOptions()
    match_opts.sift.max_ratio = 0.85
    match_opts.use_gpu = use_gpu
    if not use_gpu and hasattr(match_opts, "num_threads"):
        match_opts.num_threads = min(4, max(1, (os.cpu_count() or 2) // 2))

    verify_opts = pycolmap.TwoViewGeometryOptions()
    verify_opts.min_num_inliers = 10

    exhaustive_cutoff = 140 if use_gpu else 60
    if n_images <= exhaustive_cutoff:
        pycolmap.match_exhaustive(
            database_path=db_path,
            matching_options=match_opts,
            verification_options=verify_opts,
        )
    else:
        conn = sqlite3.connect(db_path)
        c = conn.cursor()
        c.execute("SELECT name FROM images ORDER BY name")
        img_names = [row[0] for row in c.fetchall()]
        conn.close()

        pairs_path = workspace_dir / "pairs.txt"
        hybrid_geometry.build_retrieval_pairs(
            images_dir,
            img_names,
            sequential_window=15,
            top_k=15,
            pairs_out_path=pairs_path,
        )

        pair_opts = pycolmap.ImportedPairingOptions()
        pair_opts.match_list_path = pairs_path
        pycolmap.match_image_pairs(
            database_path=db_path,
            matching_options=match_opts,
            pairing_options=pair_opts,
            verification_options=verify_opts,
        )
    matching_s = round(time.time() - t_match0, 2)

    t_sfm0 = time.time()
    if callback:
        callback("mapping", 68, "Solving unified 3D camera trajectory (Sim3d Bridging + Global BA)...")

    mapper_opts = pycolmap.IncrementalPipelineOptions()
    mapper_opts.min_num_matches = 10
    mapper_opts.multiple_models = True
    mapper_opts.mapper.abs_pose_min_num_inliers = 15
    mapper_opts.mapper.abs_pose_min_inlier_ratio = 0.15
    mapper_opts.mapper.init_min_num_inliers = 40
    mapper_opts.mapper.init_min_tri_angle = 4.0
    mapper_opts.mapper.filter_min_tri_angle = 1.0
    mapper_opts.triangulation.min_angle = 1.0
    mapper_opts.triangulation.ignore_two_view_tracks = False
    mapper_opts.extract_colors = True

    sparse_out = workspace_dir / "sparse"
    sparse_out.mkdir(parents=True, exist_ok=True)

    maps = pycolmap.incremental_mapping(
        database_path=db_path,
        image_path=images_dir,
        output_path=sparse_out,
        options=mapper_opts,
    )

    if not maps:
        raise RuntimeError("Could not find initial camera pair. Ensure video walkthrough has continuous spatial parallax.")

    merged_rec, fusion_stats = hybrid_geometry.bridge_and_ba_reconstructions(
        maps,
        min_common=3,
        min_model_images=3,
        min_model_points=30,
        run_ba=True,
    )
    if merged_rec.num_points3D() > 0:
        cols_check = np.array([p.color for p in merged_rec.points3D.values()], dtype=np.uint8)
        if not np.any(cols_check > 0):
            merged_rec.extract_colors_for_all_images(images_dir)

    # Try sliding-window multi-view foundation pointmaps (VGGT-1B) first if available locally;
    # otherwise retain align_and_densify_colmap_depth strictly as secondary fallback on low-VRAM/CPU
    t_depth0 = time.time()
    depth_stats = {"enabled": enable_local_depth, "points_added": 0, "skipped_reason": None, "backend": "colmap_secondary_fallback"}
    if enable_local_depth:
        reg_names = [im.name for im in merged_rec.images.values() if im.has_pose]
        mv_pm = hybrid_geometry.reconstruct_multiview_pointmaps(
            images_dir,
            reg_names,
            masks_dir=masks_dir,
            local_files_only=True,
            require_foundation=False,
        )
        if mv_pm.get("used") and mv_pm.get("points_added", 0) > 0:
            depth_stats = {"enabled": True, "skipped_reason": None, **{k: mv_pm[k] for k in ("backend", "points_added", "seed_normals_computed", "max_stitch_rel_err", "loop_closures") if k in mv_pm}}
        else:
            depth_maps, skip_reason = hybrid_geometry.infer_depth_maps_batch(
                images_dir, reg_names, local_files_only=True
            )
            if depth_maps:
                ds = hybrid_geometry.align_and_densify_colmap_depth(
                    merged_rec,
                    images_dir,
                    depth_maps,
                    max_new_points=50_000,
                    grid_stride=24,
                    min_consistent_views=2,
                    rel_depth_tol=0.08,
                    masks_dir=masks_dir,
                )
                depth_stats = {"enabled": True, "backend": "depth_anything_secondary_fallback", "skipped_reason": None, **ds}
            else:
                depth_stats["skipped_reason"] = mv_pm.get("skipped_reason") or skip_reason
    depth_s = round(time.time() - t_depth0, 2)

    sparse_target = workspace_dir / "sparse" / "0"
    sparse_target.mkdir(parents=True, exist_ok=True)
    merged_rec.write(sparse_target)

    all_cam_list = []
    cam_centers_by_id: dict[int, np.ndarray] = {}
    for iid, im in sorted(merged_rec.images.items(), key=lambda kv: kv[1].name):
        if not im.has_pose:
            continue
        cfw = im.cam_from_world() if callable(im.cam_from_world) else im.cam_from_world
        rot = cfw.rotation() if callable(cfw.rotation) else cfw.rotation
        R = np.asarray(rot.matrix(), dtype=np.float64)
        t = np.asarray(cfw.translation, dtype=np.float64)
        C = -R.T @ t
        fwd = R.T @ np.array([0.0, 0.0, 1.0])
        up = R.T @ np.array([0.0, -1.0, 0.0])
        cam_centers_by_id[iid] = C
        all_cam_list.append({
            "name": im.name,
            "pos": [float(C[0]), float(C[1]), float(C[2])],
            "forward": [float(fwd[0]), float(fwd[1]), float(fwd[2])],
            "up": [float(up[0]), float(up[1]), float(up[2])],
        })

    fused_xyz, fused_rgb, fused_track_lens, view_centroids, _ = _extract_and_dedup_colmap_points(
        merged_rec, all_cam_list, cam_centers_by_id
    )

    sfm_fusion_ba_s = round(time.time() - t_sfm0, 2)
    reg = len(all_cam_list)
    if callback:
        callback(
            "mapping",
            80,
            (
                f"Solved 360 camera trajectory: {reg}/{n_images} frames across "
                f"{fusion_stats['fused_submodels']}/{fusion_stats['raw_submodels']} fused segment(s) "
                f"(reproj={fusion_stats['post_ba_reproj_err_px']} px)!"
            ),
        )

    return {
        "cameras": all_cam_list,
        "xyz": fused_xyz,
        "rgb": fused_rgb,
        "track_lens": fused_track_lens,
        "view_centroids": view_centroids,
        "primary_model": merged_rec,
        "fusion_stats": fusion_stats,
        "depth_stats": depth_stats,
        "timings": {
            "masks_s": masks_s,
            "features_s": features_s,
            "matching_s": matching_s,
            "sfm_fusion_ba_s": sfm_fusion_ba_s,
            "depth_s": depth_s,
            "use_gpu": use_gpu,
        },
    }


def _estimate_oriented_quaternions(
    xyz: np.ndarray,
    neighbor_indices: np.ndarray,
    view_origins: np.ndarray | None = None,
) -> np.ndarray:
    """
    Compute local surface normal via PCA on k-nearest neighbors and orient each
    normal toward the centroid of cameras that observed the point (or origin fallback).
    """
    n = len(xyz)
    quats_u8 = np.zeros((n, 4), dtype=np.uint8)
    quats_u8[:, 0:3] = 128
    quats_u8[:, 3] = 255

    if neighbor_indices.shape[1] < 3:
        return quats_u8

    neighborhoods = xyz[neighbor_indices]  # (N, k, 3)
    centered = neighborhoods - neighborhoods.mean(axis=1, keepdims=True)
    covs = np.einsum("nki,nkj->nij", centered, centered) / max(1, neighbor_indices.shape[1] - 1)
    _, eigvecs = np.linalg.eigh(covs)  # ascending eigenvalues -> col 0 is normal

    normals = eigvecs[:, :, 0]
    look_vecs = (view_origins - xyz) if view_origins is not None and len(view_origins) == n else (-xyz)
    dots = np.sum(normals * look_vecs, axis=1)
    normals = np.where(dots[:, None] < 0, -normals, normals)
    normals /= np.maximum(np.linalg.norm(normals, axis=1, keepdims=True), 1e-8)

    # Construct orthonormal basis [tangent1, tangent2, normal]
    ref = np.where(np.abs(normals[:, 1:2]) < 0.9, np.array([[0.0, 1.0, 0.0]]), np.array([[1.0, 0.0, 0.0]]))
    t1 = np.cross(ref, normals)
    t1 /= np.maximum(np.linalg.norm(t1, axis=1, keepdims=True), 1e-8)
    t2 = np.cross(normals, t1)

    rot_mats = np.stack([t1, t2, normals], axis=2)  # (N, 3, 3)
    dets = np.linalg.det(rot_mats)
    rot_mats[dets < 0, :, 0] *= -1.0

    xyzw = Rotation.from_matrix(rot_mats).as_quat().astype(np.float32)
    quats_u8 = np.clip(np.round((xyzw + 1.0) / 2.0 * 255.0), 0, 255).astype(np.uint8)
    return quats_u8


def synthesize_3d_gaussians(
    reconstruction,
    splat_output_path: Path,
    cameras_output_path: Path,
    callback=None,
) -> tuple[int, int]:
    """
    Synthesizes oriented 3D Gaussian surfels from multi-view geometry.
    Computes scale-invariant k-d tree spatial covariance, camera-facing PCA normals, and purges floaters.
    """
    if callback:
        callback("synthesizing", 85, "Synthesizing oriented 3D Gaussian surfels & computing camera-facing normals...")

    view_centroids = None
    if isinstance(reconstruction, dict):
        cam_list = reconstruction["cameras"]
        xyz = reconstruction["xyz"]
        rgb = reconstruction["rgb"]
        track_lens = reconstruction["track_lens"]
        view_centroids = reconstruction.get("view_centroids")
    else:
        cam_list = []
        cam_centers_by_id: dict[int, np.ndarray] = {}
        for iid, img in sorted(reconstruction.images.items(), key=lambda x: x[1].name):
            cfw = img.cam_from_world() if callable(img.cam_from_world) else img.cam_from_world
            rot = cfw.rotation() if callable(cfw.rotation) else cfw.rotation
            R = rot.matrix()
            t = cfw.translation
            C = -R.T @ t
            cam_centers_by_id[iid] = C
            forward = (R.T @ np.array([0, 0, 1.0])).tolist()
            up = (R.T @ np.array([0, -1.0, 0])).tolist()
            cam_list.append({
                "name": img.name,
                "pos": [float(C[0]), float(C[1]), float(C[2])],
                "forward": [float(forward[0]), float(forward[1]), float(forward[2])],
                "up": [float(up[0]), float(up[1]), float(up[2])],
            })

        pts = reconstruction.points3D
        n_pts = len(pts)
        if n_pts == 0:
            raise ValueError("Reconstruction yielded 0 3D points.")
        xyz = np.zeros((n_pts, 3), dtype=np.float32)
        rgb = np.zeros((n_pts, 3), dtype=np.uint8)
        track_lens = np.zeros(n_pts, dtype=np.int32)
        view_centroids = np.zeros((n_pts, 3), dtype=np.float32)
        fallback_c = np.mean(list(cam_centers_by_id.values()), axis=0) if cam_centers_by_id else np.zeros(3)
        for i, (_, p) in enumerate(pts.items()):
            xyz[i] = p.xyz
            rgb[i] = p.color
            track_lens[i] = len(p.track.elements)
            obs = [cam_centers_by_id[el.image_id] for el in p.track.elements if el.image_id in cam_centers_by_id]
            view_centroids[i] = np.mean(obs, axis=0) if obs else fallback_c

    if len(xyz) < 4:
        raise ValueError(f"Reconstruction yielded too few 3D points ({len(xyz)}).")

    # Multi-view consensus filter (with safe fallback so mid-sized clouds keep 2-view BA points for SOR/visibility pruning)
    min_track = 3 if len(xyz) > 60000 else 2
    track_mask = track_lens >= min_track
    if np.sum(track_mask) >= 4:
        xyz = xyz[track_mask]
        rgb = rgb[track_mask]
        track_lens = track_lens[track_mask]
        if view_centroids is not None:
            view_centroids = view_centroids[track_mask]

    # Multi-view frustum visibility + spatial outlier removal (SOR Floater Purge)
    import hybrid_geometry

    vis_cameras = None
    if isinstance(reconstruction, dict) and reconstruction.get("primary_model") is not None:
        vis_cameras = hybrid_geometry.extract_colmap_cameras_for_visibility(reconstruction["primary_model"])
    elif not isinstance(reconstruction, dict):
        vis_cameras = hybrid_geometry.extract_colmap_cameras_for_visibility(reconstruction)

    alpha_proxy = np.ones(len(xyz), dtype=np.float32)
    keep_mv, _ = hybrid_geometry.prune_gaussians_multiview(
        xyz, alpha_proxy, cameras=vis_cameras, alpha_min=0.05, min_views=2, nn_k=12, nn_mult=3.0, nn_pct=95.0
    )
    if np.sum(keep_mv) >= 4:
        xyz = xyz[keep_mv]
        rgb = rgb[keep_mv]
        track_lens = track_lens[keep_mv]
        if view_centroids is not None:
            view_centroids = view_centroids[keep_mv]

    N_clean = len(xyz)

    # Align floor horizontally via mean camera up-vector, then center at (0, 0, 0)
    xyz, cam_list, R_align = hybrid_geometry.level_cameras_and_points(xyz, cam_list)
    centroid = np.median(xyz, axis=0)
    xyz = xyz - centroid

    if view_centroids is not None:
        view_centroids = (view_centroids @ R_align.T).astype(np.float32) - centroid

    for cam in cam_list:
        cam["pos"] = [
            float(cam["pos"][0] - centroid[0]),
            float(cam["pos"][1] - centroid[1]),
            float(cam["pos"][2] - centroid[2]),
        ]

    overview_spawn = hybrid_geometry.compute_overview_spawn(cam_list)
    cameras_data = {
        "count": len(cam_list),
        "initial": 0 if cam_list else 0,
        "overview_spawn": overview_spawn,
        "cameras": cam_list,
    }
    cameras_output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_cam_path = cameras_output_path.with_name(cameras_output_path.name + ".tmp")
    with open(tmp_cam_path, "w", encoding="utf-8") as f:
        json.dump(cameras_data, f, indent=2)
    os.replace(tmp_cam_path, cameras_output_path)

    if callback:
        callback("synthesizing", 92, f"Fitting {N_clean:,} scale-adaptive 3D Gaussian surfels...")

    # Re-query clean cloud for scale-invariant surfel sizing and camera-facing PCA normals
    clean_tree = cKDTree(xyz)
    k_clean = min(12, N_clean)
    clean_dists, clean_indices = clean_tree.query(xyz, k=k_clean, workers=-1)
    nn_slice = clean_dists[:, 1:min(4, k_clean)]
    avg_neighbor_dist = np.mean(nn_slice, axis=1).astype(np.float32)
    med_nn = max(1e-5, float(np.median(avg_neighbor_dist)))
    s_xy = np.clip(avg_neighbor_dist * 0.45, max(1e-5, med_nn * 0.12), max(5e-5, med_nn * 3.5))
    s_z = s_xy * 0.15
    scales = np.stack([s_xy, s_xy, s_z], axis=1)

    quaternions = _estimate_oriented_quaternions(xyz, clean_indices, view_origins=view_centroids)

    alpha = np.clip(220 + track_lens * 10, 235, 255).astype(np.uint8)
    rgba = np.column_stack([rgb, alpha])

    # Sort opaque-first for optimal overdraw culling
    order = np.argsort(-alpha)
    xyz = xyz[order]
    scales = scales[order]
    rgba = rgba[order]
    quaternions = quaternions[order]

    buf = np.zeros(N_clean, dtype=[
        ('x', '<f4'), ('y', '<f4'), ('z', '<f4'),
        ('sx', '<f4'), ('sy', '<f4'), ('sz', '<f4'),
        ('r', 'u1'), ('g', 'u1'), ('b', 'u1'), ('a', 'u1'),
        ('qx', 'u1'), ('qy', 'u1'), ('qz', 'u1'), ('qw', 'u1'),
    ])
    buf['x'], buf['y'], buf['z'] = xyz[:, 0], xyz[:, 1], xyz[:, 2]
    buf['sx'], buf['sy'], buf['sz'] = scales[:, 0], scales[:, 1], scales[:, 2]
    buf['r'], buf['g'], buf['b'], buf['a'] = rgba[:, 0], rgba[:, 1], rgba[:, 2], rgba[:, 3]
    buf['qx'], buf['qy'], buf['qz'], buf['qw'] = quaternions[:, 0], quaternions[:, 1], quaternions[:, 2], quaternions[:, 3]

    splat_output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_splat_path = splat_output_path.with_name(splat_output_path.name + ".tmp")
    with open(tmp_splat_path, "wb") as f:
        f.write(buf.tobytes())
    os.replace(tmp_splat_path, splat_output_path)

    if callback:
        callback("completed", 100, f"Reconstruction Complete! Generated {N_clean:,} oriented surfels & {len(cam_list)} cameras.")

    return N_clean, len(cam_list)


def process_video_pipeline(video_path: Path, output_web_dir: Path, callback=None) -> dict:
    """Full end-to-end pipeline from video file to web/scene.splat, cameras.json, quality_report.json, and nav_data.json."""
    import hybrid_geometry

    t0 = time.time()
    output_web_dir.mkdir(parents=True, exist_ok=True)
    work_dir = video_path.parent / f"{video_path.stem}_run"
    frames_dir = work_dir / "frames"
    workspace_dir = work_dir / "colmap_workspace"

    if callback:
        callback("starting", 5, f"Initializing Namma Space reconstruction for {video_path.name}...")

    t_ext0 = time.time()
    frames, kf_stats = extract_video_frames(
        video_path, frames_dir, target_fps=2.5, callback=callback, return_stats=True
    )
    extract_s = round(time.time() - t_ext0, 2)

    recon = solve_camera_poses_colmap(frames_dir, workspace_dir, callback=callback)

    t_syn0 = time.time()
    splat_path = output_web_dir / "scene.splat"
    cameras_path = output_web_dir / "cameras.json"
    n_gaussians, n_cams = synthesize_3d_gaussians(recon, splat_path, cameras_path, callback=callback)
    gaussian_synthesis_s = round(time.time() - t_syn0, 2)

    cams_written = json.loads(cameras_path.read_text(encoding="utf-8")).get("cameras", [])
    primary = recon.get("primary_model") if isinstance(recon, dict) else recon
    fusion_stats = recon.get("fusion_stats", {}) if isinstance(recon, dict) else {}
    depth_stats = recon.get("depth_stats", {}) if isinstance(recon, dict) else {}
    reproj_err = fusion_stats.get("post_ba_reproj_err_px")
    if reproj_err is None and primary is not None and hasattr(primary, "compute_mean_reprojection_error"):
        reproj_err = primary.compute_mean_reprojection_error()

    total_s = round(time.time() - t0, 2)
    stage_timings = {
        "extract_s": extract_s,
        **(recon.get("timings", {}) if isinstance(recon, dict) else {}),
        "gaussian_synthesis_s": gaussian_synthesis_s,
        "total_s": total_s,
    }

    dt_splat = np.dtype([
        ("x", "<f4"), ("y", "<f4"), ("z", "<f4"),
        ("sx", "<f4"), ("sy", "<f4"), ("sz", "<f4"),
        ("r", "u1"), ("g", "u1"), ("b", "u1"), ("a", "u1"),
        ("qx", "u1"), ("qy", "u1"), ("qz", "u1"), ("qw", "u1"),
    ])
    splat_recs = np.fromfile(splat_path, dtype=dt_splat)
    splat_xyz = np.column_stack([splat_recs["x"], splat_recs["y"], splat_recs["z"]]) if len(splat_recs) else np.zeros((0, 3), dtype=np.float32)
    splat_scales = np.column_stack([splat_recs["sx"], splat_recs["sy"], splat_recs["sz"]]) if len(splat_recs) else None

    report = hybrid_geometry.compute_reconstruction_quality_report(
        registered_frames=n_cams,
        total_frames=len(frames),
        sparse_points=len(recon["xyz"]) if isinstance(recon, dict) else len(recon.points3D),
        final_gaussians=n_gaussians,
        cameras=cams_written,
        scales=splat_scales,
        reprojection_error=reproj_err,
        pipeline_mode="local_cpu_sfm_surfels",
        xyz=splat_xyz,
    )
    report["keyframe_stats"] = kf_stats
    report["fusion_stats"] = fusion_stats
    report["depth_stats"] = depth_stats
    report["stage_timings_s"] = stage_timings

    report_path = output_web_dir / "quality_report.json"
    tmp_rep = report_path.with_name(report_path.name + ".tmp")
    tmp_rep.write_text(json.dumps(report, indent=2), encoding="utf-8")
    os.replace(tmp_rep, report_path)

    # Generate 2D NavMesh occupancy grid, bounds, and POI waypoints
    nav_data = hybrid_geometry.build_navigation_metadata(splat_xyz, cams_written)
    nav_path = output_web_dir / "nav_data.json"
    tmp_nav = nav_path.with_name(nav_path.name + ".tmp")
    tmp_nav.write_text(json.dumps(nav_data, indent=2), encoding="utf-8")
    os.replace(tmp_nav, nav_path)

    return {
        "success": True,
        "gaussians": n_gaussians,
        "cameras": n_cams,
        "elapsed_seconds": total_s,
        "splat_size_bytes": splat_path.stat().st_size,
        "quality_report": report,
        "fusion_stats": fusion_stats,
        "stage_timings_s": stage_timings,
        "nav_data": {"pois": len(nav_data["pois"]), "grid_size": nav_data["grid_size"]},
    }

