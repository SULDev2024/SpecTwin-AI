# Portable synthetic reporting inputs

These JSON arrays are exact structured copies of actual offline Stage 9 synthetic executions
from run `f06e282210af4114bfe5a5cedf26fb8e`, case `corrected_executable_policy`.
They were exported read-only from that case's SQLite store during Stage 10.
They contain no live Gemini results and no genuine human approvals.

They allow the reporting demonstration/tests to run without a prior private SQLite database.
The matching correction, original/revised solver results and revalidation remain in the
versioned Stage 9 JSON artifacts. Reports clearly label this fixture as synthetic and historical.
