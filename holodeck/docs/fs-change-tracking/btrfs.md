# Proposal: Btrfs root with snapshots

## Idea

Use Btrfs for the VM root filesystem. Take a read-only snapshot right after
boot (or at any named checkpoint), then ask Btrfs what changed since then.
This gives cheap checkpoints and rollback on top of change discovery.

## Layout

```
/dev/vda  (system.qcow2 over base.qcow2)  -> btrfs
  @            subvolume mounted as /
  @snapshots   subvolume mounted as /.snapshots
    base       read-only snapshot taken at first boot / when the VM is created
    <name>     user/agent checkpoints
/dev/vdb  (data.qcow2)                    -> ext4 at /persist  (unchanged)
```

`/var/lib/docker` can stay on `/persist` (ext4) or use Docker's `btrfs`
storage driver on a separate subvolume.

## Discovering changes

Two approaches:

1. **`btrfs send` stream dump** (full picture):
   ```
   btrfs send --no-data -p /.snapshots/base /.snapshots/now | btrfs receive --dump
   ```
   `--no-data` keeps the stream small. The dump lists operations (`mkfile`,
   `write`, `unlink`, `rmdir`, `rename`, `chmod`, `chown`, `set_xattr`,
   ...), so **deletes and renames are visible**. Take a fresh read-only
   snapshot of `/` just before the diff (`btrfs subvolume snapshot -r / ...`).
   Metadata-only changes appear as `chmod`/`chown`/`utimes`.
2. **`btrfs subvolume find-new <subvol> <generation>`**: lists files modified
   since a generation number. Fast, but **does not report deletions**.

Parsing the `receive --dump` text is simple: one operation per line with the
path as the first argument.

## Rollback

- Reset to checkpoint: snapshot `@` from `/.snapshots/<name>` and set it as the
  default subvolume / `rootflags=subvol=` at the next boot.
- Compared with today's "reset system disk" (a brand-new qcow2 overlay), this
  allows rolling back to **any** checkpoint, not only to the pristine base.

## Image/build changes

- The Debian cloud image is ext4. A Btrfs root needs a custom image:
  build the rootfs (debootstrap, or populate from the cloud image) and create
  it with `mkfs.btrfs -r <dir>` / `virt-make-fs --type=btrfs`, or use
  `btrfs-convert` (not recommended for a base image).
- Install `btrfs-progs`; the Debian kernel has Btrfs. Update `fstab`,
  bootloader (`rootflags=subvol=@`) and initramfs accordingly.
- `vm_builder.py` would need a new step that produces the Btrfs base;
  currently it customizes the downloaded Debian qcow2 in place.
- Mount with `compress=zstd` (optional, reduces disk usage). qcow2 already
  does zstd compression of the base, so check there is no redundancy.

## Integration sketch

1. First boot hook creates `/.snapshots/base` (read-only).
2. Agent in VM (or `vm_manager._remote`) runs the `send | receive --dump`
   pipeline and returns the parsed result.
3. `GET /api/vms/<name>/changes?since=<checkpoint>` plus
   `POST /api/vms/<name>/checkpoints` and `.../rollback` endpoints.
4. Same default exclusions as the other proposals (`/var/log`, caches, ...);
   better: put volatile paths on their own subvolumes (`@log`, `@cache`) so
   that they are excluded from snapshots by design.

## Pros / cons

- + Works on a running VM; diff in seconds regardless of filesystem size.
- + Named checkpoints, diffs between any two snapshots, cheap rollback.
- + Shows deletes, renames and metadata changes natively.
- + No libguestfs dependency on the host.
- - Requires a new base image pipeline (biggest cost of this proposal).
- - Double copy-on-write (Btrfs on qcow2) and possible fragmentation;
  needs benchmarking. Do not enable `nodatacow` on the base.
- - Snapshots keep old data alive: the system disk can grow, so it needs
  pruning of old checkpoints.
- - Existing VMs cannot be migrated; they would need to be recreated.
- - Snapshots live inside the guest, so a compromised guest can tamper with
  them. Diff from the host (virt-diff) is more trustworthy.

## Open questions

- Is it acceptable to recreate all VMs on a new base image?
- Do we need arbitrary checkpoints/rollback, or only "what changed?"
- Docker in the VM: separate ext4 on `/persist` or the Btrfs driver?
