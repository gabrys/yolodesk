# Filesystem change tracking in Yolodesk VMs

**Goal:** be able to tell exactly what changed in a Yolodesk VM's filesystem
relative to the base image (files added, modified, deleted), e.g. after an
agent session installed packages or edited `/etc`.

## Current state

- `base.qcow2` (Debian 13 cloud image, built by `vm_builder.py`) is the
  read-only backing file.
- `system.qcow2` is a qcow2 overlay on top of it (`vm_manager.py`, created with
  `qemu-img create -b`). It is block-level only: it says *which clusters*
  changed, not *which files*.
- `data.qcow2` (`vdb`) is mounted at `/persist`; `/home/flynn` is a bind mount
  from it. Only `/` (the system disk) needs change tracking for this feature.
- Resetting the system disk = creating a fresh overlay.

## Proposals

| Proposal | Needs VM/image changes | Works on running VM | Detects deletes/renames | Rollback | Effort |
|---|---|---|---|---|---|
| [virt-diff (libguestfs)](virt-diff.md) | No | Only stopped / snapshotted | Yes (add/remove/change) | Existing "reset" | Low |
| [Btrfs snapshots](btrfs.md) | Yes: btrfs root image | Yes | Yes (`btrfs receive --dump`) | Yes, cheap | High |
| [overlayfs root](overlayfs.md) | Yes: `overlayroot`, extra disk | Yes | Yes (whiteouts) | Wipe upper dir | Medium |

## Recommendation

1. Start with **virt-diff**: zero changes inside the VM, gives a usable
   "what changed" report quickly, and validates the UX.
2. If live diffs or cheap checkpoints/rollback are needed, move to **Btrfs**
   (richer feature set, since snapshots give checkpoints, not just one diff)
   or **overlayfs** (smaller change to the image; diff = walk the upper dir).

None of these proposals have been prototyped yet; details are based on the
tools' documented behavior and the current Yolodesk code.
