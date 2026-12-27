"""Manual runtime (last resort)."""

from .base import *
from .base import ServiceSpec

# ---- manual (Windows / last resort) --------------------------------------

class ManualRuntime:
    """No persistent supervisor available — user runs `atlas start` fg."""

    def __init__(self, spec: ServiceSpec | None = None) -> None:
        self.spec = spec
        self.info = RuntimeInfo(
            mode="manual",
            label="manual (foreground)",
            session=spec.name if spec else "atlas-proxy",
            pid=None,
        )

    def start(self) -> tuple[bool, str]:
        hint = (self.spec.manual_hint if self.spec and self.spec.manual_hint else
                "Run the proxy manually:  cd <repo> && .venv/bin/python -m proxy.main"
                if not self.spec else
                f"Run it manually:  cd {self.spec.cwd} && {' '.join(self.spec.argv)}")
        return False, f"No persistent supervisor available on this system.\n{hint}"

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


