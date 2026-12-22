"""Starts the `haven` command no matter which folder it is called from."""
import sys

sys.path.insert(0, "/opt/haven")

from haven.cli import main  # noqa: E402

sys.exit(main())
