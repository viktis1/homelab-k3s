# Proxmox storage and backups

After the 2026-12-26 migration, VM disks and backup datasets use the existing
`vmdata` pool on the 2 TB PCSPECIALIST disk. The 1 TB Kingston disk is reserved
for Windows. The shared EFI partition remains on the PCSPECIALIST disk.

Windows C: was moved and expanded from 199.5 GiB to 930.5 GiB (999.16 GB),
reclaiming the former 731 GiB backup partition. The 16 MiB Microsoft reserved
partition was moved to the beginning of that disk; the 981 MiB Windows recovery
partition retained its original position. Disk and partition GUIDs were preserved.
The resized filesystem reports about 897.2 GB free. Offline NTFS and GPT checks,
the copied Windows image checksum, key Windows system-file checksums, and the
unchanged recovery partition and EFI files were verified. Native Windows boot
has not yet been tested; allow the scheduled disk check on its next boot.

| Dataset | Mountpoint / purpose |
| --- | --- |
| `vmdata/guests` | Proxmox VM disks (`vm-data`) |
| `vmdata/storage` | `/mnt/storage` |
| `vmdata/storage/backups` | `/mnt/storage/backups`, including PBS `k3s-backups` |
| `vmdata/storage/isos` | `/mnt/storage/isos` |
| `vmdata/windows-recovery` | `/vmdata/windows-recovery`, pre-move Windows images |

The Proxmox storage names `pve-backups`, `isos`, and `pbs-local`, and the PBS
datastore path `/mnt/storage/backups/pbs`, remain unchanged. Boot import uses
`zfs-import@vmdata.service`; import of the retired `storage` pool is disabled.

`00-create-zfs-pool-DESTRUCTIVE.yaml` is historical and now fails immediately.
Its old target was the Windows disk; do not remove its guard or use it to
recreate a backup pool there. `01-configure-storage.yaml` creates datasets
within the existing `vmdata` pool without repartitioning either disk.

## Running Ansible

Create an SSH master connection and complete the authenticator challenge:

```bash
ssh -M -S ~/.ssh/pve-ansible.sock \
  -o ControlPersist=10m \
  pve_viktor
```

The inventory uses that connection. Configure storage with:

```bash
ansible-playbook \
  -i ansible/proxmox/inventory.ini \
  ansible/proxmox/01-configure-storage.yaml \
  --ask-become-pass
```

For a new PBS installation, decrypt the existing PBS secret locally and run:

```bash
ansible-playbook \
  -i ansible/proxmox/inventory.ini \
  ansible/proxmox/02-install-pbs-on-host.yaml \
  --ask-become-pass \
  -e @ansible/proxmox/pbs-secret.yaml
```

Configure the monthly backup job with `03-configure-backup-jobs.yaml`, using
the same inventory and `--ask-become-pass`.

For an immediate snapshot backup:

```bash
sudo vzdump 211 212 213 214 --storage pbs-local --mode snapshot
```

## Migration recovery files

On Proxmox, `/vmdata/windows-recovery` contains the complete original Windows
C: image, Microsoft reserved and Windows recovery partition images, an archive
of the EFI files, original partition tables, and SHA-256 verification files.
Keep these until Windows has booted successfully and its disk check has finished.
The recovery dataset is read-only and has a verified pre-resize snapshot.

The migration scripts, logs, verification markers, and original/final partition
tables are in `/root/windows-space-migration-20261226` on Proxmox. These scripts
record this one-time operation and must not be rerun against the finished layout.
