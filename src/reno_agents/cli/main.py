"""Entry point for ``reno``. A placeholder until Task 7A builds the commands."""

import sys
from collections.abc import Sequence


def main(argv: Sequence[str] | None = None) -> int:
    """Print that the CLI isn't built yet and exit with code 1."""
    del argv
    print("reno: not built yet (phase 3 Task 7A adds the agent-first CLI)", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
