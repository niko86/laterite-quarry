"""``python -m laterite_quarry`` runs the same CLI as ``quarry``."""

import sys

from .cli import main

sys.exit(main())
