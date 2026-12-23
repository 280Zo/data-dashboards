"""The platform suite runs as an install that names its sources (GitHub, HackerOne, the
reference catalogs), so it doesn't depend on what an empty ENABLED_SOURCES picks; P7 makes that
the demo. The demo source has its own tests, which load it directly; a test that needs other
sources sets ENABLED_SOURCES itself."""

import os

os.environ.setdefault("ENABLED_SOURCES", "github,hackerone,reference")
