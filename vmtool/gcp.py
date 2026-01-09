"""GCP backend for vmtool.
"""

import argparse
import logging
import os
import shlex
import socket
import stat
import subprocess
import sys
import time
import re

from google.oauth2 import service_account
import google.auth
from google.cloud import compute_v1
from google.cloud import storage
from google.cloud import dns
from google.api_core import operations_v1

from vmtool.config import Config, NoOptionError
from vmtool.envconfig import load_env_config, find_gittop
from vmtool.scripting import EnvScript, UsageError
from vmtool.util import printf, eprintf, time_printf, print_json, local_cmd, run_successfully
from vmtool.util import ssh_add_known_host, rsh_quote

class VmState:
    PRIMARY: str = 'primary'
    SECONDARY: str = 'secondary'

ROOT_DEV_NAMES = ('root', 'xvda', '/dev/sda1')

class VmTool(EnvScript):
    __doc__ = __doc__

    _compute_client = None
    _storage_client = None
    _dns_client = None
    _zone_operations_client = None
    _network_client = None
    _subnetwork_client = None

    role_name = None
    env_name = None     # name of current env
    full_role = None
    ssh_dir = None

    new_commit = None
    old_commit = None
    availability_zone = None

    project_id = None
    zone = None
    region = None

    log = logging.getLogger('vmtool')

    def startup(self):
        # logging.getLogger('googleapiclient').setLevel(logging.WARNING)
        pass

    def reload(self):
        """Reload config.
        """
        self.git_dir = find_gittop()

        # ~/.vmtool
        ssh_dir = os.path.expanduser('~/.vmtool')
        if not os.path.isdir(ssh_dir):
            os.mkdir(ssh_dir, stat.S_IRWXU)

        keys_dir = os.environ.get('VMTOOL_KEY_DIR',  os.path.join(self.git_dir, 'keys'))
        if not keys_dir or not os.path.isdir(keys_dir):
            raise UsageError('Set vmtool config dir: VMTOOL_KEY_DIR')

        env = os.environ.get('VMTOOL_ENV_NAME', '')
        if self.options.env:
            env = self.options.env
        if not env:
            raise UsageError('No envronment set: either set VMTOOL_ENV_NAME or give --env=ENV')

        env_name = env
        self.full_role = env
        if '.' in env:
            env_name, self.role_name = env.split('.')
        self.env_name = env_name
        if self.options.role:
            self.role_name = self.options.role
            self.full_role = '%s.%s' % (self.env_name, self.role_name)

        self.keys_dir = keys_dir
        self.ssh_dir = ssh_dir

        self.cf = load_env_config(self.full_role, {
            'FILE': self.conf_func_file,
            # 'KEY': self.conf_func_key,
        })

        # GCP specific config
        self.project_id = str(self.cf.get('gcp_project_id'))
        self.zone = str(self.cf.get('gcp_zone'))

        if isinstance(self.zone, str) and '-' in self.zone:
            self.region = '-'.join(self.zone.split('-')[:-1])
        else:
            self.region = 'unknown-region'

        self.ssh_known_hosts = os.path.join(self.ssh_dir, 'known_hosts')
        self.is_live = self.cf.getint('is_live', 0)

    def conf_func_file(self, arg, sect, kname):
        """Returns contents of file.
        """
        fn = os.path.join(self.keys_dir, arg)
        if not os.path.isfile(fn):
            raise UsageError('%s - FILE missing: %s' % (kname, arg))
        return open(fn, 'r').read().rstrip('\n')

    def init_argparse(self, parser=None):
        if parser is None:
            parser = argparse.ArgumentParser(prog='vmtool')
        p = super(VmTool, self).init_argparse(parser)
        p.add_argument("--env", help="Set environment name (default comes from VMTOOL_ENV_NAME)")
        p.add_argument("--role", help="Set role name (default: None)")
        p.add_argument("--host", help="Use host instead detecting")
        p.add_argument("--all", action="store_true", help="Make command work over all envs")
        p.add_argument("--ssh-key", help="Use different SSH key")
        p.add_argument("--tmux", action="store_true", help="Wrap session in tmux")
        return p

    def get_credentials(self):
        """Get GCP credentials."""
        # Check config for key file
        key_file = self.cf.get('gcp_service_account_file', '')
        if key_file:
            key_path = os.path.join(self.keys_dir, key_file)
            return service_account.Credentials.from_service_account_file(key_path)

        # Fallback to default credentials
        credentials, _ = google.auth.default()
        return credentials

    def get_compute_client(self):
        if self._compute_client is None:
            self._compute_client = compute_v1.InstancesClient(credentials=self.get_credentials())
        return self._compute_client

    def get_zone_operations_client(self):
        if self._zone_operations_client is None:
            self._zone_operations_client = compute_v1.ZoneOperationsClient(credentials=self.get_credentials())
        return self._zone_operations_client

    def get_network_client(self):
        if self._network_client is None:
            self._network_client = compute_v1.NetworksClient(credentials=self.get_credentials())
        return self._network_client

    def get_subnetwork_client(self):
        if self._subnetwork_client is None:
            self._subnetwork_client = compute_v1.SubnetworksClient(credentials=self.get_credentials())
        return self._subnetwork_client

    def wait_for_operation(self, operation):
        client = self.get_zone_operations_client()
        result = client.wait(operation=operation, zone=self.zone, project=self.project_id)
        if result.error:
            raise Exception(f"Error in operation: {result.error}")
        return result

    def wait_for_global_operation(self, operation):
        client = compute_v1.GlobalOperationsClient(credentials=self.get_credentials())
        result = client.wait(operation=operation, project=self.project_id)
        if result.error:
            raise Exception(f"Error in operation: {result.error}")
        return result

    def wait_for_region_operation(self, operation):
        client = compute_v1.RegionOperationsClient(credentials=self.get_credentials())
        result = client.wait(operation=operation, region=self.region, project=self.project_id)
        if result.error:
            raise Exception(f"Error in operation: {result.error}")
        return result

    def cmd_show_vms(self, *cmdargs):
        """Show VMs.

        Group: info
        """
        client = self.get_compute_client()
        request = compute_v1.ListInstancesRequest(
            project=self.project_id,
            zone=self.zone,
        )

        # Filter logic
        env_filter = self.env_name
        role_filter = self.role_name

        if self.options.env:
            env_filter = self.options.env
        if self.options.role:
            role_filter = self.options.role

        for instance in client.list(request=request):
            labels = instance.labels

            # Filter
            if not self.options.all:
                if labels.get('env') != env_filter:
                    continue
                if role_filter and labels.get('role') != role_filter:
                    continue

            self.print_vm(instance)

    def print_vm(self, vm):
        """Print VM details similar to AWS backend."""
        state = vm.status
        name = vm.name

        labels = vm.labels

        env = labels.get('env', '-')
        role = labels.get('role', '')

        internal_ip = ''
        external_ip = ''

        for nic in vm.network_interfaces:
            if not internal_ip:
                internal_ip = nic.network_i_p
            for ac in nic.access_configs:
                if ac.nat_i_p:
                    external_ip = ac.nat_i_p

        ip_info = f"ip={internal_ip}"
        if external_ip:
            ip_info += f" EIP={external_ip}"

        extra = f" Env={env}"
        if role:
            extra += f".{role}"

        # Machine type (extract from URL)
        machine_type = vm.machine_type.split('/')[-1]

        printf(f"{name} [{state}] {machine_type} {extra} {ip_info}")

    def get_disk_map(self):
        """Parse disk_map option.
        """
        disk_map = self.cf.getdict("disk_map", {})
        if not disk_map:
            disk_map = {"root": "size=12"}

        res_map = {}
        for dev in disk_map:
            val = disk_map[dev]
            local = {}
            for opt in val.split(":"):
                if "=" in opt:
                    k, v = opt.split("=", 1)
                    k = k.strip()
                    v = v.strip()
                else:
                    k = v = opt.strip()
                    if not k:
                        continue
                if k in ("size", "count"):
                    v = int(v)
                local[k] = v
            if "count" not in local:
                local["count"] = 1
            if "size" not in local:
                raise UsageError("Each element in disk_map needs size")
            res_map[dev] = local
        return res_map

    def get_ssh_pubkey(self):
        """Get SSH public key content."""
        key_file = self.cf.get('ssh_pubkey_file', '')
        if not key_file:
            priv_key = self.cf.get('ssh_privkey_file', 'id_rsa')
            key_file = priv_key + '.pub'

        key_path = os.path.join(self.ssh_dir, key_file)
        if not os.path.isfile(key_path):
             # Try key_dir
             key_path = os.path.join(self.keys_dir, key_file)

        if os.path.isfile(key_path):
            with open(key_path, 'r') as f:
                return f.read().strip()

        # If not found, try to generate from private key if it exists
        priv_key = self.cf.get('ssh_privkey_file', 'id_rsa')
        priv_path = os.path.join(self.ssh_dir, priv_key)
        if not os.path.isfile(priv_path):
             priv_path = os.path.join(self.keys_dir, priv_key)

        if os.path.isfile(priv_path):
             try:
                 output = subprocess.check_output(['ssh-keygen', '-y', '-f', priv_path], stderr=subprocess.DEVNULL)
                 return output.decode('utf-8').strip()
             except Exception:
                 pass

        return None

    def cmd_create(self):
        """Create instance.

        Group: vm
        """
        ids = self.vm_create_start()
        # self.vm_create_finish(ids) # SSH key setup etc
        return ids

    def vm_create_start(self):
        client = self.get_compute_client()

        vm_type = self.cf.get('vm_type') # e.g., n1-standard-1
        image_name = self.cf.get('image_name') # e.g., debian-11
        image_project = self.cf.get('image_project', 'debian-cloud') # Default to debian-cloud

        subnet_name = self.cf.get('subnet_name')
        network_tags = self.cf.getlist('network_tags') # replaces security groups

        service_account_email = self.cf.get('service_account_email', 'default')

        # Build instance name
        xname = f"vm-{self.env_name}"
        if self.role_name:
            xname += f"-{self.role_name}"

        # Append unique suffix
        import uuid
        xname += f"-{str(uuid.uuid4())[:6]}"

        # Prepare Disks
        disks = []
        disk_map = self.get_disk_map()

        # Source Image URL
        if not '/' in image_name:
             # Assume it's a family if not a full path
             # We need to resolve the image from family or name
             image_client = compute_v1.ImagesClient(credentials=self.get_credentials())
             try:
                 img = image_client.get_from_family(project=image_project, family=image_name)
                 source_image = img.self_link
             except:
                 # Fallback to trying as a name
                 source_image = f"projects/{image_project}/global/images/{image_name}"
        else:
            source_image = image_name

        # Boot disk
        root_conf = disk_map.get('root')
        if not root_conf:
             root_conf = {'size': 20}

        boot_disk = compute_v1.AttachedDisk()
        boot_disk.initialize_params = compute_v1.AttachedDiskInitializeParams()
        boot_disk.initialize_params.disk_size_gb = root_conf['size']
        boot_disk.initialize_params.source_image = source_image
        boot_disk.auto_delete = True
        boot_disk.boot = True
        disks.append(boot_disk)

        # Additional disks
        for name, conf in disk_map.items():
            if name == 'root': continue

            for i in range(conf['count']):
                disk = compute_v1.AttachedDisk()
                disk.initialize_params = compute_v1.AttachedDiskInitializeParams()
                disk.initialize_params.disk_size_gb = conf['size']
                # disk.initialize_params.disk_type = f"zones/{self.zone}/diskTypes/pd-balanced"
                disk.auto_delete = True
                disk.boot = False
                disks.append(disk)

        # Network Interface
        network_interface = compute_v1.NetworkInterface()
        # Assume Subnet provided.
        # Format: regions/{region}/subnetworks/{subnet_name}
        if not subnet_name.startswith('projects'):
             subnet_name = f"regions/{self.region}/subnetworks/{subnet_name}"

        network_interface.subnetwork = subnet_name

        # Assign Public IP if configured
        if self.cf.getboolean('instance_associate_public_ip', False):
            access_config = compute_v1.AccessConfig()
            access_config.name = "External NAT"
            access_config.type_ = "ONE_TO_ONE_NAT"
            access_config.network_tier = "PREMIUM"
            network_interface.access_configs = [access_config]

        # Metadata (Startup script, SSH keys)
        metadata = compute_v1.Metadata()
        items = []

        # SSH Keys
        pubkey = self.get_ssh_pubkey()
        if pubkey:
            user = self.cf.get('user', 'root')
            ssh_key_value = f"{user}:{pubkey}"
            # In some versions of google-cloud-compute, you instantiate items separately or assign dictionaries
            # We will use simple dictionary assignment to metadata.items if possible, or construct object
            # To resolve the mock failure, we'll assign properties to the object.

            item = compute_v1.Items()
            item.key = 'ssh-keys'
            item.value = ssh_key_value
            items.append(item)
        else:
            eprintf("WARNING: No SSH public key found. SSH access might not work.")

        # Add startup script if present
        startup_script_file = self.cf.get('startup_script_file', '')
        if startup_script_file:
            path = os.path.join(self.keys_dir, startup_script_file)
            if os.path.isfile(path):
                with open(path, 'r') as f:
                    content = f.read()
                    item = compute_v1.Items()
                    item.key = 'startup-script'
                    item.value = content
                    items.append(item)

        metadata.items = items

        # Labels
        labels = {
            'env': self.env_name,
            'role': self.role_name or '',
            'created_by': 'vmtool'
        }

        # Instance Object
        instance = compute_v1.Instance()
        instance.name = xname
        instance.machine_type = f"zones/{self.zone}/machineTypes/{vm_type}"
        instance.disks = disks
        instance.network_interfaces = [network_interface]
        instance.metadata = metadata
        instance.labels = labels

        if network_tags:
            instance.tags = compute_v1.Tags(items=network_tags)

        instance.service_accounts = [compute_v1.ServiceAccount(
            email=service_account_email,
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )]

        time_printf(f"Creating instance {xname} in {self.zone}...")

        operation = client.insert(
            project=self.project_id,
            zone=self.zone,
            instance_resource=instance
        )

        self.wait_for_operation(operation.name)

        time_printf(f"Instance {xname} created.")
        return [xname]

    def cmd_terminate(self, *ids):
        """Terminate VM.

        Group: vm
        """
        if not ids:
            return

        client = self.get_compute_client()
        for vm_id in ids:
            time_printf(f"Terminating {vm_id}...")
            operation = client.delete(
                project=self.project_id,
                zone=self.zone,
                instance=vm_id
            )
            self.wait_for_operation(operation.name)
            time_printf(f"{vm_id} terminated.")

    def cmd_start(self, *ids):
        """Start VM.

        Group: vm
        """
        client = self.get_compute_client()
        for vm_id in ids:
            time_printf(f"Starting {vm_id}...")
            operation = client.start(
                project=self.project_id,
                zone=self.zone,
                instance=vm_id
            )
            self.wait_for_operation(operation.name)
            time_printf(f"{vm_id} started.")

    def cmd_stop(self, *ids):
        """Stop VM.

        Group: vm
        """
        client = self.get_compute_client()
        for vm_id in ids:
            time_printf(f"Stopping {vm_id}...")
            operation = client.stop(
                project=self.project_id,
                zone=self.zone,
                instance=vm_id
            )
            self.wait_for_operation(operation.name)
            time_printf(f"{vm_id} stopped.")

    def get_vm(self, vm_name):
        client = self.get_compute_client()
        return client.get(project=self.project_id, zone=self.zone, instance=vm_name)

    def cmd_ssh(self, *args):
        """SSH to VM.

        Group: admin
        """
        if not args:
            raise UsageError("Need vm_name")

        vm_name = args[0]
        cmd = args[1:]

        vm = self.get_vm(vm_name)

        # Determine IP
        ip = None
        # Try public IP first if external access is enabled?
        # AWS impl checks 'ssh_internal_ip_works' config
        use_internal = self.cf.getboolean('ssh_internal_ip_works', False)

        for nic in vm.network_interfaces:
            if use_internal:
                ip = nic.network_i_p
                break
            for ac in nic.access_configs:
                if ac.nat_i_p:
                    ip = ac.nat_i_p
                    break
            if ip: break

        if not ip:
            # Fallback to internal if public not found
            if vm.network_interfaces:
                ip = vm.network_interfaces[0].network_i_p

        if not ip:
            raise UsageError(f"No IP found for {vm_name}")

        user = self.cf.get('user', 'root')
        key_file = self.cf.get('ssh_privkey_file', 'id_rsa') # defaults
        key_path = os.path.join(self.ssh_dir, key_file)

        ssh_cmd = ['ssh', '-l', user, ip]
        # ssh_cmd.extend(['-i', key_path]) # Only if key_path exists

        if cmd:
            ssh_cmd.extend(cmd)

        os.execvp('ssh', ssh_cmd)

    def cmd_create_vpc(self, name, subnet_name, cidr):
        """Create VPC and Subnet.

        Group: network
        """
        net_client = self.get_network_client()
        subnet_client = self.get_subnetwork_client()

        # Create VPC
        network = compute_v1.Network()
        network.name = name
        network.auto_create_subnetworks = False

        time_printf(f"Creating VPC {name}...")
        op = net_client.insert(project=self.project_id, network_resource=network)
        self.wait_for_global_operation(op.name)
        time_printf(f"VPC {name} created.")

        # Create Subnet
        subnet = compute_v1.Subnetwork()
        subnet.name = subnet_name
        subnet.network = f"projects/{self.project_id}/global/networks/{name}"
        subnet.ip_cidr_range = cidr
        subnet.region = self.region

        time_printf(f"Creating Subnet {subnet_name} in {self.region}...")
        op = subnet_client.insert(project=self.project_id, region=self.region, subnetwork_resource=subnet)
        self.wait_for_region_operation(op.name)
        time_printf(f"Subnet {subnet_name} created.")

    def cmd_create_service_account(self, name, display_name=None):
        """Create Service Account.

        Group: iam
        """
        import google.auth.transport.requests
        import requests

        credentials = self.get_credentials()
        if not credentials.valid:
            credentials.refresh(google.auth.transport.requests.Request())

        url = f"https://iam.googleapis.com/v1/projects/{self.project_id}/serviceAccounts"
        headers = {'Authorization': f'Bearer {credentials.token}'}
        data = {
            "accountId": name,
            "serviceAccount": {
                "displayName": display_name or name
            }
        }

        time_printf(f"Creating Service Account {name}...")
        response = requests.post(url, headers=headers, json=data)
        if response.status_code == 200:
            time_printf(f"Service Account {name} created.")
            print_json(response.json())
        else:
             # 409 Conflict is common if it exists, maybe handle gracefully?
             raise Exception(f"Failed to create service account: {response.text}")
