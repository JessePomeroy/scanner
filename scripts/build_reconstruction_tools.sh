#!/usr/bin/env bash
# Build the pinned COLMAP and OpenMVS against the libraries installed now.
#
#   scripts/build_reconstruction_tools.sh              build both beside the current install
#   scripts/build_reconstruction_tools.sh --only NAME  build only "colmap" or "openmvs"
#   scripts/build_reconstruction_tools.sh --link       also switch ~/.local/bin to the new build
#   scripts/build_reconstruction_tools.sh --back       undo the last switch
#
# Needed after a system upgrade replaces OpenCV, OpenImageIO or libjxl: the old
# commands then stop with "cannot open shared object file". Each build gets its own
# new dated folder, so a build in use is never overwritten. --link and --back switch only
# when every command starts. SCANNER_TOOLCHAINS and SCANNER_BUILD_JOBS override the
# toolchain folder and the number of compile jobs.
set -euo pipefail
# The backend runs without this, so build and check the commands without it too.
unset LD_LIBRARY_PATH

usage() {
  sed -n '2,14s/^# \{0,1\}//p' "${BASH_SOURCE[0]}"
}

link=false
back=false
only=
while (($#)); do
  case "$1" in
    --link) link=true ;;
    --back) back=true ;;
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
bin="$HOME/.local/bin"
previous="$install/previous-commands"

# new_folder NAME: a dated install folder that does not exist yet.
new_folder() {
  local folder="$install/$1-$(date +%Y-%m-%d)" number=2
  local free="$folder"
  while [[ -e "$free" ]]; do
    free="$folder-$((number++))"
  done
  echo "$free"
}

# check COMMAND: every library is found and the command gets far enough to print its version.
check() {
  local version output
  if ldd "$1" | grep "not found"; then
    echo "$1 is missing the libraries above" >&2
    exit 1
  fi
  [[ "$1" == */colmap ]] && version="COLMAP 4.0.4" || version="v2.4.0"
  # The OpenMVS commands leave a log wherever they run and end with 1 after their help.
  mkdir -p "$build/check"
  output="$(cd "$build/check" && "$1" -h 2>&1)" || true
  rm -rf "${build:?}/check"
  if [[ "$output" != *"$version"* ]]; then
    printf '%s did not start:\n%s\n' "$1" "$output" >&2
    exit 1
  fi
}

# switch COMMAND...: point ~/.local/bin at these commands and remember the ones they replace.
switch() {
  local command place replaced=()
  mkdir -p "$bin"
  for command in "$@"; do
    check "$command"
    place="$bin/${command##*/}"
    if [[ -L "$place" ]]; then
      replaced+=("$(readlink "$place")")
    elif [[ -e "$place" ]]; then
      echo "$place is a file, not a link; move it away first" >&2
      exit 1
    fi
  done
  if ((${#replaced[@]})); then
    printf '%s\n' "${replaced[@]}" > "$previous"
  fi
  ln -sfn -t "$bin" "$@"
  echo "Switched ~/.local/bin to:"
  printf '  %s\n' "$@"
}

if $back; then
  if [[ ! -s "$previous" ]]; then
    echo "No earlier switch to undo" >&2
    exit 1
  fi
  mapfile -t earlier < "$previous"
  switch "${earlier[@]}"
  exit
fi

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

# finish NAME FOLDER COMMAND...: compile, install and check every command.
finish() {
  local name="$1" folder="$2" command
  shift 2
  nice cmake --build "$build/$name/build" --parallel "$jobs"
  cmake --install "$build/$name/build" > /dev/null
  for command in "$@"; do
    check "$folder/$command"
    built+=("$folder/$command")
  done
}

mkdir -p "$build"
built=()

if [[ "$only" != openmvs ]]; then
  folder="$(new_folder colmap-4.0.4)"
  fetch colmap-4.0.4 9c23f69 https://github.com/colmap/colmap.git
  cmake -S "$build/colmap-4.0.4" -B "$build/colmap-4.0.4/build" -G Ninja \
    -DCMAKE_BUILD_TYPE=Release -DCMAKE_CUDA_ARCHITECTURES=native \
    -DGUI_ENABLED=OFF -DONNX_ENABLED=OFF \
    -DMETIS_INCLUDE_DIRS="$install/metis-5.2.1/include" \
    -DMETIS_LIBRARIES="$install/metis-5.2.1/lib/libmetis.a" \
    -DGK_LIBRARIES="$install/GKlib/lib/libGKlib.a" \
    -DCMAKE_PREFIX_PATH="$install/metis-5.2.1;$install/GKlib" \
    -DCMAKE_INSTALL_PREFIX="$folder"
  finish colmap-4.0.4 "$folder" bin/colmap
fi

if [[ "$only" != colmap ]]; then
  folder="$(new_folder openMVS-2.4.0)"
  fetch openMVS-2.4.0 5811720 https://github.com/cdcseacave/openMVS.git
  git -C "$build/openMVS-2.4.0" apply "$patches"/openmvs-2.4.0-*.patch
  cmake -S "$build/openMVS-2.4.0" -B "$build/openMVS-2.4.0/build" -G Ninja \
    -DCMAKE_BUILD_TYPE=Release -DCMAKE_CUDA_ARCHITECTURES=native \
    -DOpenMVS_USE_CUDA=ON -DOpenMVS_USE_CERES=OFF -DOpenMVS_USE_PYTHON=OFF \
    -DOpenMVS_BUILD_VIEWER=OFF -DOpenMVS_ENABLE_TESTS=OFF \
    -DVCG_ROOT="$toolchains/src/vcglib-2025.07" \
    -DCMAKE_PREFIX_PATH="$install/nanoflann-1.9.0" \
    -DCMAKE_INSTALL_PREFIX="$folder"
  finish openMVS-2.4.0 "$folder" bin/OpenMVS/{InterfaceCOLMAP,DensifyPointCloud,ReconstructMesh,RefineMesh,TextureMesh}
fi

if $link; then
  switch "${built[@]}"
else
  echo "Built, not in use yet. To switch: ln -sfn -t ~/.local/bin" "${built[@]}"
fi
