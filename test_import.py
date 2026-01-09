
import sys
import os
from unittest.mock import MagicMock

# Mock google libraries before importing gcp
sys.modules['google.oauth2'] = MagicMock()
sys.modules['google.auth'] = MagicMock()
sys.modules['google.cloud'] = MagicMock()
sys.modules['google.cloud.compute_v1'] = MagicMock()
sys.modules['google.cloud.storage'] = MagicMock()
sys.modules['google.cloud.dns'] = MagicMock()

# Mock vmtool dependencies
sys.modules['vmtool.util'] = MagicMock()
sys.modules['vmtool.envconfig'] = MagicMock()

# Now import
try:
    from vmtool.gcp import VmTool
    print("Import successful")
except ImportError as e:
    print(f"Import failed: {e}")
    sys.exit(1)
