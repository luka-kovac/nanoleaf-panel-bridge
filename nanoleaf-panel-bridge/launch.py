"""Start the setup page before loading the bridge's controller configuration."""

import json
import os
from pathlib import Path

from onboarding import prepare


def main():
    options_file = Path(os.getenv("ADDON_OPTIONS_FILE", "/data/options.json"))
    supervisor = os.getenv("SUPERVISOR_TOKEN")
    setup = None
    if supervisor and options_file.exists():
        setup = prepare(json.loads(options_file.read_text()), supervisor, options_file.parent)

    # Import only after pairing has supplied the runtime options.
    import bridge

    bridge.main(setup)


if __name__ == "__main__":
    main()
