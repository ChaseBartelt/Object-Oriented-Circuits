"""Build files that cannot be decoded ask for a rebuild instead of leaking a codec error."""
# verify_build is the gate before programming; no Quartus tool is started here.
from tempfile import TemporaryDirectory
import unittest

from circuitlab.tooling import fpga


SOURCE = "chip HYBRID01(SW0, LEDR0) { SW0 = input; LEDR0 = output; LEDR0 = SW0; }"


class DamagedBuildTest(unittest.TestCase):
    def test_undecodable_record_or_constraints_require_a_rebuild(self):
        for name in ("ooc-build.json", "HYBRID01.qsf", "HYBRID01.sdc"):
            with self.subTest(name=name), TemporaryDirectory() as directory:
                project = fpga.prepare_project(SOURCE, directory)
                path = project.directory / name
                path.write_bytes(path.read_bytes() + b"# caf\xe9\n")
                with self.assertRaisesRegex(fpga.FpgaError, "Cannot verify the Quartus build"):
                    fpga.verify_build(project)


if __name__ == "__main__":
    unittest.main()
