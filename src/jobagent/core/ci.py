"""Are we running in CI? GitHub Actions sets CI=true, and its logs are public."""

import os
import sys

CI_REFUSAL = "{prog} prints private details (job or CV data): run it locally, not in CI"


def in_ci() -> bool:
    return os.environ.get("CI", "").lower() == "true"


def refuse_in_ci(prog: str) -> bool:
    """For tools that print job or CV details: True (and a note on stderr) when running in CI."""
    if not in_ci():
        return False
    print(CI_REFUSAL.format(prog=prog), file=sys.stderr)
    return True
