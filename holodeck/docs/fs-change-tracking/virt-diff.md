# Proposal: `virt-diff` (libguestfs)

## Idea

`virt-diff` (part of `libguestfs-tools`) compares the filesystems of two disk
images, or two states of the same VM, and lists files that were added,
removed or changed. Holodeck already keeps exactly the two images needed:
`base.qcow2` and `system.qcow2` (an overlay with `base` as its backing file).

```
virt-diff -a base.qcow2 -A system.qcow2
```

- `-a` is the "before" image, `-A` the "after" image.
- Output: one line per path, prefixed `+` (added), `-` (removed) or `=`
  (changed, followed by `#` lines describing which attribute changed).
- Useful flags: `--checksum` (compare content hashes), `--times`, `--uids`,
  `--xattr`, `--extra-stat`, `--format` / `--format=qcow2` to avoid format
  probing warnings. Verify the exact flag set against the installed version.
- libguestfs opens both disks read-only and runs inside a small appliance VM,
  so it needs no mount privileges on the host.

## Integration sketch

1. New VM manager method `diff_system()` that runs `virt-diff` and parses the
   output into `{added: [...], removed: [...], changed: [{path, what}]}`.
2. Expose as `GET /api/vms/<name>/changes` (and a "Show changes" button in the
   VM card UI).
3. Filter noise by default: `/var/log`, `/var/cache`, `/var/lib/apt/lists`,
   `/var/lib/cloud`, `/run`, `/tmp`, `/etc/machine-id`, journal, SSH host keys.
4. Run as a background job with a timeout. Appliance start-up takes a few
   seconds, and a full tree walk with `--checksum` can take a lot longer.

## Consistency of the data

- Safest: run on a **stopped** VM. The `system.qcow2` file is then
  consistent.
- Live VM: the guest filesystem can be mid-write and the qcow2 may be locked
  by QEMU. Options: `fsfreeze` + `qemu-img snapshot`/copy, or QEMU
  `blockdev-snapshot` via QMP, then diff the frozen copy. Needs care; simplest
  first version is "stop VM (or require it stopped) then diff".
- `data.qcow2` / `/persist` is **not** covered (there is no base to compare to).
  Changes in `/home/flynn` should be tracked with `git status` or `find -newer`
  inside the VM if needed.

## Deployment

- Holodeck runs in Docker (`holodeck/Dockerfile`): add `libguestfs-tools`
  (or `python3-guestfs`) plus a Linux kernel for the supermin appliance
  (`linux-image-*`). This adds a few hundred MB to the image.
- Appliance uses KVM when `/dev/kvm` is available; otherwise falls back to
  TCG (slow but works). Set `LIBGUESTFS_BACKEND=direct`, and a writable
  `LIBGUESTFS_CACHEDIR`/`TMPDIR`.
- Alternative with fewer dependencies: `qemu-nbd -r` both images, mount
  read-only, run `rsync -rnic --delete` or `diff -rq`. This needs
  `CAP_SYS_ADMIN` and the `nbd` kernel module, which is harder in containers.

## Pros / cons

- + No change to base image, boot, or the VM at all.
- + Works for all existing VMs retroactively (as long as the base is unchanged).
- + Metadata-aware (modes, owners, xattrs, content hashes).
- - Offline only (or needs a freeze/snapshot dance).
- - Heavy dependency (appliance, kernel, supermin) in the container.
- - Only one diff (base vs. now); no intermediate checkpoints.
- - Slow with `--checksum` on large filesystems.

## Open questions

- Does the Holodeck container have `/dev/kvm`, and can it run libguestfs?
- Is a stopped-VM-only diff acceptable for the first iteration?
- Which paths should be excluded by default?
