VmTool GCP Backend
==================

This module provides Google Cloud Platform (GCP) support for VmTool.

Features
--------

*   **Authentication**: Supports Google Application Default Credentials and Service Account Key files.
*   **VM Management**: Create, Start, Stop, Terminate, and SSH into VMs.
*   **Filtering**: List VMs filtered by environment and role.
*   **Disk Management**: Configure boot and additional disks via config.
*   **Network Configuration**: Support for subnets and network tags.

Configuration
-------------

To use the GCP backend, you need to configure your `vmtool` profile and provide GCP-specific settings in your environment configuration file (e.g., `~/.vmtool/myenv.ini`).

**Profile:**

Ensure your `vmtool_profile` is set to `vmtool.gcp` (or however you configure the profile loading in `vmtool`).

**GCP Settings:**

```ini
[vm-config]
# GCP Project ID
gcp_project_id = my-gcp-project-id

# GCP Zone (Region is derived from Zone)
gcp_zone = us-central1-a

# Service Account Key File (optional, defaults to Application Default Credentials)
# The path is relative to VMTOOL_KEY_DIR
gcp_service_account_file = my-service-account.json

# VM Configuration
vm_type = n1-standard-1
image_name = debian-11
image_project = debian-cloud

# Network
subnet_name = default
network_tags = http-server, https-server
instance_associate_public_ip = true

# Disk Configuration
# Format: disk_name = size=SIZE:count=COUNT
[disk_map]
root = size=20
data = size=100:count=1
```

Usage
-----

**List VMs:**

```bash
vmtool show-vms --env=myenv
```

**Create VM:**

```bash
vmtool create --env=myenv --role=web
```

**SSH into VM:**

```bash
vmtool ssh vm-myenv-web-123456
```

**Terminate VM:**

```bash
vmtool terminate vm-myenv-web-123456
```
