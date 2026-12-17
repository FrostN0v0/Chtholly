"""Exact standalone browser distribution shared by the installer and renderer."""

from pathlib import Path

VERSION = "12.4.0"
ARCHIVE_URL = f"https://registry.npmjs.org/mermaid/-/mermaid-{VERSION}.tgz"
ARCHIVE_SHA512 = "j2gvsGUFeS/53WdYLl9H5G2YtMZX9G/PlCvV3E5Pf4j5XSnK19DwazU6wki7OTcKeYKed7+qujRDLhy8NV2zBg=="
MERMAID_DIST = Path(__file__).resolve().parents[1] / ".chtholly" / "cache" / "mermaid" / VERSION
MERMAID_ENTRY = "mermaid.esm.min.mjs"
