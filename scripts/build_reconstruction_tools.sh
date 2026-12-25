#!/usr/bin/env bash
# Build the pinned COLMAP and OpenMVS against the libraries installed now.
#
#   scripts/build_reconstruction_tools.sh              build both beside the current install
#   scripts/build_reconstruction_tools.sh --only NAME  build only "colmap" or "openmvs"
#   scripts/build_reconstruction_tools.sh --link       also switch ~/.local/bin to the new build
#
# Needed after a system upgrade replaces OpenCV, OpenImageIO or libjxl: the old
# commands then stop with "cannot open shared object file". Each build gets its own
# dated folder, so the previous one stays available. --link switches only when every
# new command finds its libraries. SCANNER_TOOLCHAINS and SCANNER_BUILD_JOBS override the
# toolchain folder and the number of compile jobs.
set -euo pipefail

usage() {
  sed -n '2,13s/^# \{0,1\}//p' "${BASH_SOURCE[0]}"
}

link=false
only=
while (($#)); do
  case "$1" in
    --link) link=true ;;
    --only) only="${2:-}"; shift || true ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift || true
done
if [[ -n "$only" && "$only" != colmap && "$only" != openmvs ]]; then
  echo "--only takes colmap or openmvs" >&2
  exit 2
fi

patches="$(cd "$(dirname "${BASH_SOURCE[0]}")/toolchain" && pwd)"
toolchains="${SCANNER_TOOLCHAINS:-$HOME/ScannerToolchains}"
install="$toolchains/install"
build="${XDG_CACHE_HOME:-$HOME/.cache}/scanner-toolchain-build"
# Leave room for a desktop session; each compile job can need 2 GB of memory.
jobs="${SCANNER_BUILD_JOBS:-$((($(nproc) + 1) * 5 / 8))}"
stamp="$(date +%Y-%m-%d)"

# fetch NAME REVISION URL: a clean checkout, from the local source when there is one.
fetch() {
  local source="$toolchains/src/$1"
  rm -rf "${build:?}/$1"
  if [[ -d "$source/.git" ]]; then
    git clone --quiet --no-checkout "$source" "$build/$1"
  else
    git clone --quiet --no-checkout "$3" "$build/$1"
  fi
  git -C "$build/$1" -c advice.detachedHead=false checkout --quiet "$2"
}

# finish NAME COMMAND...: compile, install and check that every command finds its libraries.
finish() {
  local name="$1" bin
  shift
  nice cmake --build "$build/$name/build" --parallel "$jobs"
  cmake --install "$build/$name/build" > /dev/null
  for bin in "$@"; do
    if ldd "$install/$name-$stamp/$bin" | grep "not found"; then
      echo "$name: $bin is missing the libraries above" >&2
      exit 1
    fi
    built+=("$install/$name-$stamp/$bin")
  done
}

mkdir -p "$build"
built=()

if [[ "$only" != openmvs ]]; then
  fetch colmap-4.0.4 9c23f69 https://github.com/colmap/colmap.git
  cmake -S "$build/colmap-4.0.4" -B "$build/colmap-4.0.4/build" -G Ninja \
    -DCMAKE_BUILD_TYPE=Release -DCMAKE_CUDA_ARCHITECTURES=native \
    -DGUI_ENABLED=OFF -DONNX_ENABLED=OFF \
    -DMETIS_INCLUDE_DIRS="$install/metis-5.2.1/include" \
    -DMETIS_LIBRARIES="$install/metis-5.2.1/lib/libmetis.a" \
    -DGK_LIBRARIES="$install/GKlib/lib/libGKlib.a" \
    -DCMAKE_PREFIX_PATH="$install/metis-5.2.1;$install/GKlib" \
    -DCMAKE_INSTALL_PREFIX="$install/colmap-4.0.4-$stamp"
  finish colmap-4.0.4 bin/colmap
fi

if [[ "$only" != colmap ]]; then
  fetch openMVS-2.4.0 5811720 https://github.com/cdcseacave/openMVS.git
  git -C "$build/openMVS-2.4.0" apply "$patches"/openmvs-2.4.0-*.patch
  cmake -S "$build/openMVS-2.4.0" -B "$build/openMVS-2.4.0/build" -G Ninja \
    -DCMAKE_BUILD_TYPE=Release -DCMAKE_CUDA_ARCHITECTURES=native \
    -DOpenMVS_USE_CUDA=ON -DOpenMVS_USE_CERES=OFF -DOpenMVS_USE_PYTHON=OFF \
    -DOpenMVS_BUILD_VIEWER=OFF -DOpenMVS_ENABLE_TESTS=OFF \
    -DVCG_ROOT="$toolchains/src/vcglib-2025.07" \
    -DCMAKE_PREFIX_PATH="$install/nanoflann-1.9.0" \
    -DCMAKE_INSTALL_PREFIX="$install/openMVS-2.4.0-$stamp"
  finish openMVS-2.4.0 bin/OpenMVS/{InterfaceCOLMAP,DensifyPointCloud,ReconstructMesh,RefineMesh,TextureMesh}
fi

if $link; then
  mkdir -p "$HOME/.local/bin"
  ln -sfn -t "$HOME/.local/bin" "${built[@]}"
  echo "Switched ~/.local/bin to:"
else
  echo "Built, not in use yet. To switch: ln -sfn -t ~/.local/bin" "${built[@]}"
  echo "Commands:"
fi
printf '  %s\n' "${built[@]}"
