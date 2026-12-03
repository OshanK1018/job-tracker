import hashlib
from pathlib import Path

from job_tracker.constants import LOGIC_VERSION

ROOT = Path(__file__).resolve().parents[1]

# Update this hash in the same commit that bumps LOGIC_VERSION after a rules change.
# A stale version reuses cached classifications. See CONTRIBUTING.md.
_RULES_SHA256 = "b0b3e8439abac0c82702577a3b70954f408571a0d945cb94e9fa62c14b97afdb"


def test_rules_hash_reminds_you_to_bump_logic_version():
    digest = hashlib.sha256((ROOT / "job_tracker" / "rules.py").read_bytes()).hexdigest()
    assert digest == _RULES_SHA256, (
        "job_tracker/rules.py changed. Bump LOGIC_VERSION in job_tracker/constants.py "
        "and update _RULES_SHA256 in this test. See CONTRIBUTING.md."
    )
    assert LOGIC_VERSION
