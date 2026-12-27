"""What ssh starts as its ProxyCommand (`krater_cli.shell`). It is run by its path, so that Python looks for modules in
this folder and not in the member's current one, as `python -m` would."""

import sys

from krater_cli.shell import proxy

sys.exit(proxy())
