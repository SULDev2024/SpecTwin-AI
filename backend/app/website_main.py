"""Local website with explicit per-job live consent; no inference occurs on startup."""

from app.core.config import ROOT, Settings
from app.main import create_app

app = create_app(
    Settings(
        document_storage_root=ROOT / "data/final-validation/documents",
        intelligence_storage_root=ROOT / "data/website/intelligence",
        website_submission_discovery=True,
        website_live_enabled=True,
    )
)
