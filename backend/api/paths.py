"""
Virtual paths (``A:/folder/sub``): one spelling for the whole API.

The Windows worker can answer with mixed separators (``A:/X/Y\\Z``), and
``os.path.basename`` on Linux does not split on a backslash. Paths are
therefore normalised once, in ``api/schemas.py``, on their way in and out.
"""

import re
from typing import Annotated

from pydantic import AfterValidator


def normalize_virtual_path(path: str) -> str:
    """
    ``a:\\X//Y/`` -> ``A:/X/Y``; a root is ``A:``.

    Same rules as ``normalizePath`` in ``frontend/js/utils.js``, except that a
    path without a drive letter does not get one.
    """
    path = re.sub(r"[\\/]+", "/", path)
    if path != "/":
        path = path.rstrip("/")
    if re.match(r"[A-Za-z]:", path):
        path = path[0].upper() + path[1:]
    return path


def folder_name(path: str) -> str:
    """The last segment of a virtual path. For a root that is ``A:``, never empty."""
    return normalize_virtual_path(path).rsplit("/", 1)[-1]


# A schema field holding an A:/B: path. Not for real Windows paths.
VirtualPath = Annotated[str, AfterValidator(normalize_virtual_path)]
