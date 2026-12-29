"""
A slow or small server gets less done per second than a laptop. Two optional
settings adjust every CP-SAT solve in one place:
  SOLVER_WORKERS     search threads (fewer uses less memory)
  SOLVER_TIME_SCALE  multiplies each time limit, e.g. 2
"""
import os

from ortools.sat.python import cp_model

import progress


def install():
    scale = float(os.getenv("SOLVER_TIME_SCALE") or 1)
    workers = int(os.getenv("SOLVER_WORKERS") or 0)
    original = cp_model.CpSolver.solve

    def solve(self, model, *args, **kwargs):
        progress.step("Arranging the timetable")
        if workers:
            self.parameters.num_workers = workers
        # A solver object can be reused: scale a limit only when it was newly set.
        limit = self.parameters.max_time_in_seconds
        if scale != 1 and not getattr(self, "fixed_limit", False) and limit != getattr(self, "_scaled_limit", None):
            self._scaled_limit = limit * scale
            self.parameters.max_time_in_seconds = self._scaled_limit
        return original(self, model, *args, **kwargs)

    cp_model.CpSolver.solve = solve
