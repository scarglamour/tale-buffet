"""Tale Buffet: story frontend core.

The core modules (model, tree, and later the prompt builder and thinking
parser) are pure Python with no web or API dependencies, so they can be reused
in the larger story engine.
"""

# The one version number: pyproject.toml reads it, the startup banner,
# `--version`, /api/ping and Settings › Data show it (docs/RELEASE.md §1).
__version__ = "1.0.0-rc1"
