
import sys
import unittest
from unittest.mock import MagicMock, patch

# Mock all google imports
sys.modules['google.oauth2'] = MagicMock()
sys.modules['google.auth'] = MagicMock()
sys.modules['google.auth.transport.requests'] = MagicMock()
sys.modules['google.cloud'] = MagicMock()
sys.modules['google.cloud.compute_v1'] = MagicMock()
sys.modules['google.cloud.storage'] = MagicMock()
sys.modules['google.cloud.dns'] = MagicMock()
sys.modules['google.api_core'] = MagicMock()
sys.modules['google.api_core.operations_v1'] = MagicMock()

# Mock vmtool dependencies
class MockEnvScript:
    def __init__(self, service_name, args):
        self.options = MagicMock()
        self.options.env = None
        self.options.role = None
        self.options.set = None
        self.args = args

    def init_argparse(self, parser=None):
        return MagicMock()

sys.modules['vmtool.scripting'] = MagicMock()
sys.modules['vmtool.scripting'].EnvScript = MockEnvScript
sys.modules['vmtool.scripting'].UsageError = Exception
sys.modules['vmtool.util'] = MagicMock()
sys.modules['vmtool.config'] = MagicMock()

# We need to setup vmtool.envconfig before importing vmtool.gcp
mock_envconfig = MagicMock()
sys.modules['vmtool.envconfig'] = mock_envconfig

from vmtool.gcp import VmTool

class TestGCPVmTool(unittest.TestCase):
    def setUp(self):
        # Create a mock config object
        self.mock_config = MagicMock()

        # Configure side_effect for get to handle specific keys
        def config_get(key, default=None):
            if key == 'gcp_project_id':
                return 'my-project'
            if key == 'gcp_zone':
                return 'us-central1-a'
            if key == 'image_name':
                return 'debian-11'
            if key == 'subnet_name':
                return 'default'
            if key == 'service_account_email':
                return 'default'
            if key == 'vm_type':
                return 'n1-standard-1'
            return 'mock-value'

        self.mock_config.get.side_effect = config_get
        self.mock_config.getint.return_value = 1
        self.mock_config.getlist.return_value = []
        self.mock_config.getdict.return_value = {}

        # Configure load_env_config to return our mock config
        mock_envconfig.load_env_config.return_value = self.mock_config
        mock_envconfig.find_gittop.return_value = '/tmp'

        with patch('os.path.isdir', return_value=True):
            with patch('os.environ.get', side_effect=lambda k, d=None: 'test-env' if k == 'VMTOOL_ENV_NAME' else d):
                self.vmtool = VmTool('vmtool', [])
                # Reload manually to trigger load_env_config
                self.vmtool.reload()

    def test_show_vms(self):
        mock_client = self.vmtool.get_compute_client()
        mock_instance = MagicMock()
        mock_instance.name = 'vm-1'
        mock_instance.status = 'RUNNING'
        mock_instance.labels = {'env': 'test-env'}
        mock_instance.machine_type = 'zones/us-central1-a/machineTypes/n1-standard-1'
        mock_client.list.return_value = [mock_instance]

        self.vmtool.cmd_show_vms()
        mock_client.list.assert_called()

    def test_create_vm(self):
        mock_client = self.vmtool.get_compute_client()
        mock_op = MagicMock()
        mock_op.name = 'op-123'
        mock_client.insert.return_value = mock_op

        self.vmtool.get_zone_operations_client = MagicMock()
        mock_zone_op_client = self.vmtool.get_zone_operations_client()
        mock_zone_op_client.wait.return_value = MagicMock(error=None)

        # Mock SSH key logic
        with patch.object(self.vmtool, 'get_ssh_pubkey', return_value='ssh-rsa AAA...'):
            self.vmtool.cmd_create()

        mock_client.insert.assert_called()
        # Verify project and zone are passed correctly
        call_args = mock_client.insert.call_args
        self.assertEqual(call_args.kwargs['project'], 'my-project')
        self.assertEqual(call_args.kwargs['zone'], 'us-central1-a')

        # Verify metadata
        instance_arg = call_args.kwargs['instance_resource']
        metadata_items = instance_arg.metadata.items

        # In the real code, items is a list of compute_v1.Items.
        # But in our mocked environment, it's a list of whatever we appended.
        # Since we are mocking everything, we need to inspect what was passed.
        # compute_v1.Items is a MagicMock class.

        ssh_keys_item = None
        for item in metadata_items:
            # Check if it's our mock object and has 'ssh-keys'
            if item.key == 'ssh-keys':
                ssh_keys_item = item
                break

        self.assertIsNotNone(ssh_keys_item)
        self.assertIn('ssh-rsa AAA...', ssh_keys_item.value)

    def test_terminate_vm(self):
        mock_client = self.vmtool.get_compute_client()
        mock_op = MagicMock()
        mock_op.name = 'op-123'
        mock_client.delete.return_value = mock_op

        self.vmtool.get_zone_operations_client = MagicMock()
        mock_zone_op_client = self.vmtool.get_zone_operations_client()
        mock_zone_op_client.wait.return_value = MagicMock(error=None)

        self.vmtool.cmd_terminate('vm-1')
        mock_client.delete.assert_called_with(project='my-project', zone='us-central1-a', instance='vm-1')

    def test_create_vpc(self):
        mock_net_client = self.vmtool.get_network_client()
        mock_subnet_client = self.vmtool.get_subnetwork_client()

        # Mock global/region operations
        with patch.object(self.vmtool, 'wait_for_global_operation'), \
             patch.object(self.vmtool, 'wait_for_region_operation'):

            self.vmtool.cmd_create_vpc('my-vpc', 'my-subnet', '10.0.0.0/24')

            mock_net_client.insert.assert_called()
            mock_subnet_client.insert.assert_called()

    def test_create_service_account(self):
        with patch('requests.post') as mock_post:
            mock_post.return_value.status_code = 200
            mock_post.return_value.json.return_value = {}

            # Mock credentials
            mock_creds = MagicMock()
            mock_creds.valid = True
            mock_creds.token = 'token'
            with patch.object(self.vmtool, 'get_credentials', return_value=mock_creds):
                self.vmtool.cmd_create_service_account('my-sa')

            mock_post.assert_called()

if __name__ == '__main__':
    unittest.main()
