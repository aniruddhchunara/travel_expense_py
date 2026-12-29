import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Ensure working directory is repo root so relative template/static paths resolve on Vercel
os.chdir(ROOT)

from app.main import app  # noqa: E402, F401
