"""Compatibility entry point. Always execute the packaged controller."""
import importlib.util
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "plugins/pirten-handoff/skills/pirten-handoff/scripts/mission.py"
_spec = importlib.util.spec_from_file_location("pirten_mission", SOURCE)
_controller = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_controller)


def __getattr__(name):
    return getattr(_controller, name)


if __name__ == "__main__":
    raise SystemExit(_controller.main())
