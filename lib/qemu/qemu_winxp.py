import tempfile
from dataclasses import (
    dataclass,
    field,
)
from pathlib import (
    Path,
    PureWindowsPath,
)
from typing import (
    Any,
    Union,
)

from lib.app_desc import AppDesc
from lib.qemu.const import (
    APP_DRIVE,
    RUNNERS_SRC_BASE_DIR,
    SYSTEM_DRIVE,
)
from lib.qemu.qemu import (
    Qemu,
    QemuConf,
    QemuFlavor,
    RegDword,
)
from lib.utils import template

# pylint: disable=useless-parent-delegation

BASE_CPU = "Skylake-Server,model-id=Intel"
BASE_MEMORY = 1024

BASE_SCREEN_WIDTH = 800
BASE_COLOR_BITS = 32
BASE_AUDIO_DEVICE = "AC97"

# cmd.exe reads batch files in the OEM code page of the guest's system locale, not UTF-8
# (values match HKLM\SYSTEM\ControlSet001\Control\Nls\CodePage\OEMCP of each bundled image)
OEM_CODEPAGES = {
    "en": "cp437",
    "sv": "cp437",  # english XP with swedish language support, system locale left as en-US
    "ru": "cp866",
    "ja": "cp932",
}

# DirectSound settings of the QEMU AC97 device as enumerated in the bundled XP images
AC97_DIRECTSOUND_REG_KEY = (
    "HKEY_LOCAL_MACHINE\\SYSTEM\\CurrentControlSet\\Hardware Profiles\\0001\\System\\CurrentControlSet\\Enum\\PCI\\"
    "VEN_8086&DEV_2415&SUBSYS_11001AF4&REV_01\\3&267A616A&0&18\\DirectSound"
)


@dataclass
class QemuWinXpConf(QemuConf):
    flavor: QemuFlavor = field(default=QemuFlavor.WINXPSP3)
    cpu: str = BASE_CPU
    memory: int = BASE_MEMORY
    color_bits: int = BASE_COLOR_BITS
    screen_width: int = BASE_SCREEN_WIDTH
    audio_device: str = BASE_AUDIO_DEVICE
    reg_file_encoding: str = "utf-16"
    bat_file_encoding: str | None = None  # defaults to OEM code page derived from lang
    pointer_device: str | None = None
    enable_kvm: bool = True
    safe_disc: str | None = None
    # fixes distorted sound in some games
    disable_sound_hw_accel: bool = False


class QemuWinXp(Qemu[QemuWinXpConf]):
    def __init__(self, root_dir: Path, app_descr: AppDesc, conf: QemuWinXpConf = QemuWinXpConf()) -> None:
        super().__init__(root_dir, app_descr, conf)
        if self.conf.disable_sound_hw_accel:
            self.disable_sound_hw_acceleration()

    def disable_sound_hw_acceleration(self) -> None:
        # same as Volume -> Advanced Properties -> Performance -> Hardware acceleration: None
        self.upd_reg(
            {
                f"{AC97_DIRECTSOUND_REG_KEY}\\Mixer Defaults": [
                    {"Acceleration": RegDword(15)},
                ],
                f"{AC97_DIRECTSOUND_REG_KEY}\\Device Presence": [
                    {"VxD": RegDword(0)},
                    {"WDM": RegDword(0)},
                ],
            }
        )

    def set_display_params(self, screen_width: int, screen_height: int, color_bits: int) -> None:
        self.run_exec(
            "QRES",
            args=[
                "/X",
                screen_width,
                "/Y",
                screen_height,
                "/C",
                color_bits,
            ],
        )

    def enable_safe_disc_emulation(self, safe_disc_ver: str) -> None:
        if float(safe_disc_ver) >= 2.90:
            # SafeDisc 2.x, 3.x: https://defacto2.net/f/a01fdf2
            # SafeCast 2.2+
            # SafeDisc 2.9+
            self.conf.enable_kvm = False  # otherwise exec just silently exits
            self.copy(
                RUNNERS_SRC_BASE_DIR / "winxp" / "utils" / "SDLoader" / "SDLoader.dll",
                "C:\\Windows\\System32\\SDLoader.dll",
            )
            self.upd_reg(
                {
                    "HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion\\Windows": [
                        {"AppInit_DLLs": "SDLoader.dll"},
                    ]
                }
            )

    def gen_runexit_script(self, cmd: list[str], do_exit: bool, dest_path: PureWindowsPath) -> None:
        encoding = self.conf.bat_file_encoding or OEM_CODEPAGES[self.conf.lang]
        cmd_str = "\r\n".join([str(c) for c in cmd])
        try:
            cmd_str.encode(encoding)
        except UnicodeEncodeError as e:
            raise ValueError(
                f"RUNEXIT.BAT command contains characters not representable in {encoding} "
                f"(guest lang: {self.conf.lang}): {cmd_str!r}"
            ) from e
        with tempfile.TemporaryDirectory() as td:
            tmp_runexit_bat = Path(td) / "RUNEXIT.BAT"
            tmpl_params = {"cmd": cmd_str, "exit": do_exit}
            template(
                self.templates_dir / "RUNEXIT.BAT.tmpl",
                tmp_runexit_bat,
                params=tmpl_params,
                newline="\r\n",
                encoding=encoding,
            )
            self.copy(tmp_runexit_bat, dest_path)

    def run_on_startup(
        self,
        cmd: Union[str, list[str]],
        do_exit: bool = True,
        mock: bool = False,
    ) -> None:
        """Run a command on Windows startup by creating a RUNEXIT.BAT script in the startup folder.

        Args:
            cmd: The command to run on startup, either as a string or a list of strings.
            do_exit: Whether to exit after running the command.
            mock: If True, do not actually run QEMU.
        """
        if isinstance(cmd, str):
            cmd = [cmd]
        if self.conf.flavor == QemuFlavor.WINXPSP3:
            dest_path = f"{SYSTEM_DRIVE}\\Documents and Settings\\gamer\\Start Menu\\Programs\\Startup"
            if self.conf.lang == "ru":
                dest_path = f"{SYSTEM_DRIVE}\\Documents and Settings\\gamer\\Главное меню\\Программы\\Автозагрузка"
            elif self.conf.lang == "ja":
                dest_path = (
                    f"{SYSTEM_DRIVE}\\Documents and Settings\\gamer\\スタート メニュー\\プログラム\\スタートアップ"
                )
        elif self.conf.flavor == QemuFlavor.WIN98SE:
            dest_path = f"{SYSTEM_DRIVE}\\Windows\\Start Menu\\Programs\\StartUp"
            if self.conf.lang == "ru":
                dest_path = f"{SYSTEM_DRIVE}\\Windows\\Главное меню\\Программы\\Автозагрузка"
            elif self.conf.lang == "ja":
                dest_path = f"{SYSTEM_DRIVE}\\Windows\\スタート メニュー\\プログラム\\スタートアップ"
        else:
            raise ValueError(f"Unsupported flavor: {self.conf.flavor}")

        self.gen_runexit_script(cmd, do_exit, PureWindowsPath(dest_path))

        if not mock:
            self._run_qemu()

    def run_exec(
        self,
        exec_path: PureWindowsPath | str,
        do_exit: bool = True,
        mock: bool = False,
        work_dir: PureWindowsPath | None = None,  # runexit script dir
        args: list[Any] | None = None,
    ) -> None:
        if isinstance(exec_path, str):
            exec_path = PureWindowsPath(exec_path)
        exec_dir = work_dir if work_dir is not None else exec_path.parent
        cmd = ["start", "/wait", '""', "/D", f'"{str(exec_dir)}"', f'"{exec_path}"']
        if args:
            args = [str(a) for a in args]
            cmd += args
        return self.run_on_startup(" ".join(cmd), do_exit=do_exit, mock=mock)

    def gen_run_script(
        self,
        exec_path: PureWindowsPath,
        do_exit: bool = True,
        args: list[Any] | None = None,
        work_dir: PureWindowsPath | None = None,  # cwd for exec
    ) -> Path:
        # copies RUNEXIT.BAT into APP drive and updates Winlogon registry so it runs on startup
        if isinstance(exec_path, str):
            exec_path = PureWindowsPath(exec_path)
        exec_dir = work_dir if work_dir is not None else exec_path.parent
        cmd = ["start", "/wait", '""', "/D", f'"{str(exec_dir)}"', f'"{exec_path}"']
        if args:
            args = [str(a) for a in args]
            cmd += args
        self.gen_runexit_script([" ".join(cmd)], do_exit, PureWindowsPath(f"{APP_DRIVE}"))
        self.upd_reg(
            {
                "HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion\\Winlogon": [
                    {"Shell": PureWindowsPath(f"{APP_DRIVE}\\RUNEXIT.BAT")}
                ]
            }
        )
        return super().gen_run_script(exec_path)
