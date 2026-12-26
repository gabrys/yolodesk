# Proposal: overlayfs root (`overlayroot`)

## Idea

Mount `/` as an overlayfs inside the VM. The lower layer is the base rootfs
(read-only); all writes go to an upper directory on a separate disk. The upper
directory *is* the set of changes, so discovering them is a directory walk.

```
lowerdir = base rootfs (vda, read-only; could be base.qcow2 itself)
upperdir = /dev/vdc (new ext4 disk, e.g. upper.qcow2)/upper
workdir  = /dev/vdc/work
```

The `overlayroot` Debian package implements this in the initramfs
(`overlayroot=device:dev=/dev/vdc` in `/etc/overlayroot.conf` or kernel cmdline);
`overlayroot-chroot` allows changing the lower layer deliberately.

## Reading the changes from the upper dir

| Upper entry | Meaning |
|---|---|
| Character device 0/0 | Deleted path (whiteout) |
| Directory with `trusted.overlay.opaque=y` | Directory replaced, lower content hidden |
| File that also exists in lower | Modified (or copied up) |
| File absent in lower | Added |
| `trusted.overlay.redirect` xattr | Directory renamed (with `redirect_dir=on`) |

Run as root (`trusted.*` xattrs). The walk can be done in the VM, or on the
host after mounting `upper.qcow2` read-only.

Caveats:
- Copy-up also happens on `touch`/`chmod`/`chown`. Compare with the lower file
  (`cmp`, mode, owner) to drop no-op changes, or use `metacopy=on` so
  metadata-only changes do not copy file data.
- Use `index=on` so a changed base is detected instead of silently corrupting
  the merged view.

## Integration sketch

1. `vm_builder.py`: install `overlayroot` in the base; configure it for
   `/dev/vdc`.
2. `vm_manager.py`: create `upper.qcow2` (sparse, e.g. 8-16G) next to
   `data.qcow2` and attach it as a third virtio drive (near the existing
   `-drive` arguments). `system.qcow2` becomes unnecessary because `vda` can be
   attached read-only.
3. "Reset system disk" = recreate `upper.qcow2`.
4. A diff helper walks the upper dir and returns `added/modified/deleted`;
   expose as `GET /api/vms/<name>/changes`.
5. Optional: archive a state with `mksquashfs <upper> layer-<n>.squashfs` and
   stack such layers as extra `lowerdir`s for versioned checkpoints.

## Pros / cons

- + Works on a running VM; diff is a simple tree walk.
- + Small change compared with Btrfs; the base stays ext4.
- + `vda` can be shared read-only between VMs.
- - Docker's `overlay2` cannot run on an overlay upper: keep `/var/lib/docker`
  on `/persist` (ext4); changes there are not part of the diff.
- - If upper fills up, the root filesystem reports `ENOSPC`.
- - Replacing the base invalidates upper (as it does for qcow2 backing today).
- - Initramfs behavior of `overlayroot` with the Debian cloud image needs to
  be tested.
- - Guest-internal data (can be tampered with by a compromised guest).

## Open questions

- Should `vda` become read-only and shared, or keep `system.qcow2`?
- Fixed upper-disk size: what is a sensible default?
