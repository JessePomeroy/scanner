#!/usr/bin/env bash
# Compile and run every portable Swift check for the iPhone code.
# Needs a Mac with Xcode's command-line tools; GitHub Actions runs it on each
# pull request that touches ios/. Every check runs even if an earlier one fails.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

app=ios/ScannerApp
out="${TMPDIR:-/tmp}/scanner-swift-verifiers"
mkdir -p "$out"
failed=()

# Each check runs as the simulator builds the code and as the phone does.
check() {
  local name="$1" level
  shift
  for level in -Onone -O; do
    echo "== $name $level"
    xcrun swiftc "$level" "$@" "scripts/$name.swift" -o "$out/$name" && "$out/$name" && continue
    failed+=("$name $level")
  done
}

# Code built without optimization runs many times slower, and Xcode's Run button installs
# the Debug configuration.
check_phone_build_is_optimized() {
  echo "== phone build is optimized"
  xcodebuild -project ios/ScannerApp.xcodeproj -scheme ScannerApp -sdk iphoneos \
    -configuration Debug -showBuildSettings 2>/dev/null \
    | grep -E '^ *SWIFT_OPTIMIZATION_LEVEL = -O$' && return
  failed+=("phone build is optimized")
}

check_phone_build_is_optimized
check verify_scan_zip_writer \
  $app/ScanMetadataModels.swift $app/MetadataWriter.swift $app/ScanPackageWriter.swift
check verify_capture_mask_mapper \
  $app/CaptureMaskRasterizer.swift $app/CaptureMaskCoordinateMapper.swift
check verify_mask_authoring_contract -warnings-as-errors -parse-as-library \
  $app/CaptureMaskRasterizer.swift
check verify_capture_mask_editor -parse-as-library \
  $app/CaptureMaskRasterizer.swift $app/CaptureMaskEditorView.swift
check verify_reconstruction_job_client \
  $app/ReconstructionJobClient.swift $app/ReconstructionJobStore.swift
check verify_scan_upload_client -warnings-as-errors \
  $app/ReconstructionJobClient.swift $app/ScanUploadClient.swift $app/ScanUploadStore.swift
check verify_reconstruction_artifact_client -warnings-as-errors \
  $app/ReconstructionJobClient.swift $app/ReconstructionArtifactClient.swift \
  $app/ReconstructionArtifactStore.swift
check verify_ply_point_cloud_loader -warnings-as-errors \
  $app/PLYPointCloudLoader.swift
check verify_reconstruction_scope_client -warnings-as-errors -parse-as-library \
  $app/ReconstructionJobClient.swift $app/ReconstructionScopeClient.swift
check verify_mask_review_client -warnings-as-errors -parse-as-library \
  $app/ReconstructionJobClient.swift $app/MaskReviewClient.swift
check verify_scene_coverage_tracker -warnings-as-errors -parse-as-library \
  $app/SceneCoverageTracker.swift
check verify_scene_coverage_markers -warnings-as-errors -parse-as-library \
  $app/SceneCoverageTracker.swift $app/SceneCoverageMarkers.swift
check verify_scan_gallery_metadata -warnings-as-errors -parse-as-library \
  $app/ScanMetadataModels.swift $app/ScanGalleryMetadata.swift

if ((${#failed[@]})); then
  printf 'Failed: %s\n' "${failed[@]}" >&2
  exit 1
fi
echo "All Swift checks passed."
