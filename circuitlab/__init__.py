"""Compile, simulate, and draw Electric Circuits programs."""
# Keep package import lightweight; compilation, solving, and GUI startup are explicit submodule
# operations.

import os

# Circuit matrices are small: a full OpenBLAS thread pool slows their solves and competes with the
# GUI and scope threads. Set this before any submodule loads numpy/scipy, but keep a user's own
# OPENBLAS_NUM_THREADS, GOTO_NUM_THREADS or OMP_NUM_THREADS (OpenBLAS reads all three).
if not any(name in os.environ for name in ("GOTO_NUM_THREADS", "OMP_NUM_THREADS")):
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
