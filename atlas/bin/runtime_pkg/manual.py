"""Manual runtime (last resort)."""

from .base import *

# ---- manual (Windows / last resort) --------------------------------------

class ManualRuntime:
    """No persistent supervisor available — user runs `atlas start` fg."""

    def __init__(self) -> None:
        self.info = RuntimeInfo(
            mode="manual",
            label="manual (foreground)",
            session="atlas-proxy",
            pid=None,
        )

    def start(self) -> tuple[bool, str]:
        return False, (
            "No persistent supervisor available on this system.\n"
            "Run the proxy manually:  cd <repo> && .venv/bin/python -m proxy.main"
        )

    def stop(self) -> tuple[bool, str]:
        return False, "No persistent supervisor — manually Ctrl-C the running process."

    def status(self) -> tuple[bool, str]:
        return False, "manual mode — no supervisor tracks the process"

    def logs(self, follow: bool = True) -> int:
        print("No supervisor to read logs from. Start the proxy manually to see its output.", file=sys.stderr)
        return 1

    def cleanup(self) -> None:
        """Nothing to clean up — manual mode owns no process."""
        return None

    def env_summary(self) -> dict:
        return {"mode": "manual"}


