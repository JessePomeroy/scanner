"""scripts/build_reconstruction_tools.sh with a stand-in compiler: which commands end up in use."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/build_reconstruction_tools.sh"
OPENMVS = ("InterfaceCOLMAP", "DensifyPointCloud", "ReconstructMesh", "RefineMesh", "TextureMesh")

# Configure remembers the install folder; install writes commands that print $VERSIONS like the real ones.
CMAKE = """#!/bin/bash
for argument; do case "$argument" in -DCMAKE_INSTALL_PREFIX=*) prefix="${argument#*=}" ;; esac; done
case "$1" in
  -S) mkdir -p "$4"; echo "$prefix" > "$4/prefix" ;;
  --install)
    prefix="$(cat "$2/prefix")"
    case "$prefix" in
      */colmap*) commands="bin/colmap" ;;
      *) commands="bin/OpenMVS/InterfaceCOLMAP bin/OpenMVS/DensifyPointCloud bin/OpenMVS/ReconstructMesh bin/OpenMVS/RefineMesh bin/OpenMVS/TextureMesh" ;;
    esac
    for command in $commands; do
      mkdir -p "$prefix/$(dirname "$command")"
      printf '#!/bin/sh\\necho "%s"\\nexit 1\\n' "$VERSIONS" > "$prefix/$command"
      chmod +x "$prefix/$command"
    done ;;
esac
"""


class BuildReconstructionToolsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.install = self.home / "ScannerToolchains/install"
        self.install.mkdir(parents=True)
        fake = self.home / "fake"
        fake.mkdir()
        for name, text in {"cmake": CMAKE, "git": "#!/bin/sh\n", "ldd": "#!/bin/sh\n"}.items():
            (fake / name).write_text(text)
            (fake / name).chmod(0o755)
        self.path = f"{fake}:{os.environ['PATH']}"

    def run_script(self, *arguments, versions="COLMAP 4.0.4 v2.4.0"):
        return subprocess.run(["bash", str(SCRIPT), *arguments], capture_output=True, text=True, timeout=30,
                              env={"HOME": str(self.home), "PATH": self.path, "VERSIONS": versions})

    def in_use(self, name="colmap"):
        return (self.home / ".local/bin" / name).readlink()

    def test_builds_without_touching_the_commands_in_use(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.home / ".local/bin").exists())

    def test_a_second_build_on_the_same_day_leaves_the_first_alone(self):
        self.assertEqual(self.run_script("--link").returncode, 0)
        first = self.in_use()
        before = first.stat().st_ino
        self.assertEqual(self.run_script("--link").returncode, 0)
        self.assertEqual(self.in_use().parents[1], Path(f"{first.parents[1]}-2"))
        self.assertEqual(first.stat().st_ino, before)

    def test_back_returns_to_the_replaced_commands_and_forward_again(self):
        self.run_script("--link")
        first = [self.in_use(name) for name in ("colmap", *OPENMVS)]
        self.run_script("--link")
        second = [self.in_use(name) for name in ("colmap", *OPENMVS)]
        self.assertFalse(set(first) & set(second))
        self.assertEqual(self.run_script("--back").returncode, 0)
        self.assertEqual([self.in_use(name) for name in ("colmap", *OPENMVS)], first)
        self.assertEqual(self.run_script("--back").returncode, 0)
        self.assertEqual([self.in_use(name) for name in ("colmap", *OPENMVS)], second)

    def test_a_command_that_does_not_start_is_never_switched_to(self):
        self.run_script("--link")
        first = self.in_use()
        result = self.run_script("--link", versions="error while loading shared libraries")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("did not start", result.stderr)
        self.assertEqual(self.in_use(), first)

    def test_back_refuses_commands_a_system_upgrade_has_broken(self):
        self.run_script("--link")
        first = self.in_use()
        self.run_script("--link")
        second = self.in_use()
        first.write_text("#!/bin/sh\necho cannot open shared object file\n")
        self.assertNotEqual(self.run_script("--back").returncode, 0)
        self.assertEqual(self.in_use(), second)

    def test_back_without_an_earlier_switch(self):
        result = self.run_script("--back")
        self.assertEqual((result.returncode, result.stderr), (1, "No earlier switch to undo\n"))

    def test_a_command_installed_by_hand_is_not_replaced(self):
        mine = self.home / ".local/bin/colmap"
        mine.parent.mkdir(parents=True)
        mine.write_text("mine")
        self.assertNotEqual(self.run_script("--link").returncode, 0)
        self.assertEqual(mine.read_text(), "mine")


if __name__ == "__main__":
    unittest.main()
