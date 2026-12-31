# Backend and app reference

Detailed notes for the parts most people never need: the upload API, the older
review flow (masks and a 3D region approved on the phone), the command-line
runners and the storage rules. The everyday path is in the
[README](../README.md).

## One-box Object flow

This is the flow the README describes; the page at `/` is a client of it.

| Request | Purpose |
| --- | --- |
| `POST /scans?run_reconstruction=true&object_preset=preview` | Upload an Object scan. `detail` is the slower preset. Add `export_style=retro` and optionally `retro_triangles=500\|1000\|2000` for a low-poly copy. |
| `GET /scans/summary?limit=50` | The short list the web page polls: id, status, stage, photo count and creation time. Send back its `ETag` in `If-None-Match` to get an empty `304` while nothing changed. |
| `POST /uploads?size=BYTES&...` and the four requests under [Resumable uploads](#resumable-uploads) | The same upload in a form that survives a dropped connection. The page and the phone app use this; the phone app falls back to `POST /scans` if the answers are of no use to it. |
| `GET /scans/{id}` | Job record. A job that needs its box is `processing` at stage `awaiting_box`. |
| `GET /scans/{id}/photos` | Frame ids and sizes of the capture photos. |
| `GET /scans/{id}/photos/{frame_id}?max_size=1280` | A reduced JPEG of one photo for drawing the box. |
| `POST /scans/{id}/object-box` | Start the job. JSON body: `{"frame_id": 1, "box": [x0, y0, x1, y1]}` in 0-1 coordinates of that saved photo, plus optional `preset`, `export_style` and `retro_triangles` that override the upload's choices. |
| `GET /scans/{id}/thumbnail?max_size=256` | The finished model's preview, else the first photo. |
| `GET /scans/{id}/artifacts`, `GET /scans/{id}/files/{path}` | List and download results: `model_blend`, `model_glb`, `model_preview`, `textured_bundle`, and the `retro_*` files. |
| `POST /scans/{id}/again` | Make a new scan from the stored package of a finished or failed one and answer with its job record, like an upload would. An active scan answers 409; 404 means the package is gone and must be uploaded. |
| `DELETE /scans/{id}` | Remove a finished or not-yet-started scan's upload, working files and record. The library copy is kept. A running job answers 409. |

Behaviour worth knowing:

- A package that already contains a schema 1.1 `single_box` selection starts
  without pausing.
- A capture-time outline, an older mask draft or generated proposals would
  conflict with the box. They are moved to `superseded/` inside the job's
  working copy; the uploaded ZIP is never edited.
- Only one heavy job runs at a time. A job that has its box waits for the
  computer and starts by itself, including after a backend restart. A job
  waiting for its box also survives a restart.
- With `SCANNER_EARLY_START=on`, an idle computer does steps 2 to 5 for a scan
  that still waits for its box, in a hidden `.early` folder of its workspace.
  The job record does not change, and the box joins whatever step is running.
  Any other job stops this work at once. A scan is prepared once per backend
  start, only within a day of its upload and only with 20 GB of disk free, so a
  box that is never drawn costs little. If the work failed, was stopped, or was
  made for the other quality, the job does every step itself. The scan's
  `metadata/processing.json` says which under `early_start`.
- Progress arrives in the job `message` as `Step N of 9: ...`.
- If the Blender files cannot be made, the job still completes with the OBJ
  bundle and its message says so.
- With `SCANNER_OBJECT_UPLOADS=one_box`, an Object upload that asks for the
  older review steps is sent through this flow instead. Scene uploads are not
  affected.

### Resumable uploads

| Request | Purpose |
| --- | --- |
| `POST /uploads?size=BYTES` | Open an upload. Takes every option of `POST /scans` and answers `{"upload_id": ..., "offset": 0}`. |
| `PATCH /uploads/{id}?offset=N` | Append the raw request body (not multipart) at byte `N`. Any split works, including the whole file at once. |
| `POST /uploads/{id}/resume` | After a lost connection: stop the old one if it still looks open and answer with the `offset` to send from. |
| `POST /uploads/{id}/finish` | Create the job. Answers like `POST /scans`; the scan id is the upload id, so repeating a finish whose answer was lost is safe. |
| `DELETE /uploads/{id}` | Cancel and remove the partial file. |

Bytes go straight to `scans/incoming/resumable/`, and finishing moves the file
to `scans/incoming/` through the same job creation and checks as `POST /scans`.
A wrong offset, a second simultaneous writer or an early finish answers 409,
more bytes than declared (or a size over 16 GiB) 413, and a full disk 507; the
bytes already stored stay usable. An upload that has been silent for 24 hours is
removed, checked every hour and at every start.

At most eight uploads can be open, and a new one is only accepted when the disk
also has room for what the others have yet to send. When either limit is reached,
the longest-silent uploads make way: after ten minutes without data, or one
minute if nothing was ever sent. If that is not enough the new upload is refused
with 429 or 507. An upload that is receiving data is never removed.

## iOS App

Open the app in Xcode:

```bash
open ios/ScannerApp.xcodeproj
```

The active capture path qualifies useful live AR frames, then requests a
pose-synchronized JPEG with `ARSession.captureHighResolutionFrame`. If that
request is unavailable or fails its qualification checks, the app packages the
already-qualified live frame and records an explicit fallback reason. It also
records source/resolution provenance, blur scores, motion deltas, movement
speed, rejected-frame counts, and an export summary in
`metadata/session.json`. Scans include an ARFrame-derived `video/scan.mov` and
`metadata/video.json` when the device can encode the live camera stream. The
software path and package audit are implemented; physical-iPhone resolution,
cadence, thermal, pose, and texture-quality validation remain.

The app requires a physical ARKit-capable device for scanning. The simulator
build is useful for compile checks, but world tracking is unavailable there.

Exported ZIP packages appear in the app's `Scans` tab. Use that gallery to
refresh local exports and reopen the share sheet for an existing package without
starting a new scan. Delete a gallery item to remove the ZIP and matching
extracted scan folder from the device. ZIP export streams file contents to disk
so packages with video or many keyframes do not require the full archive to sit
in memory.

Each gallery row also has an upload button. It sends the existing ZIP to the
backend URL configured in the `Jobs` tab for CUDA reconstruction. The
client streams the ZIP into a temporary multipart body off the main UI thread,
then URLSession uploads that file without loading the archive into one `Data`
value. The temporary body is removed after success, failure, or cancellation;
an abandoned body from a terminated process is removed when the upload client
next starts. The original gallery ZIP is never modified. Upload results link
the user back to the `Jobs` tab for lifecycle details.

The `Jobs` tab reads recent reconstruction jobs from a configurable backend URL
and shows status, lifecycle stage, message, capture counts, and update time. The
URL is saved on device. `http://localhost:8000` works when the backend is local
to the simulator; on iPhone, enter the Mac or PC LAN URL instead.

Terminal jobs with published outputs open a typed result list. The app downloads
one result at a time directly to an app-owned temporary file, verifies the exact
byte count declared by the backend, and presents the file through the iOS share
sheet. Closing the sheet, leaving the result screen, or cancelling removes that
temporary copy. A later launch also removes result files abandoned by a
terminated process.

PLY result rows also offer an in-app point-cloud preview. The loader memory-maps
the owned temporary file, validates ASCII or little/big-endian binary vertex
records, and deterministically samples at most 120,000 points for SceneKit.
Vertex colors are preserved when present. The preview supports orbit, zoom, pan,
and adjustable point size without changing the downloaded reconstruction.

## Backend

Create an environment and install dependencies:

```bash
cd backend
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app
```

For everyday use run it as a service with `scripts/install_services.sh`
instead. Avoid `--reload` outside development: a reload interrupts a running
reconstruction.

### SAM2 object processing on the PC

The optional automatic Object workflow uses one box on one saved photo. The PC
tracks that subject with SAM 2.1 Small, aligns cameras using the full scene, then
applies the generated masks to OpenMVS geometry and texturing. It produces a
portable textured OBJ bundle for Blender. Scene reconstruction and the existing
representative-polygon review workflow keep their existing behavior.

SAM2 runs in a separate Python 3.11 process; the FastAPI process does not import
PyTorch. From the repository root, with `uv` installed:

```bash
uv venv --seed --python 3.11 backend/.venv-sam2
backend/.venv-sam2/bin/python -m pip install -r backend/requirements-sam2-runtime.txt
SAM2_BUILD_CUDA=0 backend/.venv-sam2/bin/python -m pip install --no-build-isolation -r backend/requirements-sam2.txt
backend/.venv-sam2/bin/python scripts/install_sam2_model.py
```

Alternatively, create that environment with `python3.11 -m venv` before the pip
commands. Installation downloads several GB of runtime packages. It does not
alter the backend's existing `.venv`. The worker pins PyTorch 2.7.1 with CUDA 12.6,
TorchVision 0.22.1, and an exact [upstream SAM2 revision](https://github.com/facebookresearch/sam2/tree/2b90b9f5ceec907a1c18123530e92e794ad901a4).
This avoids carrying the experiment's PyTorch 2.5.1 into the backend; that version
is affected by the upstream [model-loading advisory](https://github.com/pytorch/pytorch/security/advisories/GHSA-53q9-r3pm-6pq6).

The installer downloads only the pinned Small checkpoint and verifies its SHA256.
Use `--source /path/to/sam2.1_hiera_small.pt` to reuse a verified local copy.
An existing, different checkpoint is never overwritten. Inference does not
download models or send capture photos to a cloud service. The optional SAM2
CUDA cleanup extension is disabled, matching the tested workflow.

Defaults are `backend/.venv-sam2/bin/python` and
`backend/models/sam2.1_hiera_small.pt`. Operators can override them with
`SCANNER_SAM2_PYTHON` and `SCANNER_SAM2_CHECKPOINT`; uploaded packages cannot
select executable code or model files. An NVIDIA CUDA GPU is required. The
worker exits before COLMAP/OpenMVS starts, releasing its GPU allocations.

Automatic processing is opt-in:

```bash
curl -F 'file=@scan.zip' \
  'http://localhost:8000/scans?run_reconstruction=true&object_preset=preview'
```

Use `object_preset=detail` for the higher-resolution pass. Both presets process
all capture photos; the 69-photo subset experiment is not an automatic photo
selection policy. Preview uses prepared images up to 1600 pixels and dense
reconstruction up to 960; Detail uses 3200 and 1920 respectively. Both use four
CPU threads, four neighboring views, two-view fusion, no mesh refinement, and
the tested seam-leveling-off texture policy. They do not run a redundant COLMAP
dense-stereo pass before OpenMVS densification.

The package must be an `object_scan` with 3–300 time-ordered photos. The box
normally arrives afterwards through `POST /scans/{id}/object-box`. A package
may instead carry it as `metadata/mask_authoring.json` in this format:

```json
{
  "schema_version": "1.1",
  "authoring_mode": "single_box",
  "coordinate_space": "normalized_capture_image",
  "mask_convention": "white_keep_black_exclude",
  "revision": 1,
  "representative_frames": [{
    "frame_id": 1,
    "image": "images/frame_000001.jpg",
    "regions": [{
      "operation": "keep",
      "points": [
        {"x": 0.30, "y": 0.26}, {"x": 0.59, "y": 0.26},
        {"x": 0.59, "y": 0.48}, {"x": 0.30, "y": 0.48}
      ]
    }]
  }]
}
```

The four corners must describe one axis-aligned rectangle in boundary order,
bound to an exact frame ID and image path. Coordinates refer to that saved
photo, not the live camera view. A seed can be in the middle of a capture;
tracking then runs in both directions. Mixed image sizes/aspects are letterboxed
for tracking and mapped back to each original photo's dimensions. Originals
are not resized or replaced.

Do not combine an object preset with `review_scope=true`, `use_masks=true`, or
another scope/mask profile on the request, or with precomputed reconstruction
folders in the package; those fail. Capture masks and older drafts in the
package are set aside as described above. Legacy schema 1.0 polygons are never
reinterpreted as boxes.

Valid proposals are promoted under `single_box_automatic_v1`, with report state
`auto_accepted` and `human_reviewed: false`. Area/position changes are retained as
warnings, not approval stops. Empty or malformed masks, missing runtime/model,
worker failures, or fewer than 80% aligned photos fail the job and preserve its
archive and working package. Reports retain optional mask overlays; they are
not a claim of segmentation accuracy. No calibrated SAM2 confidence is invented.

Camera alignment starts from the phone's own positions when they fit the matched
photos, and COLMAP refines them. Otherwise, or if the result fits poorly, COLMAP
aligns the photos on its own, with one more try at its default settings when fewer
than 80% align. `camera_alignment` in `metadata/processing.json` names the way used
and the reason.

SAM2 has a ten-minute worker timeout. Automatic reconstruction has a total
30-minute Preview or 45-minute Detail budget, plus point-count gates before
meshing. The existing shared heavy-work lock prevents competing Scanner jobs.
RAM limits are a service configuration, not a Python guarantee. The unit in
`deploy/systemd/` sets the 32 GiB, no-swap cap the 138-photo verification used.

The box is drawn on the backend's page, not in the app. The app's own mask
editor still writes the older representative-frame draft, which this flow sets
aside. Installing these dependencies does not restart or deploy the running
backend service.

### Retro / PS1-style exports

Retro is a derived export style, not a lower-quality capture mode or PS1 hardware
emulator. Keep capturing normally: the PC preserves the original reconstruction
and creates a separate simplified copy. The preset uses a 500-, 1000-, or
2000-triangle budget (500 by default), a newly unwrapped 256×256 atlas, baked photo color reduced
to 5 bits per channel, nearest-neighbor filtering and an unlit material. The
reported triangle count can be slightly below the requested budget. No geometry
components are automatically removed and no missing surfaces are invented.

Export an existing textured OBJ without reconstructing it again:

```zsh
backend/.venv/bin/python scripts/export_retro_asset.py \
  /path/to/scene_textured.obj /path/to/new-retro-output \
  --triangles 500
```

Use `--texture-size 128` for a chunkier texture, or `--dither` for deterministic
ordered dithering. The default is 500 triangles and a 256-pixel atlas without
dithering; `--triangles 1000` or `--triangles 2000` retain a smoother shape. The input
must be a textured OBJ with local, valid material/texture dependencies and at
most three million triangles. The output directory must be new; existing assets
are never replaced. Blender 5.2 is the native runtime verified for this feature.

For a new automatic Object job, request Retro alongside either reconstruction
quality preset:

```zsh
curl -F 'file=@scan.zip' \
  'http://localhost:8000/scans?run_reconstruction=true&object_preset=preview&export_style=retro'
```

`export_style` defaults to `standard`, preserving existing behavior. Retro API
exports require an automatic object preset; their triangle budget must be 500,
1000 or 2000, and defaults to 500 when omitted. The API uses the default
256-pixel/no-dither style. Original model
downloads remain available alongside `retro_blend`, `retro_glb`, `retro_bundle`
(OBJ/MTL/PNG ZIP), and verification reports. GLB carries its embedded texture,
unlit material and nearest sampling; OBJ consumers must choose pixelated/unlit
display themselves because those viewer settings are not portable in MTL.

Export runs under the shared heavy-work lock with four Blender CPU threads and
a ten-minute timeout, bounded further by the remaining object-job time budget.
Service-level RAM limits still apply separately. Only a private, validated copy
of the source is passed to Blender; the original files are hash-checked before
and after. A fresh Blender process reopens the `.blend` and imports the GLB,
then the backend verifies their texture/material contract and packages the OBJ.
Failures retain logs and partial results without replacing the source model.

This is an automated starting point, not hand-authored game topology. Coarse
silhouettes, thin tags/ribbons, texture projection and existing scan artifacts
still need visual inspection. Vertex jitter, affine texture warping and other
renderer effects are not included. The page's box screen offers the Retro copy
and its triangle budget; the CLI and API accept the same choices.

The offline suite includes export boundaries and color/preset tests. To also
run the real bake, dithering, triangle-budget and portable-file regression on a
machine with Blender installed (while no other Scanner work is running):

```zsh
SCANNER_TEST_NATIVE_RETRO=1 backend/.venv/bin/python -m unittest discover \
  -s tests -p test_retro_export.py -v
```

To view job status from an iPhone on the same trusted LAN, bind the backend to
the workstation network interface:

```bash
uvicorn app.main:app --reload --host 0.0.0.0
```

Then enter `http://<workstation-lan-ip>:8000` in the app's `Jobs` tab. The
backend currently has no authentication, so do not expose this listener to the
public internet or an untrusted network.

Updated API, reconstruction CLI, and desktop workers share one fail-fast
heavy-job admission lock per OS user. One-box Object jobs wait for it and start
by themselves, in the order their boxes were submitted, including after a
backend restart or a clock change. Any number can wait: each has its own thread,
so the API keeps answering. When several backends share the lock, their front
jobs take turns. Stopping the backend ends the running job and its native tool;
the job is recorded as failed and the waiting ones stay queued for the next
start. A backend that was killed ends, at its next start, a tool it left running.
It recognises its own by the inherited lock, never by name; anyone else's is
waited for. A second backend on the same scans folder refuses to start. In the older
review flow a busy initial reconstruction fails with a clear message, and a busy
reviewed continuation stays at its checkpoint for manual retry. Native workers
inherit the lock so a surviving child still excludes competing jobs if its
Python supervisor exits. Existing desktop memory limits remain separate: this
guard cannot limit another app's RAM.

The persistent lock is `~/.local/state/scanner/heavy-work.lock`; do not delete it
to clear a busy status. `SCANNER_HEAVY_LOCK` is for tests or explicitly coordinated
deployment. All cooperating launchers must share its inode and user; raw native
commands, other users, and unconfigured containers are not automatically covered.
Docker/host coordination requires an explicitly shared lock and matching UID.

Upload a scan package in validation-only mode:

```bash
curl -F "file=@scan.zip" "http://localhost:8000/scans"
```

Incoming uploads are copied from FastAPI's spooled upload in bounded 1 MiB
chunks. Blocking writes and syncs run off the event loop. The backend fsyncs a
temporary sibling file, atomically publishes the final incoming ZIP without
clobbering late or concurrent paths, and syncs the containing directory on
macOS/Linux. Read failures and request
cancellation remove partial or newly published files and mark the job failed
instead of leaving a truncated package that looks complete. Job-state failure
recording is best-effort and never replaces the original storage error or
cancellation.

Validation-only extraction, package checks, and final placement also run off the
event loop. Unexpected validation failures mark the job failed and preserve its
partial workspace; a failed preservation move does not hide the original error.
Existing processing, completed, or failed workspaces are never replaced. After
the ZIP is stored, validation can finish even if its HTTP caller disconnects.

Run reconstruction mode when COLMAP is installed:

```bash
curl -F "file=@scan.zip" "http://localhost:8000/scans?run_reconstruction=true"
```

To stop after sparse alignment for a future 3D-region review, request the
durable checkpoint explicitly:

```bash
curl -F "file=@scan.zip" \
  "http://localhost:8000/scans?run_reconstruction=true&run_dense=true&run_openmvs=true&review_scope=true"
```

The job remains in the `awaiting_scope` stage and publishes its sparse PLY,
registered-camera JSON, and continuation checkpoint as downloadable artifacts.
The iPhone uploader enables this flow by default. In Jobs, open the sparse PLY,
adjust the cyan box, then tap **Save & Continue**.

This sparse alignment works like an Object scan's: it finds details in photo
copies of at most 1600 pixels, matches the photos likely to show the same thing
as well as neighbors in capture order, and starts from the phone's own positions
when they fit. Each part steps aside alone when the capture does not suit it. If a
step fails or fewer than 80% of the photos align, everything starts over with
COLMAP's own settings and full-size photos, which need about 6 GB of free
graphics memory. Scans with feature masks always use those. `camera_steps` in
`metadata/processing.json` names the way used and the reason.

Mask use is explicit through `mask_profile`. The iPhone requests
`scene_geometry`: COLMAP feature extraction sees each complete photo for stable
alignment, while reviewed masks constrain COLMAP fusion, OpenMVS
densification, and texture selection. For a pre-masked object or turntable
package, request `mask_profile=object_foreground` to constrain COLMAP features
as well. New authored masks pause the job at `awaiting_masks`; approval starts
foreground-only alignment and the job then pauses at `awaiting_scope` for the
3D region. Every processing report records the effective profile and each
stage that consumed masks.

The Scans gallery labels each package by its recorded capture mode: **Object**
or **Scene**, with **Unknown mode** when the local metadata is unavailable or
invalid. This label is independent of the reconstruction mask profile. Upload
uses foreground-only alignment for Object scans with a saved mask draft;
Scene scans and unmasked Object scans use full-image alignment. If the local
metadata is missing or unsafe, upload retains the alignment-safe scene profile.

The paintbrush beside a ZIP in the iPhone Scans tab opens the post-capture scene
mask editor. It supports multiple green Keep and red Erase areas on five
representative photos and safely rebuilds the ZIP. The backend propagates the
regions through the ordered frames, adds a conservative edge margin, checks
abrupt area/center changes, and publishes five red-exclusion/cyan-boundary
photo overlays. Inspect the evidence in the Jobs tab or with
`GET /scans/SCAN_ID/mask-review`, then record the decision with
`POST /scans/SCAN_ID/mask-review/approve` or
`POST /scans/SCAN_ID/mask-review/reject`. Only approval promotes the complete
proposal set into active reconstruction masks; the backend never silently
treats a draft as applied.

In the iPhone Jobs tab, open the paused job and choose **Review Masks**. Swipe
through all five samples, then approve the full set or reject it for correction.
After approval, use **Set Region** on the sparse point cloud and **Save &
Continue** as usual.

Store the first reviewed region as revision `1`; later edits must advance by
exactly one revision:

```bash
curl -X PUT "http://localhost:8000/scans/SCAN_ID/scope" \
  -H "Content-Type: application/json" \
  --data '{
    "schema_version":"1.0",
    "shape":"oriented_box",
    "coordinate_system":"colmap_reconstruction",
    "center":[0,0,0],
    "extents":[3,2,1],
    "orientation_xyzw":[0,0,0,1],
    "source":"user_sparse_preview",
    "revision":1
  }'
```

Read the current selection with `GET /scans/SCAN_ID/scope`. Conflicting or
skipped revisions return HTTP 409. Resume the saved checkpoint with
`POST /scans/SCAN_ID/resume`. The backend preserves the unscoped dense cloud,
uses the reviewed oriented box for OpenMVS cropping and meshing, and verifies
that both the scoped cloud and mesh lie inside the selected region.

For the dual-boot RTX 3070 PC, boot into CachyOS before reconstruction.
Keep active workspaces on the Linux filesystem rather than an NTFS/shared
Windows partition:

```bash
scripts/wsl/setup_gpu_reconstruction.sh --dry-run
scripts/wsl/setup_gpu_reconstruction.sh
python3 scripts/wsl/check_reconstruction_env.py
# After the pinned COLMAP/OpenMVS and neural environments are installed:
python3 scripts/wsl/check_reconstruction_env.py --strict
python3 scripts/reconstruct_gpu.py scan.zip --output-root ~/ScannerPlans/gpu-preview-001 --dry-run
python3 scripts/reconstruct_gpu.py scan.zip --output-root ~/ScannerOutputs/gpu-run-001
```

Dry runs also prepare a workspace. Keep their output separate from real runs;
the runner refuses to replace an existing scan directory. Use a new output-root
name for each repeat attempt, and keep prior results until you choose to remove
them yourself.

The native CachyOS/RTX 3070 toolchain has passed this install and visibility
gate and completed CUDA COLMAP on the frozen iPhone benchmark. Strict mode does
not execute a representative OpenMVS CUDA workload, so a passing check does not
prove that `DensifyPointCloud` will complete on a real scan.

The default workstation plan remains OpenMVS densification with automatic ROI.
For the explicit recovery path that meshes COLMAP's fused cloud instead, use:

```bash
python3 scripts/reconstruct_gpu.py scan.zip \
  --output-root ~/ScannerOutputs/fused-run-001 \
  --matcher sequential_matcher \
  --openmvs-point-cloud-source colmap_fused \
  --scope-mode unbounded
```

The backend, local runner, and GPU runner automatically handle mixed capture
resolutions: they decode images, extract features in one batch per resolution,
and share a camera within each batch. Image names, mask paths, and sequential
matching order remain unchanged. The GPU option retains the name
`--camera-sharing single`, but mixed inputs report the effective policy as
`per_resolution`. A dry run records replayable image lists without running
COLMAP. Real runs verify that every input reached the database before matching,
then record registration counts in `metadata/colmap_intake.json`; missing
registered views are flagged for review, not silently treated as full coverage.

Explicit `--camera-sharing per-folder` remains a legacy alternative that moves
copied images into dimension subfolders. Only this path rejects capture masks
and `--use-masks`, because mask-path remapping is not implemented. Its derived
workspace retains original paths in capture metadata and is not an exportable
scan package. Neither mode modifies the original ZIP.

`InterfaceCOLMAP` imports COLMAP's `dense/fused.ply` as the view-aware
`dense/scene.ply`; this option skips `DensifyPointCloud` and passes `scene.ply`
to `ReconstructMesh`. It intentionally fails closed if automatic ROI or masks
would be required.

The helper directory retains its historical `scripts/wsl/` name for
compatibility, but native CachyOS is now the primary target. The setup script
auto-detects CachyOS/Arch versus Ubuntu/Debian; see
[`docs/cachyos_setup.md`](cachyos_setup.md) before running it. When the PC
is booted into Windows, the future cloud worker is offline and jobs remain
safely queued until Linux starts again.

Strict mode checks the complete paired benchmark tool inventory: RTX visibility,
the CUDA toolkit and CUDA-capable PyTorch, CUDA-enabled COLMAP, the OpenMVS
command suite, Blender, Nerfstudio, Node.js 22 or newer, Codex, and
SplatTransform. It also requires the repository-local Nerfstudio/COLMAP
compatibility probe for the two renamed GPU flags. Open3D remains optional. It
is an installation/visibility gate, not an end-to-end reconstruction or
OpenMVS CUDA runtime test.

A July benchmark recovery manually reused the `InterfaceCOLMAP` cloud after an
OpenMVS densification failure and produced a textured OBJ with about 3.65
million vertices, 7.30 million faces, and two 8192-pixel texture atlases. That
proves the recovered mesh/texturing route, but an automated rerun, a reviewed
GLB, and the paired Gaussian output are still outstanding.

Check job status:

```bash
curl "http://localhost:8000/scans/<scan_id>"
```

Job responses include the lifecycle `stage`, a human-readable `message`, and
UTC `created_at`, `updated_at`, `started_at`, and `finished_at` timestamps.
Active reconstruction jobs move through `queued`, `validating`,
`reconstructing`, optional `meshing`, and `exporting` stages before finishing.
Job records are replaced atomically so a failed status update leaves the last
valid JSON record readable.

The local backend uses in-process background tasks and should run as one process
per scans directory. After a backend restart, unfinished records are marked
failed and partial workspaces are preserved under `scans/failed/` rather than
silently appearing active or attempting an unsafe automatic resume. If a valid
workspace had already reached `scans/completed/`, its terminal record and
download path are restored. Uploaded ZIP files also remain available for
inspection.

List recent jobs:

```bash
curl "http://localhost:8000/scans?limit=20"
```

List the currently downloadable single-file outputs for a job:

```bash
curl "http://localhost:8000/scans/<scan_id>/artifacts"
```

Each artifact has a stable result name, package-relative path, filename, byte
count, and media type. Download the returned relative path through
`/scans/<scan_id>/files/<relative_path>`. The backend resolves both persisted
output declarations and requested paths inside its completed/failed scan roots,
rejects traversal, symlinks, and multi-link files, serves only
manifest-published outputs, and never exposes raw server paths as download
instructions. File responses stream from the already-authorized no-follow file
descriptor rather than reopening a validated pathname.

`colmap_output` in a Scene scan's outputs is COLMAP's `fused.ply` when that was
made and otherwise OpenMVS's `scene_dense.ply`. The list shows a shared cloud
once, as `openmvs_dense_point_cloud`.

`openmvs_dense_point_cloud` lists `scene_dense_preview.ply`, a sample of at most
120,000 points that the iPhone app can open. For the full cloud, request
`scene_dense.ply` in the same folder.

Interrupted downloads can resume. File responses carry `Content-Length` and an
`ETag` that changes whenever the file is replaced or rewritten, and a single
`Range` is answered with `206`. Send the first response's `ETag` back as
`If-Range`, as browsers do, so a file that changed in between restarts from the
beginning. `curl -C -` alone does not send it; for a file that may have changed
use `curl -C - -H 'If-Range: "<etag>"' ...`.

For a textured backend result, download `textured_bundle` (`textured_mesh.zip`)
instead of sharing the OBJ alone. The ZIP contains the OBJ, its referenced MTL
and texture images, and available `texture_quality.json` evidence. It preserves
relative material paths and excludes unrelated files. The manifest also exposes
available texture-quality and COLMAP-intake reports separately. Packaging is not
a Blender conversion or visual approval; the desktop `.blend` step is separate.

## Local Scripts

Inspect an extracted scan:

```bash
python3 scripts/inspect_scan.py path/to/scan_dir
```

Validate and optionally run reconstruction:

```bash
python3 scripts/reconstruct_local.py scan.zip --work-dir ~/ScannerOutputs/local-sparse-001 --run-colmap
```

Reconstruction requires `--work-dir` so results survive script exit. Choose a
new directory and do not create it beforehand: preparation claims it
exclusively and will not replace existing work. Validation without reconstruction
can omit `--work-dir` and use temporary storage.

Validation writes `metadata/scan_report.json` with capture-quality diagnostics.
It also validates the typed frame/session/video metadata contract, exact flat
image/video references, unique frame and video identities, increasing frame
timestamps, optional session file counts, and video metadata values before
reconstruction starts. Package root discovery ignores symbolic links;
package-owned metadata and capture directories are flat, and none of their
entries can redirect through symbolic links. Supported-file counts stay
consistent across validation, manifests, and planners. Older packages that
contain video files but predate
`video.json` remain readable and receive a visible `video_metadata_missing`
integrity warning.
After COLMAP/OpenMVS stages run, the same report is refreshed with any sparse or
dense output counts that can be detected.
Local COLMAP smoke tests default to `sequential_matcher`, which is much faster
for ordered iPhone scans. Use exhaustive matching only when you want a slower
quality check:

```bash
python3 scripts/reconstruct_local.py scan.zip --work-dir ~/ScannerOutputs/local-exhaustive-001 --run-colmap --matcher exhaustive_matcher
```

On macOS/Homebrew, COLMAP can run sparse reconstruction without CUDA. Dense
stereo may require a CUDA-capable build and GPU. Use `--dense` only when that
toolchain is available:

```bash
python3 scripts/reconstruct_local.py scan.zip --work-dir ~/ScannerOutputs/local-dense-001 --run-colmap --dense
```

For object scans, inspect the crop metadata and get the manual crop command:

```bash
python3 scripts/plan_object_crop.py scan.zip
python3 scripts/crop_point_cloud.py input.ply object_cropped.ply --center X Y Z --radius 1.5
```

## Tests

```bash
python3 -m unittest discover -s tests
```
