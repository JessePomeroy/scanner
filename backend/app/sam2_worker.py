"""Private SAM2 subprocess entry point; no request-selected model or network downloads."""

from __future__ import annotations

import argparse
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
import hashlib
from importlib.metadata import distribution
import io
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np
from PIL import Image

from app.mask_authoring import load_mask_authoring_plan
from app.mask_processor import photo_worker_count
from app.sam2_generator import (
    SAM2_CHECKPOINT_SHA256, SAM2_MODEL_CONFIG, SAM2_SOURCE_COMMIT,
    validate_sam2_inputs, verify_checkpoint,
)
from app.scan_metadata import FrameMetadata, load_scan_metadata


SAM2_IMAGE_SIZE = 1024
MASK_WRITER_THREADS = 2
MASKS_IN_FLIGHT = 16
PreparedPhoto = tuple[str, tuple[int, int, int, int], np.ndarray]


def prepare_photo(source: Path, frame: FrameMetadata, canvas: tuple[int, int]) -> PreparedPhoto:
    """Return a photo's SHA256, its letterbox placement and its SAM2 input pixels."""
    with source.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    with Image.open(source) as image:
        if image.size != frame.resolution:
            raise ValueError("Capture image does not match its declared dimensions")
        width, height = image.size
        factor = min(canvas[0]/width, canvas[1]/height)
        resized = max(1, round(width*factor)), max(1, round(height*factor))
        left, top = (canvas[0]-resized[0])//2, (canvas[1]-resized[1])//2
        proxy = Image.new("RGB", canvas)
        proxy.paste(image.convert("RGB").resize(resized, Image.Resampling.LANCZOS), (left,top))
    # SAM2 normally reads JPEG files. Keep that round trip so masks do not change.
    buffer = io.BytesIO()
    proxy.save(buffer, format="JPEG", quality=95, subsampling=0)
    with Image.open(buffer) as decoded:
        pixels = np.array(decoded.convert("RGB").resize((SAM2_IMAGE_SIZE, SAM2_IMAGE_SIZE)))
    return digest, (left, top, *resized), pixels


def tracking_order(count: int, seed: int) -> list[int]:
    """Photos in the order SAM2 asks for them: the first one, then on and back from the boxed one."""
    return list(dict.fromkeys((0, *range(seed, count), *reversed(range(seed)))))


def prepared_photo(preparing: dict[int, Future[PreparedPhoto]], index: int) -> PreparedPhoto:
    """Wait for one photo. If it is bad, raise the error of the first bad photo in capture order."""
    try:
        return preparing[index].result()
    except Exception:
        for earlier in range(index):
            preparing[earlier].result()
        raise


def write_mask(output: Path, mask: np.ndarray) -> None:
    with output.open("xb") as file:
        Image.fromarray(mask).save(file, format="PNG")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scan-root", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--mask-dir", type=Path, required=True)
    parser.add_argument("--checkpoint", type=Path, required=True)
    args = parser.parse_args()
    # Masks have their own threads, so they never wait behind photos still being prepared.
    with ThreadPoolExecutor(photo_worker_count()) as pool, ThreadPoolExecutor(MASK_WRITER_THREADS) as writer:
        try:
            generate_masks(args, pool, writer)
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            raise


def generate_masks(args: argparse.Namespace, pool: ThreadPoolExecutor, writer: ThreadPoolExecutor) -> None:
    metadata = load_scan_metadata(args.scan_root / "metadata")
    plan = load_mask_authoring_plan(args.scan_root / "metadata", metadata.frames)
    if plan is None:
        raise ValueError("SAM2 requires an explicit one-box selection")
    seed, box = validate_sam2_inputs(args.scan_root, plan, metadata.frames)
    if any(args.mask_dir.iterdir()):
        raise ValueError("SAM2 mask output must be an empty private directory")
    started = time.perf_counter()
    first_width, first_height = metadata.frames[0].resolution
    scale = 1024 / max(first_width, first_height)
    canvas = max(1, round(first_width*scale)), max(1, round(first_height*scale))
    # The model file is checked, and photos are prepared, while torch loads.
    checking = pool.submit(verify_checkpoint, args.checkpoint)
    preparing: dict[int, Future[PreparedPhoto]] = {}
    for index in tracking_order(len(metadata.frames), seed):
        frame = metadata.frames[index]
        preparing[index] = pool.submit(prepare_photo, args.scan_root / frame.image, frame, canvas)
    # Heavy dependencies live only in this short-lived process and are unloaded before COLMAP/OpenMVS.
    import torch
    import torch.nn.functional as functional
    from sam2 import sam2_video_predictor
    from sam2.build_sam import build_sam2_video_predictor
    install = json.loads(distribution("SAM-2").read_text("direct_url.json") or "{}")
    if install.get("vcs_info", {}).get("commit_id") != SAM2_SOURCE_COMMIT:
        raise RuntimeError("SAM2 installation is not the pinned source revision")
    if torch.__version__ != "2.7.1+cu126":
        raise RuntimeError("SAM2 worker requires the pinned PyTorch 2.7.1+cu126 runtime")
    if not torch.cuda.is_available():
        raise RuntimeError("SAM2 object processing requires an available NVIDIA CUDA GPU")
    torch.set_num_threads(4)
    checking.result()
    precision = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
    outputs: set[int] = set()
    writes: deque[Future[None]] = deque()
    with torch.inference_mode(), torch.autocast("cuda", dtype=precision):
        predictor = build_sam2_video_predictor(SAM2_MODEL_CONFIG, str(args.checkpoint), device="cuda")
        predictor.fill_hole_area = 0
        if predictor.image_size != SAM2_IMAGE_SIZE:
            raise RuntimeError("SAM2 model input size is not the pinned size")

        mean = torch.tensor((0.485, 0.456, 0.406), device="cuda")[:, None, None]
        std = torch.tensor((0.229, 0.224, 0.225), device="cuda")[:, None, None]

        class PreparedFrames:
            """Same normalized pixels SAM2's own JPEG loader gives, one frame at a time.

            Tracking starts while later photos are still being prepared.
            """

            def __len__(self) -> int:
                return len(preparing)

            def __getitem__(self, index: int) -> torch.Tensor:
                pixels = torch.from_numpy(prepared_photo(preparing, index)[2]).to("cuda").permute(2, 0, 1)
                return ((pixels.double() / 255.0).float() - mean) / std

        # The pinned SAM2 source has no public way to pass frames already in memory.
        sam2_video_predictor.load_video_frames = lambda **_: (PreparedFrames(), canvas[1], canvas[0])
        state = predictor.init_state("", offload_video_to_cpu=True, offload_state_to_cpu=True)
        if (state["video_width"], state["video_height"]) != canvas or state["num_frames"] != len(metadata.frames):
            raise RuntimeError("SAM2 loaded inconsistent proxy geometry")
        _, (left, top, width, height), _ = prepared_photo(preparing, seed)
        coordinates = np.array([left+box[0]*width, top+box[1]*height,
                                left+box[2]*width, top+box[3]*height], dtype=np.float32)
        predictor.add_new_points_or_box(state, frame_idx=seed, obj_id=1, box=coordinates)
        torch.cuda.reset_peak_memory_stats()
        for reverse in ((False,True) if seed else (False,)):
            for index, object_ids, logits in predictor.propagate_in_video(state, start_frame_idx=seed, reverse=reverse):
                if index in outputs:
                    continue
                if object_ids != [1] or not 0 <= index < len(metadata.frames):
                    raise RuntimeError("SAM2 returned an unexpected object or frame")
                if tuple(logits.shape) != (1,1,canvas[1],canvas[0]) or not torch.isfinite(logits).all():
                    raise RuntimeError("SAM2 returned invalid mask logits")
                frame = metadata.frames[index]
                _, (left, top, width, height), _ = prepared_photo(preparing, index)
                cropped = logits[:, :, top:top+height, left:left+width].float()
                mask = functional.interpolate(cropped, size=(frame.resolution[1],frame.resolution[0]),
                                              mode="bilinear", align_corners=False)[0,0] > 0
                output = args.mask_dir / (Path(frame.image).name + ".png")
                writes.append(writer.submit(write_mask, output, mask.cpu().numpy().astype(np.uint8)*255))
                # Bound the full-size masks held in memory, and notice a failed write early.
                if len(writes) > MASKS_IN_FLIGHT:
                    writes.popleft().result()
                outputs.add(index)
                if len(outputs) % 25 == 0 or len(outputs) == len(metadata.frames):
                    print(f"SAM2 generated {len(outputs)}/{len(metadata.frames)} masks", flush=True)
        torch.cuda.synchronize()
    for write in writes:
        write.result()
    if outputs != set(range(len(metadata.frames))):
        raise RuntimeError("SAM2 did not cover the full capture in both directions")
    photos = [prepared_photo(preparing, index) for index in range(len(metadata.frames))]
    result = {
        "model":"SAM 2.1 Small", "source_commit":SAM2_SOURCE_COMMIT,
        "checkpoint_sha256":SAM2_CHECKPOINT_SHA256, "torch_version":torch.__version__,
        "frame_ids":[frame.id for frame in metadata.frames], "seed_frame_id":metadata.frames[seed].id,
        "proxy_canvas":canvas, "proxy_transforms":[transform for _, transform, _ in photos],
        "source_image_sha256":[digest for digest, _, _ in photos],
        "mask_export":"Remove proxy letterbox, resize logits to original dimensions, then threshold at zero. No EXIF rotation or source-image edits.",
        "elapsed_seconds":time.perf_counter()-started,
        "peak_torch_allocated_bytes":torch.cuda.max_memory_allocated(),
        "optional_cuda_cleanup":False,
    }
    with (args.work_dir / "result.json").open("x", encoding="utf-8") as file:
        json.dump(result, file, indent=2, allow_nan=False)


if __name__ == "__main__":
    main()
    # Every result is written and closed. Python and CUDA cleanup would only keep the
    # job waiting; the system frees the GPU memory when the process ends.
    sys.stdout.flush()
    os._exit(0)
