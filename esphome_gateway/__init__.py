from pathlib import Path

# Written by the image build from the git tag; a source checkout has no such file
_VERSION_FILE = Path(__file__).with_name("VERSION")
__version__ = _VERSION_FILE.read_text().strip() if _VERSION_FILE.exists() else "dev"
