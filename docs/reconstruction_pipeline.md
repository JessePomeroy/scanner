# Reconstruction Pipeline

The backend currently supports the command sequence needed for local
COLMAP/OpenMVS reconstruction:

1. `colmap feature_extractor`
2. `colmap exhaustive_matcher` or `colmap sequential_matcher`
3. `colmap mapper`
4. `colmap image_undistorter`
5. `colmap patch_match_stereo`
6. `colmap stereo_fusion`
7. Optional OpenMVS import, depth, meshing, and texturing

When OpenMVS follows, it computes its own depth, so the backend and the GPU
runner skip steps 5 and 6. The backend returns to them by itself if
`DensifyPointCloud` fails twice or finds fewer than 10,000 points: it then meshes
COLMAP's fused cloud, keeps the reviewed region and masks, and records a
`depth_fallback` step in `metadata/processing.json`. That can add hours. Set
`SCANNER_COLMAP_DENSE_CLOUD=on` to always run steps 5 and 6 as well.

Install COLMAP/OpenMVS locally before using reconstruction mode. Validation mode
does not require those native tools.

The Homebrew COLMAP build on macOS can run sparse reconstruction, but dense
stereo currently requires CUDA. For local Mac testing, run sparse reconstruction
first and export `sparse/sparse_points.ply`. Dense reconstruction should run on a
CUDA-capable Linux workstation or cloud worker.

The native CachyOS RTX 3070 workstation now passes the pinned tool inventory
gate and has completed CUDA COLMAP on the frozen benchmark. The strict checker
proves installation and tool/GPU visibility only; it does not exercise a real
OpenMVS CUDA workload or guarantee that `DensifyPointCloud` will complete.

For phone scans, `sequential_matcher` is the default local smoke-test matcher
because frames are captured in temporal order. Keep `exhaustive_matcher`
available for slower quality checks and difficult scans.

## Backend Planning

Use `experiments/scripts/plan_reconstruction_backend.py` to validate a scan package and
write a JSON command plan without executing a reconstruction backend:

```bash
python3 experiments/scripts/plan_reconstruction_backend.py scan.zip --backend colmap_openmvs
python3 experiments/scripts/plan_reconstruction_backend.py scan.zip \
  --backend colmap_openmvs \
  --openmvs-point-cloud-source colmap_fused \
  --scope-mode unbounded
python3 experiments/scripts/plan_reconstruction_backend.py scan.zip --backend meshroom
python3 experiments/scripts/plan_reconstruction_backend.py scan.zip --backend alicevision
```

By default, reports and extracted scan files are written to
`ScannerPlans/<scan_id>/<backend>/`, which is ignored by Git. Use `--work-dir`
or `--report` when you want a specific location.

Supported planners:

- `colmap_openmvs`: the primary production path for Blender-ready OBJ output.
- `meshroom`: an alternate photogrammetry path through `meshroom_batch`.
- `alicevision`: an experimental direct AliceVision command chain for future
  workstation tuning.

The COLMAP/OpenMVS planner defaults to
`--openmvs-point-cloud-source openmvs_densify --scope-mode auto_roi`. The
explicit `colmap_fused` mode still runs COLMAP dense fusion, then has
`InterfaceCOLMAP` import `dense/fused.ply` as its view-aware `dense/scene.ply`.
It skips `DensifyPointCloud` and passes `scene.ply` to `ReconstructMesh`. The
command-line runners fail closed when automatic ROI or OpenMVS masks would be
needed; only the backend's fallback applies masks to this cloud.
Every planned OpenMVS command includes the dense workspace as its explicit
`--working-folder`, so relative image references remain correct when a command
is executed from a benchmark wrapper or another caller directory. The same
source switches are available on `scripts/reconstruct_gpu.py`.

The July benchmark established a manual version of that recovery route: CUDA
COLMAP completed, a correct-working-directory OpenMVS densification retry hit a
CUDA invalid-argument failure, and direct meshing/texturing of the imported
cloud produced a 3,652,543-vertex, 7,297,100-face OBJ with two 8192-pixel
texture atlases. The failure came from COLMAP's depth maps: `InterfaceCOLMAP`
converts them at full photo size, and `DensifyPointCloud`, working at half that
size, loads them without checking. The backend now removes them first. The
automated path still needs a real benchmark rerun; GLB and
Gaussian deliverables are not yet complete.

The Meshroom planner is the safer AliceVision route because Meshroom owns the
pipeline graph and command wiring. The direct AliceVision plan is useful for
inspection and later optimization, but command names and options may need
adjustment for the exact installed AliceVision release.
