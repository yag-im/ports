import fnmatch
import re
import tempfile
from pathlib import Path

import guestfs


def _has_ctrl_chars(path: Path) -> bool:
    # e.g. Mac "Icon\r" files on hybrid CDs, which can't be stored on FAT/NTFS
    return any(ord(c) < 32 for c in str(path))


def rm(image_path: Path, guest_path: str):
    g = guestfs.GuestFS(python_return_dict=True)
    g.add_drive(str(image_path))
    g.launch()
    partitions = g.list_partitions()
    g.mount(partitions[0], "/")
    g.rm_rf(str(guest_path))
    g.sync()
    g.umount_all()
    g.close()


def replace_string_in_file(image_path: Path, guest_path: str, old, new):
    """
    Replace a string in a file inside a guest filesystem using libguestfs.

    :param image_path: Path to the disk image file on the host.
    :param guest_path: Path to the file inside the guest (Linux-style, e.g., "/WINDOWS/SYSTEM.INI").
    :param old: The string to be replaced.
    :param new: The replacement string.
    """

    g = guestfs.GuestFS(python_return_dict=True)
    g.add_drive(str(image_path))
    g.launch()
    partitions = g.list_partitions()
    g.mount(partitions[0], "/")
    content = g.read_file(guest_path).decode("cp1252")
    updated = re.sub(old, new, content)
    g.write(guest_path, updated.encode("cp1252"))
    g.sync()
    g.umount_all()
    g.close()


def copy(src_img_path: Path | None, src_file_path: Path, dst_img_path: Path | None, dst_file_path: Path | None = None):
    """
    Copy files between host and virtual disk images using guestfs.

    Parameters:
    - src_img_path: None if source is host, else path to guest image
    - src_file_path: path inside host or guest (supports wildcards)
    - dst_img_path: None if destination is host, else path to guest image
    - dst_file_path: optional path inside destination (guest or host)

    Preserves directory structure. Supports Windows paths in guest images.
    """

    print(f"guestfs: copying [{src_img_path}, {src_file_path}] into [{dst_img_path}, {dst_file_path}]")

    def to_guestfs_path(p: Path) -> str:
        # Convert Windows path to guestfs path (/...)
        p_str = str(p).replace("\\", "/")
        p_str = re.sub(r"^[A-Za-z]:", "", p_str)
        if not p_str.startswith("/"):
            p_str = "/" + p_str
        return p_str

    # Host -> Guest
    if src_img_path is None and dst_img_path is not None:
        g_dst = guestfs.GuestFS(python_return_dict=True)
        g_dst.add_drive(str(dst_img_path))
        g_dst.launch()
        partitions_dst = g_dst.list_partitions()
        if not partitions_dst:
            raise RuntimeError(f"No partitions found in {dst_img_path}")
        g_dst.mount(partitions_dst[0], "/")

        has_wildcard = any(c in src_file_path.name for c in "*?[")
        if has_wildcard:
            src_files = list(src_file_path.parent.glob(src_file_path.name))
        else:
            src_files = [src_file_path]
        # cp semantics: dst is treated as a directory if
        #   - multiple sources match (wildcard or not), OR
        #   - dst is not provided (use source's parent dir name), OR
        #   - dst already exists in the guest as a directory.
        # Otherwise (single source, dst is a file path) dst is the exact target path.
        dst_exists_as_dir = bool(dst_file_path) and g_dst.is_dir(to_guestfs_path(dst_file_path))
        treat_dst_as_dir = has_wildcard or len(src_files) > 1 or dst_exists_as_dir
        for f in src_files:
            if dst_file_path:
                dst_base = Path(to_guestfs_path(dst_file_path))
            else:
                dst_base = Path("/") / f.parent.name
            if f.is_dir():
                # Directory copy: replicate tree under dst_base/<f.name>/
                root = dst_base / f.name
                g_dst.mkdir_p(str(root))
                for sub in f.rglob("*"):
                    rel_sub = sub.relative_to(f)
                    if _has_ctrl_chars(rel_sub):
                        print(f"guestfs: skipping file with invalid name: {sub!r}")
                        continue
                    dst_sub_path = root / rel_sub
                    if sub.is_dir():
                        g_dst.mkdir_p(str(dst_sub_path))
                    else:
                        g_dst.mkdir_p(str(dst_sub_path.parent))
                        g_dst.write(str(dst_sub_path), sub.read_bytes())
            else:
                if _has_ctrl_chars(Path(f.name)):
                    print(f"guestfs: skipping file with invalid name: {f!r}")
                    continue
                dst_path = dst_base / f.name if treat_dst_as_dir or not dst_file_path else dst_base
                g_dst.mkdir_p(str(dst_path.parent))
                g_dst.write(str(dst_path), f.read_bytes())
        g_dst.sync()
        g_dst.umount_all()
        g_dst.close()
        return

    # Guest -> Host
    if src_img_path is not None and dst_img_path is None:
        g_src = guestfs.GuestFS()
        g_src.add_drive_ro(str(src_img_path))
        g_src.launch()
        device_src = g_src.list_devices()[0]
        try:
            device_fs_type = g_src.vfs_type(device_src)
        except RuntimeError:
            device_fs_type = ""
        # check the whole device for an iso image first: hybrid Mac/PC CDs carry an Apple partition map,
        # so list_partitions() returns the map/HFS partitions while the PC side lives on the whole device
        if device_fs_type in {"iso9660", "udf"}:
            # important: even DVDs (udf) we should mount as CDs (iso) to avoid guestfs ufs driver issues,
            # e.g. for LIGHTBRINGER.ISO it hangs in infinite loop with error on ls() and find() commands
            g_src.mount_vfs("ro", "iso9660", device_src, "/")
        else:
            partitions_src = g_src.list_partitions()
            if not partitions_src:
                raise RuntimeError(f"No devices/partitions found in {src_img_path}")
            g_src.mount(partitions_src[0], "/")
        # new code
        all_matches = []
        src_file_path = to_guestfs_path(src_file_path)
        if g_src.is_file(src_file_path):
            all_matches = [src_file_path]
        elif g_src.is_dir(src_file_path):
            all_matches = g_src.find(src_file_path)
            all_matches = [
                src_file_path + f for f in all_matches
            ]  # note: find returns files without "/" prefix for root path search, for the rest it comes with "/"
        else:  # glob pattern "*"
            all_files = g_src.find("/")
            all_files = ["/" + f for f in all_files]  # because find returns files without prefix for "/" search
            all_matches = [f for f in all_files if fnmatch.fnmatch(f, src_file_path)]
        for f in all_matches:
            if "*" in src_file_path:
                base = Path(src_file_path).parent
                target_file_path = dst_file_path
            elif g_src.is_file(src_file_path):
                base = Path(src_file_path).parent
                target_file_path = dst_file_path
            else:  # directory copy
                base = Path(src_file_path)
                target_file_path = dst_file_path / base.name
            rel_path = Path(f).relative_to(base)
            # destination path on host
            target = target_file_path / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            if g_src.is_file(f):
                # Copy file contents
                with open(target, "wb") as out:
                    out.write(g_src.read_file(f))

        g_src.umount_all()
        g_src.close()
        return

    # Guest -> Guest
    if src_img_path is not None and dst_img_path is not None:
        # Copy to host first, then from host to dst image
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir_path = Path(tmpdir)
            copy(src_img_path, src_file_path, None, tmpdir_path)
            copy(None, tmpdir_path / Path(src_file_path.name), dst_img_path, dst_file_path)
        return

    raise ValueError("Invalid combination: both src_img_path and dst_img_path cannot be None")
