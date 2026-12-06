import os
import shlex
import stat
import tempfile
from abc import (
    abstractmethod,
)
from dataclasses import (
    dataclass,
    field,
)
from enum import StrEnum
from pathlib import (
    Path,
    PureWindowsPath,
)
from shutil import move
from typing import (
    Any,
    List,
    Protocol,
    TypeVar,
)

from lib.app_desc import AppDesc
from lib.const import (
    APP_DRIVE_LETTER,
    RUNNERS_BUNDLES_BASE_DIR,
    SYSTEM_DRIVE_LETTER,
)
from lib.guestfs import copy as guestfs_copy
from lib.guestfs import replace_string_in_file as guestfs_replace_string_in_file
from lib.guestfs import rm as guestfs_rm
from lib.qemu.const import (
    APP_DRIVE,
)
from lib.unpack import unpack_archive
from lib.utils import copy as cp
from lib.utils import (
    is_iso_image,
    rm,
    run_cmd,
    template,
)

CURRENT_DIR = Path(__file__).resolve().parent

BASE_LANG = "en"
KNOWN_LANG = {BASE_LANG, "ru", "ja", "sv"}

BASE_FULLSCREEN_ENABLED = True


class QemuFlavor(StrEnum):
    WINXPSP3 = "winxpsp3"
    WIN98SE = "win98se"


class RegDword(int):
    """A REG_DWORD value written to .reg files by its numeric value.

    Plain ints passed to `upd_reg` are written digit-for-digit as hex (e.g. 20 -> dword:00000020 == 32),
    which can't express values containing hex letters; RegDword(15) -> dword:0000000f.
    """


@dataclass
class QemuConf:
    flavor: QemuFlavor
    # Avoid using `-cpu host`. Because the cloud CPU differs from the local dev CPU,
    # OS will detect a new processor and will raise a "New hardware has been found" wizard during the first boot.
    cpu: str
    memory: int
    color_bits: int
    screen_width: int
    audio_device: str
    reg_file_encoding: str
    pointer_device: str
    enable_kvm: bool = True
    _lang: str = BASE_LANG
    # CD swaps via the qemu monitor may break mouse grab in a full-screen mode afterwards;
    # prefer mounting a list of CD images into a single drive and swapping them with Ctrl+F4
    fullscreen: bool = BASE_FULLSCREEN_ENABLED

    @property
    def lang(self):
        return self._lang

    @lang.setter
    def lang(self, new_value):
        self._lang = new_value if new_value in KNOWN_LANG else BASE_LANG


def _qemu_opt_escape(val: Any) -> str:
    # commas separate qemu sub-options, a literal comma must be doubled
    return str(val).replace(",", ",,")


def _relative_to(path: Path, p_base: Path | None) -> Path:
    return path.relative_to(p_base) if p_base else path


@dataclass
class QemuMountPoint:
    image_path: Path
    interface: str
    index: int
    media: str
    letter: str
    format: str | None = None
    cd_index: int | None = None  # unique CDROM id, used as the qemu drive id (cd<N>)
    # extra CD images cycled (after image_path) by Ctrl+F4, see `-cdrom-swap`
    swap_images: list[Path] = field(default_factory=list)

    @property
    def drive_id(self) -> str:
        return f"cd{self.cd_index}"

    def qemu_drive_mount_option_relative_to(self, p_base: Path | None = None):
        rel_path = _qemu_opt_escape(_relative_to(self.image_path, p_base))
        if self.media == "cdrom":
            res = f"file={rel_path},if=none,id={self.drive_id},media=cdrom"
        else:
            res = f"file={rel_path},if={self.interface},index={self.index},media={self.media}"
        if self.format:
            res += f",format={self.format}"
        return res

    def qemu_cdrom_swap_options_relative_to(self, p_base: Path | None = None) -> list[str]:
        return [f"drive={self.drive_id},file={_qemu_opt_escape(_relative_to(p, p_base))}" for p in self.swap_images]


IDE_CDROM_SLOTS = 2
USB_CDROM_DEVICE_ID = "usbcd"

T = TypeVar("T", bound=QemuConf)


class Qemu((Protocol[T])):
    def __init__(
        self,
        root_dir: Path,
        app_descr: AppDesc,
        conf: QemuConf,
    ) -> None:
        self.root_dir = root_dir
        self.app_descr = app_descr
        self.conf = conf
        self.conf.lang = app_descr.lang
        self.mount_points: list[QemuMountPoint] = []
        self.templates_dir = CURRENT_DIR / "templates" / self.conf.flavor.value
        self.conf.pointer_device = None if self.app_descr.app_reqs.ua.lock_pointer else "tablet"

        # copy bundled system drive image: bundles/qemu/winxp-$LANG/C -> root_dir/C
        cp(
            RUNNERS_BUNDLES_BASE_DIR / "qemu" / f"{self.conf.flavor.value}-{self.conf.lang}" / SYSTEM_DRIVE_LETTER,
            self.root_dir,
        )
        self.mount(
            image_path=self.root_dir / SYSTEM_DRIVE_LETTER,
            index=0,
            media="disk",
            letter=SYSTEM_DRIVE_LETTER,
            image_format="qcow2",
        )

        # copy bundled apps drive image: bundles/qemu/winxp-$LANG/D -> root_dir/D
        cp(
            RUNNERS_BUNDLES_BASE_DIR / "qemu" / f"{self.conf.flavor.value}-{self.conf.lang}" / APP_DRIVE_LETTER,
            self.root_dir,
        )
        self.mount(
            image_path=self.root_dir / APP_DRIVE_LETTER,
            index=1,
            media="disk",
            letter=APP_DRIVE_LETTER,
            image_format="qcow2",
        )

        if (
            self.app_descr.app_reqs.screen_width != self.conf.screen_width
            or self.app_descr.app_reqs.color_bits != self.conf.color_bits
        ):
            self.set_display_params(
                self.app_descr.app_reqs.screen_width,
                self.app_descr.app_reqs.screen_height,
                self.app_descr.app_reqs.color_bits,
            )
        if self.conf.safe_disc:
            self.enable_safe_disc_emulation(self.conf.safe_disc)

    @abstractmethod
    def run_exec(
        self,
        exec_path: PureWindowsPath | str,
        do_exit: bool = True,
        mock: bool = False,
        work_dir: PureWindowsPath | None = None,  # runexit script dir for winxp
        args: list[Any] | None = None,
    ) -> None:
        pass

    @abstractmethod
    def set_display_params(self, screen_width: int, screen_height: int, color_bits: int) -> None:
        pass

    def umount(self, drive_letter: str, remove: bool = True) -> None:
        mp = next((x for x in self.mount_points if x.letter == drive_letter), None)
        if mp is None:
            print(f"warning: no drive mounted as {drive_letter}, skipping umount")
            return
        self.mount_points.remove(mp)
        if remove:
            for image_path in [mp.image_path, *mp.swap_images]:
                rm(image_path)

    def mount(
        self,
        image_path: Path | list[Path],
        interface: str | None = "ide",
        index: int | None = None,
        media: str | None = None,
        letter: str | None = None,
        image_format: str | None = None,
    ):
        """Mounts an image to a drive.

        A list of CD images is mounted into a single CDROM drive: the first image is inserted on boot,
        and Ctrl+F4 cycles through all of them, DOSBox style.
        """
        # TODO: fails to mount another drive to already mounted letter requiring an explicit umount. Bug?
        image_paths = [Path(p) for p in image_path] if isinstance(image_path, list) else [Path(image_path)]
        if not image_paths:
            raise ValueError("no image to mount")
        if len(image_paths) > 1 and media != "cdrom":
            raise ValueError(f"multiple images can be mounted only as cdrom, got media: {media}")
        if media == "cdrom":
            for p in image_paths:
                if not is_iso_image(p):
                    # qemu supports only iso cdrom images
                    with tempfile.TemporaryDirectory() as td:
                        tmp_iso_image = Path(td) / "tmp.iso"
                        run_cmd(["poweriso", "convert", p, "-o", tmp_iso_image, "-ot", "iso"])
                        move(tmp_iso_image, p)
        image_path, *swap_images = image_paths
        index = len(self.mount_points) if index is None else index
        letter = letter or chr(ord("A")) + index + 2
        cd_index = (
            max((mp.cd_index for mp in self.mount_points if mp.media == "cdrom"), default=-1) + 1
            if media == "cdrom"
            else None
        )
        self.mount_points.append(
            QemuMountPoint(
                image_path=image_path,
                interface=interface,
                index=index,
                media=media,
                letter=letter,
                format=image_format,
                cd_index=cd_index,
                swap_images=swap_images,
            )
        )

    def _mount_args(self) -> list[str]:
        """Returns qemu args for all mounted drives.

        The PIIX IDE controller has only 2 buses x 2 units; ide.0 is taken by the system and app disks,
        so only 2 CDROMs fit on ide.1. Any extra CDROMs are attached as LUNs of a single USB mass storage
        device, which is supported by WinXP out of the box (Win9x has no generic USB storage driver).
        """
        cdroms = [mp for mp in self.mount_points if mp.media == "cdrom"]
        if len(cdroms) > IDE_CDROM_SLOTS and self.conf.flavor != QemuFlavor.WINXPSP3:
            raise ValueError(f"{self.conf.flavor.value} supports at most {IDE_CDROM_SLOTS} CDROMs, got {len(cdroms)}")
        args = []
        for mp in self.mount_points:
            args += ["-drive", mp.qemu_drive_mount_option_relative_to(self.root_dir)]
        n_ide = min(len(cdroms), IDE_CDROM_SLOTS)
        for pos, mp in enumerate(cdroms):
            if pos < n_ide:
                # WinXP assigns ide.1 drive letters in reverse unit order, Win98SE in natural order
                unit = n_ide - 1 - pos if self.conf.flavor == QemuFlavor.WINXPSP3 else pos
                args += ["-device", f"ide-cd,drive=cd{mp.cd_index},bus=ide.1,unit={unit}"]
            else:
                if pos == n_ide:
                    args += ["-usb", "-device", f"usb-bot,id={USB_CDROM_DEVICE_ID}"]
                args += ["-device", f"scsi-cd,drive=cd{mp.cd_index},bus={USB_CDROM_DEVICE_ID}.0,lun={pos - n_ide}"]
        for mp in cdroms:
            for opt in mp.qemu_cdrom_swap_options_relative_to(self.root_dir):
                args += ["-cdrom-swap", opt]
        return args

    def _run_qemu(self) -> None:
        cmd = ["qemu-system-x86_64", "-nodefaults", *self._mount_args()]
        cmd += ["-cpu", str(self.conf.cpu), "-m", str(self.conf.memory), "-display", "sdl"]
        if self.conf.enable_kvm:
            cmd.append("-enable-kvm")
        # order of devices is important even with -nodefaults, so can't just append at the end
        if self.conf.flavor == QemuFlavor.WINXPSP3:
            cmd += ["-vga", "virtio"]
        elif self.conf.flavor == QemuFlavor.WIN98SE:
            cmd += ["-device", "VGA"]
        cmd += [
            "-audiodev",
            "pa,id=pa1",
            "-device",
            f"{self.conf.audio_device},audiodev=pa1",
            "-monitor",
            "vc",
        ]
        if self.conf.pointer_device:
            cmd += [
                "-usbdevice",
                f"{self.conf.pointer_device}",
            ]

        run_cmd(cmd, cwd=self.root_dir)

    # check implementations for a run script inside OS
    def gen_run_script(self, exec_path: PureWindowsPath) -> Path:
        output_path = self.root_dir / "run.sh"
        display = "sdl,full-screen=on,gl=on" if self.conf.fullscreen else "gtk,show-menubar=off,full-screen=off,gl=on"
        tmpl_params = {
            "cpu": self.conf.cpu,
            "memory": self.conf.memory,
            "mounts": shlex.join(self._mount_args()),
            "display": display,
            "audiodev": self.conf.audio_device,
            "flavor": self.conf.flavor.name,
            "pointerdev": self.conf.pointer_device,
            "enable_kvm": self.conf.enable_kvm,
        }
        template(
            self.templates_dir / "run.sh.tmpl",
            output_path,
            params=tmpl_params,
        )
        output_path.chmod(output_path.stat().st_mode | stat.S_IEXEC)
        return output_path

    def rm(self, path: PureWindowsPath):
        img_path = self._get_mounted_image_path(path.drive.rstrip(":").upper())
        file_path = "/" + str(path.relative_to(path.anchor)).replace("\\", "/")
        print(f"removing file: '{file_path}' from image drive: '{img_path}'")
        guestfs_rm(img_path, file_path)

    def _get_mounted_image_path(self, letter: str) -> Path | None:
        for mp in self.mount_points:
            if mp.letter == letter.upper():
                return mp.image_path
        return None

    def copy(self, src: Path, dest: Path):
        def is_guest_path(path: str) -> bool:
            p = PureWindowsPath(path)
            return p.drive != ""

        if is_guest_path(src):
            psrc = PureWindowsPath(src)
            src_img_path = self._get_mounted_image_path(psrc.drive.rstrip(":").upper())
            # guestfs wants forward slashes, no drive letter
            src_file_path = Path("/" + str(psrc.relative_to(psrc.anchor)).replace("\\", "/"))
        else:
            src_img_path, src_file_path = None, Path(src)

        if is_guest_path(dest):
            pdest = PureWindowsPath(dest)
            dst_img_path = self._get_mounted_image_path(pdest.drive.rstrip(":").upper())
            dst_file_path = Path("/" + str(pdest.relative_to(pdest.anchor)).replace("\\", "/"))
        else:
            dst_img_path, dst_file_path = None, Path(dest)

        guestfs_copy(src_img_path, src_file_path, dst_img_path, dst_file_path)

    def move(self, src: Path, dest: Path):
        """Move file/dir from src to dest. src and dest can each be either a host
        path or a guest path (PureWindowsPath with a drive letter).

        If src contains a wildcard (e.g. ``/A/*``), the parent directory (``/A``)
        is removed after the copy rather than the literal wildcard path."""
        self.copy(src, dest)
        src_str = str(src)
        has_wildcard = any(c in src_str for c in "*?[")
        if PureWindowsPath(src).drive != "":
            rm_path = PureWindowsPath(src).parent if has_wildcard else PureWindowsPath(src)
            self.rm(rm_path)
        else:
            rm_path = Path(src).parent if has_wildcard else Path(src)
            rm(rm_path)

    def replace_string_in_file(self, guest_path: PureWindowsPath, old, new):
        """
        Replace a string in a file inside a guest filesystem using libguestfs.

        :param guest_path: Path to the file inside the guest.
        :param old: The string to be replaced.
        :param new: The replacement string.
        :param filesystem: Device inside guest to mount (default: "/dev/sda1").
        """

        src_img_path = self._get_mounted_image_path(guest_path.drive.rstrip(":").upper())
        src_file_path = "/" + str(guest_path.relative_to(guest_path.anchor)).replace("\\", "/")
        guestfs_replace_string_in_file(src_img_path, src_file_path, old, new)
        print(f"Replaced '{old}' with '{new}' in {guest_path}")

    def upd_reg(self, reg_dict: dict[str, list[dict[str, str]]]) -> None:
        def _norm_subkey(subkey):
            subkey = subkey.replace("\\", "\\\\")
            if subkey == "@":
                return subkey
            else:
                return f'"{subkey}"'

        with tempfile.NamedTemporaryFile(
            mode="w+t", newline="\r\n", encoding=self.conf.reg_file_encoding, suffix=".reg"
        ) as f:
            if self.conf.flavor == QemuFlavor.WINXPSP3:
                f.write("Windows Registry Editor Version 5.00\n\n")
            elif self.conf.flavor == QemuFlavor.WIN98SE:
                f.write("REGEDIT4\n\n")
            for k, v in reg_dict.items():
                norm_k = k.replace("/", "\\")
                f.write(f"[{norm_k}]\n")
                for sv in v:
                    ((subkey, val),) = sv.items()
                    if isinstance(val, str):
                        val = val.replace("\\", "\\\\")  # escape
                        val = f'"{val}"'  # quote
                    elif isinstance(val, RegDword):
                        val = f"dword:{val:08x}"
                    elif isinstance(val, int):
                        val = f"{val:>08d}"  # pad with zeroes
                        val = f"dword:{val}"
                    elif isinstance(val, PureWindowsPath):
                        val = str(val).replace("\\", "\\\\")
                        val = f'"{val}"'  # quote
                    elif isinstance(val, (bytes, bytearray)):
                        val = "hex:" + ",".join(f"{b:02x}" for b in val)
                    else:
                        raise ValueError(f"unrecognized val type: {val}")
                    f.write(f"{_norm_subkey(subkey)}={val}\n")
                f.write("\n")
            f.flush()

            self.copy(
                os.path.abspath(f.name),
                APP_DRIVE,
            )

            self.run_exec("regedit", args=["/s", APP_DRIVE / os.path.basename(f.name)])

            self.rm(
                APP_DRIVE / os.path.basename(f.name),
            )

    def extract(self, src: Path, dst: PureWindowsPath, files: List[str] = None) -> None:
        """Extracts files from source host path into the qemu' mounted image drive."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            unpack_archive(src, tmp_path, extract_files=files)
            # copy creates missing dst directory automatically
            self.copy(tmp_path / "*", dst)
