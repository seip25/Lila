"""Native installers for ``lila desktop build --installer``.

* macOS ``.dmg``: ``hdiutil`` (built into macOS) packs ``dist/<Name>.app`` with
  an ``Applications`` shortcut for drag-and-drop install.
* Windows ``.msi``: WiX Toolset v4+ (``dotnet tool install --global wix``).
  Installs for the current user, without an administrator (``scope="user"``),
  or in Program Files for everybody (``scope="machine"``), with Start-menu and
  desktop shortcuts, the app icon in "Apps & features", and upgrades in place
  (stable UpgradeCode derived from the bundle id).
* Windows ``.msix`` for the Microsoft Store: ``makeappx`` of the Windows SDK.
  The Store signs it; the identity comes from Partner Center.

Each installer can only be produced on its own operating system. Icons: an
``.ico`` (Windows) or ``.icns`` (macOS) is used as is; a ``.png`` is converted
with Pillow when installed (``pip install pillow``), otherwise PyInstaller
receives it unchanged.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from typing import List, Optional, Tuple
from xml.sax.saxutils import escape, quoteattr

ICON_CANDIDATES = (
    "public/icon.ico",
    "public/icon.icns",
    "public/icon.png",
    "public/img/icon.png",
    "public/favicon.ico",
    "public/img/lila.png",
)


def package_icon() -> str:
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "public", "img", "lila.png")


def find_icon(explicit: Optional[str] = None) -> Optional[str]:
    if explicit:
        return explicit if os.path.isfile(explicit) else None
    for candidate in ICON_CANDIDATES:
        if os.path.isfile(candidate):
            return candidate
    fallback = package_icon()
    return fallback if os.path.isfile(fallback) else None


def convert_icon(source: Optional[str], platform: str, work_dir: str = os.path.join(".lila", "build", "icons")) -> Optional[str]:
    """Returns an icon PyInstaller/WiX accept on ``platform`` (``win32``/``darwin``/other)."""
    if not source:
        return None
    ext = os.path.splitext(source)[1].lower()
    wanted = ".ico" if platform == "win32" else ".icns" if platform == "darwin" else ext
    if ext == wanted or platform not in ("win32", "darwin"):
        return source
    try:
        from PIL import Image
    except ImportError:
        return source  # PyInstaller converts it itself when Pillow is present at build time
    os.makedirs(work_dir, exist_ok=True)
    target = os.path.join(work_dir, "app" + wanted)
    try:
        with Image.open(source) as img:
            img = img.convert("RGBA")
            side = max(img.size)
            if img.size[0] != img.size[1]:
                square = Image.new("RGBA", (side, side), (0, 0, 0, 0))
                square.paste(img, ((side - img.size[0]) // 2, (side - img.size[1]) // 2))
                img = square
            if wanted == ".ico":
                img.save(target, sizes=[(s, s) for s in (16, 24, 32, 48, 64, 128, 256) if s <= max(side, 16)])
            else:
                img.resize((max(side, 512), max(side, 512))).save(target)
        return target
    except Exception:
        return source


def msi_version(value: Optional[str]) -> str:
    """MSI versions are ``major.minor.build`` numbers (<=255.255.65535)."""
    numbers = [int(n) for n in re.findall(r"\d+", str(value or ""))][:3]
    while len(numbers) < 3:
        numbers.append(0)
    if not any(numbers):
        numbers = [1, 0, 0]
    major, minor, build = numbers
    return f"{min(major, 255)}.{min(minor, 255)}.{min(build, 65535)}"


def upgrade_code(identifier: str) -> str:
    """Stable per app: every new version upgrades the previous install."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"lila-desktop:{identifier}")).upper()


def _wix_ui_lines() -> List[str]:
    """Self-contained setup wizard UI (install, repair/uninstall, progress, finish)."""
    return [
        '    <Property Id="DefaultUIFont" Value="LilaFontNormal" />',
        '    <Property Id="ErrorDialog" Value="ErrorDlg" />',
        '    <UI Id="LilaInstallerUI">',
        '      <TextStyle Id="LilaFontNormal" FaceName="Segoe UI" Size="9" />',
        '      <TextStyle Id="LilaFontBold" FaceName="Segoe UI" Size="9" Bold="yes" />',
        '      <TextStyle Id="LilaFontTitle" FaceName="Segoe UI" Size="13" Bold="yes" />',
        '      <Dialog Id="WelcomeDlg" Width="370" Height="270" Title="[ProductName] Setup">',
        '        <Control Id="Title" Type="Text" X="24" Y="20" Width="322" Height="24" Transparent="yes" NoPrefix="yes" Text="{\\LilaFontTitle}Install [ProductName]" />',
        '        <Control Id="Desc" Type="Text" X="24" Y="56" Width="322" Height="60" Transparent="yes" NoPrefix="yes" Text="This wizard will install [ProductName] ([ProductVersion]) by [Manufacturer] on your computer.&#13;&#10;&#13;&#10;Click Install to continue, or Cancel to exit Setup." />',
        '        <Control Id="PathInfo" Type="Text" X="24" Y="126" Width="322" Height="30" Transparent="yes" NoPrefix="yes" Text="Destination folder: [INSTALLFOLDER]" />',
        '        <Control Id="Line" Type="Line" X="0" Y="234" Width="370" Height="0" />',
        '        <Control Id="Install" Type="PushButton" X="236" Y="243" Width="56" Height="17" Default="yes" Text="Install">',
        '          <Publish Event="EndDialog" Value="Return" />',
        '        </Control>',
        '        <Control Id="Cancel" Type="PushButton" X="304" Y="243" Width="56" Height="17" Cancel="yes" Text="Cancel">',
        '          <Publish Event="EndDialog" Value="Exit" />',
        '        </Control>',
        '      </Dialog>',
        '      <Dialog Id="MaintenanceDlg" Width="370" Height="270" Title="[ProductName] Setup">',
        '        <Control Id="Title" Type="Text" X="24" Y="20" Width="322" Height="24" Transparent="yes" NoPrefix="yes" Text="{\\LilaFontTitle}Manage [ProductName]" />',
        '        <Control Id="Desc" Type="Text" X="24" Y="56" Width="322" Height="40" Transparent="yes" NoPrefix="yes" Text="[ProductName] ([ProductVersion]) is already installed. Choose Repair to reinstall or Uninstall to remove it." />',
        '        <Control Id="Repair" Type="PushButton" X="24" Y="112" Width="120" Height="22" Default="yes" Text="Repair">',
        '          <Publish Property="REINSTALL" Value="ALL" />',
        '          <Publish Property="REINSTALLMODE" Value="omus" />',
        '          <Publish Event="EndDialog" Value="Return" />',
        '        </Control>',
        '        <Control Id="Remove" Type="PushButton" X="24" Y="144" Width="120" Height="22" Text="Uninstall">',
        '          <Publish Property="REMOVE" Value="ALL" />',
        '          <Publish Event="EndDialog" Value="Return" />',
        '        </Control>',
        '        <Control Id="Line" Type="Line" X="0" Y="234" Width="370" Height="0" />',
        '        <Control Id="Cancel" Type="PushButton" X="304" Y="243" Width="56" Height="17" Cancel="yes" Text="Close">',
        '          <Publish Event="EndDialog" Value="Exit" />',
        '        </Control>',
        '      </Dialog>',
        '      <Dialog Id="ProgressDlg" Width="370" Height="270" Title="[ProductName] Setup" Modeless="yes">',
        '        <Control Id="Title" Type="Text" X="24" Y="20" Width="322" Height="24" Transparent="yes" NoPrefix="yes" Text="{\\LilaFontTitle}Installing [ProductName]..." />',
        '        <Control Id="ActionText" Type="Text" X="24" Y="88" Width="322" Height="20" Transparent="yes" NoPrefix="yes" Text="Preparing installation...">',
        '          <Subscribe Event="ActionText" Attribute="Text" />',
        '        </Control>',
        '        <Control Id="ProgressBar" Type="ProgressBar" X="24" Y="114" Width="322" Height="12" ProgressBlocks="yes" Text="Progress done">',
        '          <Subscribe Event="SetProgress" Attribute="Progress" />',
        '        </Control>',
        '        <Control Id="Line" Type="Line" X="0" Y="234" Width="370" Height="0" />',
        '        <Control Id="Cancel" Type="PushButton" X="304" Y="243" Width="56" Height="17" Cancel="yes" Text="Cancel">',
        '          <Publish Event="EndDialog" Value="Exit" />',
        '        </Control>',
        '      </Dialog>',
        '      <Dialog Id="ExitDlg" Width="370" Height="270" Title="[ProductName] Setup">',
        '        <Control Id="Title" Type="Text" X="24" Y="20" Width="322" Height="24" Transparent="yes" NoPrefix="yes" Text="{\\LilaFontTitle}Completed [ProductName] Setup" />',
        '        <Control Id="Desc" Type="Text" X="24" Y="56" Width="322" Height="50" Transparent="yes" NoPrefix="yes" Text="[ProductName] setup has finished. Click Finish to close this wizard." />',
        '        <Control Id="Line" Type="Line" X="0" Y="234" Width="370" Height="0" />',
        '        <Control Id="Finish" Type="PushButton" X="236" Y="243" Width="56" Height="17" Default="yes" Cancel="yes" Text="Finish">',
        '          <Publish Event="EndDialog" Value="Return" />',
        '        </Control>',
        '      </Dialog>',
        '      <Dialog Id="UserExitDlg" Width="370" Height="270" Title="[ProductName] Setup">',
        '        <Control Id="Title" Type="Text" X="24" Y="20" Width="322" Height="24" Transparent="yes" NoPrefix="yes" Text="{\\LilaFontTitle}[ProductName] Setup Cancelled" />',
        '        <Control Id="Desc" Type="Text" X="24" Y="56" Width="322" Height="50" Transparent="yes" NoPrefix="yes" Text="[ProductName] setup was interrupted. Your system has not been modified." />',
        '        <Control Id="Line" Type="Line" X="0" Y="234" Width="370" Height="0" />',
        '        <Control Id="Finish" Type="PushButton" X="236" Y="243" Width="56" Height="17" Default="yes" Cancel="yes" Text="Finish">',
        '          <Publish Event="EndDialog" Value="Return" />',
        '        </Control>',
        '      </Dialog>',
        '      <Dialog Id="FatalErrorDlg" Width="370" Height="270" Title="[ProductName] Setup">',
        '        <Control Id="Title" Type="Text" X="24" Y="20" Width="322" Height="24" Transparent="yes" NoPrefix="yes" Text="{\\LilaFontTitle}[ProductName] Setup Failed" />',
        '        <Control Id="Desc" Type="Text" X="24" Y="56" Width="322" Height="50" Transparent="yes" NoPrefix="yes" Text="[ProductName] setup ended prematurely because of an error. Your system has not been modified." />',
        '        <Control Id="Line" Type="Line" X="0" Y="234" Width="370" Height="0" />',
        '        <Control Id="Finish" Type="PushButton" X="236" Y="243" Width="56" Height="17" Default="yes" Cancel="yes" Text="Finish">',
        '          <Publish Event="EndDialog" Value="Return" />',
        '        </Control>',
        '      </Dialog>',
        '      <Dialog Id="ErrorDlg" Width="270" Height="105" Title="[ProductName] Setup" ErrorDialog="yes">',
        '        <Control Id="ErrorText" Type="Text" X="48" Y="15" Width="205" Height="60" TabSkip="no" NoPrefix="yes" Text="Information text" />',
        '        <Control Id="Y" Type="PushButton" X="100" Y="80" Width="56" Height="17" TabSkip="yes" Text="Yes">',
        '          <Publish Event="EndDialog" Value="ErrorYes" />',
        '        </Control>',
        '        <Control Id="A" Type="PushButton" X="100" Y="80" Width="56" Height="17" TabSkip="yes" Text="Abort">',
        '          <Publish Event="EndDialog" Value="ErrorAbort" />',
        '        </Control>',
        '        <Control Id="C" Type="PushButton" X="100" Y="80" Width="56" Height="17" TabSkip="yes" Cancel="yes" Text="Cancel">',
        '          <Publish Event="EndDialog" Value="ErrorCancel" />',
        '        </Control>',
        '        <Control Id="I" Type="PushButton" X="100" Y="80" Width="56" Height="17" TabSkip="yes" Text="Ignore">',
        '          <Publish Event="EndDialog" Value="ErrorIgnore" />',
        '        </Control>',
        '        <Control Id="N" Type="PushButton" X="100" Y="80" Width="56" Height="17" TabSkip="yes" Text="No">',
        '          <Publish Event="EndDialog" Value="ErrorNo" />',
        '        </Control>',
        '        <Control Id="O" Type="PushButton" X="100" Y="80" Width="56" Height="17" TabSkip="yes" Text="OK">',
        '          <Publish Event="EndDialog" Value="ErrorOk" />',
        '        </Control>',
        '        <Control Id="R" Type="PushButton" X="100" Y="80" Width="56" Height="17" TabSkip="yes" Text="Retry">',
        '          <Publish Event="EndDialog" Value="ErrorRetry" />',
        '        </Control>',
        '      </Dialog>',
        '      <InstallUISequence>',
        '        <Show Dialog="FatalErrorDlg" OnExit="error" />',
        '        <Show Dialog="UserExitDlg" OnExit="cancel" />',
        '        <Show Dialog="ExitDlg" OnExit="success" />',
        '        <Show Dialog="WelcomeDlg" Before="ProgressDlg" Condition="NOT Installed" />',
        '        <Show Dialog="MaintenanceDlg" Before="ProgressDlg" Condition="Installed" />',
        '        <Show Dialog="ProgressDlg" Before="ExecuteAction" />',
        '      </InstallUISequence>',
        '    </UI>',
    ]


def wix_source(
    name: str,
    exe_path: str,
    version: str = "1.0.0",
    manufacturer: str = "Lila",
    icon: Optional[str] = None,
    identifier: Optional[str] = None,
    onedir: Optional[str] = None,
    desktop_shortcut: bool = True,
    ui: bool = True,
    scope: str = "user",
) -> str:
    """WiX v4+ source for an MSI.

    ``scope="user"`` installs in ``%LocalAppData%\\Programs`` and never asks for
    an administrator; ``"machine"`` installs in Program Files for everybody.

    ``exe_path`` is the PyInstaller ``--onefile`` executable; with ``onedir``
    (the ``dist/<name>`` folder) every file is harvested with ``<Files>``
    (WiX v5+).
    """
    exe_name = os.path.basename(exe_path)
    q = quoteattr
    reg_key = f"Software\\{manufacturer}\\{name}"
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<Wix xmlns="http://wixtoolset.org/schemas/v4/wxs">',
        f"  <Package Name={q(name)} Manufacturer={q(manufacturer)} Version={q(msi_version(version))}",
        f"           UpgradeCode={q(upgrade_code(identifier or name))} Scope=\"{'perMachine' if scope == 'machine' else 'perUser'}\" Compressed=\"yes\">",
        '    <MajorUpgrade DowngradeErrorMessage="A newer version of [ProductName] is already installed." />',
        '    <MediaTemplate EmbedCab="yes" />',
    ]
    if ui:
        lines += _wix_ui_lines()
    if icon:
        lines += [
            f"    <Icon Id=\"AppIcon\" SourceFile={q(os.path.abspath(icon))} />",
            '    <Property Id="ARPPRODUCTICON" Value="AppIcon" />',
        ]
    lines += [
        f'    <StandardDirectory Id="{"ProgramFiles64Folder" if scope == "machine" else "PerUserProgramFilesFolder"}">',
        f"      <Directory Id=\"INSTALLFOLDER\" Name={q(name)}>",
    ]
    if not onedir:
        lines += [
            '        <Component Id="MainExecutable">',
            f"          <File Id=\"MainExe\" Source={q(os.path.abspath(exe_path))} KeyPath=\"yes\" />",
            "        </Component>",
        ]
    lines += ["      </Directory>", "    </StandardDirectory>"]

    shortcut_icon = ' Icon="AppIcon"' if icon else ""

    def shortcut(component: str, folder: str, shortcut_id: str) -> List[str]:
        return [
            f'    <StandardDirectory Id="{folder}">',
            f'      <Component Id="{component}">',
            f"        <Shortcut Id=\"{shortcut_id}\" Name={q(name)} Target=\"[INSTALLFOLDER]{exe_name}\""
            f' WorkingDirectory="INSTALLFOLDER"{shortcut_icon} />',
            f"        <RegistryValue Root=\"HKCU\" Key={q(reg_key)} Name=\"{component}\" Type=\"integer\" Value=\"1\" KeyPath=\"yes\" />",
            "      </Component>",
            "    </StandardDirectory>",
        ]

    lines += shortcut("StartMenuShortcut", "ProgramMenuFolder", "StartMenuLink")
    if desktop_shortcut:
        lines += shortcut("DesktopShortcut", "DesktopFolder", "DesktopLink")
    lines += [
        '    <Feature Id="Main">',
        "      <ComponentRef Id=\"MainExecutable\" />" if not onedir else
        f"      <Files Directory=\"INSTALLFOLDER\" Include={q(os.path.join(os.path.abspath(onedir), '**'))} />",
        '      <ComponentRef Id="StartMenuShortcut" />',
        '      <ComponentRef Id="DesktopShortcut" />' if desktop_shortcut else "",
        "    </Feature>",
        "  </Package>",
        "</Wix>",
        "",
    ]
    return "\n".join(line for line in lines if line != "")


def wix_command(wxs_path: str, output: str, wix: str = "wix") -> List[str]:
    return [wix, "build", wxs_path, "-arch", "x64", "-pdbtype", "none", "-o", output]


def find_wix() -> Optional[str]:
    found = shutil.which("wix") or shutil.which("wix.exe")
    if found:
        return found
    candidate = os.path.join(os.path.expanduser("~"), ".dotnet", "tools", "wix.exe" if sys.platform == "win32" else "wix")
    if os.path.isfile(candidate):
        return candidate
    if sys.platform == "win32":
        import glob as _glob

        for root_env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            root = os.environ.get(root_env)
            if not root:
                continue
            matches = sorted(_glob.glob(os.path.join(root, "WiX Toolset*", "bin", "wix.exe")), reverse=True)
            if matches and os.path.isfile(matches[0]):
                return matches[0]
    return None


def build_msi(name: str, version: str, manufacturer: str, icon: Optional[str], identifier: str,
              onefile: bool, dist: str = "dist", stage_dir: Optional[str] = None,
              work_dir: str = os.path.join(".lila", "build", "installer"), scope: str = "user") -> Tuple[bool, str]:
    """Writes ``.lila/build/installer/<name>.wxs`` and runs ``wix build``."""
    src_dir = stage_dir or dist
    exe = os.path.join(src_dir, f"{name}.exe") if onefile else os.path.join(src_dir, name, f"{name}.exe")
    if not os.path.isfile(exe):
        return False, f"{exe} not found (the PyInstaller build must run on Windows)."
    ico = convert_icon(icon, "win32", work_dir=os.path.join(work_dir, "icons")) if icon else None
    if ico and not ico.lower().endswith(".ico"):
        ico = None  # WiX/Windows need a real .ico
    os.makedirs(work_dir, exist_ok=True)
    os.makedirs(dist, exist_ok=True)
    wxs = os.path.join(work_dir, f"{name}.wxs")
    with open(wxs, "w", encoding="utf-8") as fh:
        fh.write(wix_source(name, exe, version, manufacturer, ico, identifier,
                            onedir=None if onefile else os.path.join(src_dir, name), scope=scope))
    wix = find_wix()
    if not wix:
        return False, (
            f"WiX Toolset not found. Install it with `dotnet tool install --global wix` or "
            f"`winget install WiXToolset.WiXCLI` and run "
            f"`wix build {wxs} -arch x64 -o {os.path.join(dist, name + '.msi')}`."
        )
    output = os.path.join(dist, f"{name}.msi")
    result = subprocess.run(wix_command(wxs, output, wix), capture_output=True, text=True)
    if result.stdout:
        print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, file=sys.stderr, end="")
    if result.returncode != 0:
        combined = (result.stdout or "") + "\n" + (result.stderr or "")
        if "WIX7015" in combined:
            return False, (
                f"WiX v7 requires accepting its OSMF EULA first (https://wixtoolset.org/osmf/). "
                f'Run `"{wix}" eula accept wix7` and retry (source kept in {wxs}).'
            )
        return False, f"wix build failed (source kept in {wxs})."
    return True, output


def dmg_command(staging: str, output: str, volume: str) -> List[str]:
    return ["hdiutil", "create", "-volname", volume, "-srcfolder", staging, "-ov", "-format", "UDZO", output]


def build_dmg(name: str, dist: str = "dist", stage_dir: Optional[str] = None) -> Tuple[bool, str]:
    """Packs ``<stage|dist>/<name>.app`` into ``dist/<name>.dmg`` (macOS only)."""
    if sys.platform != "darwin":
        return False, ".dmg images can only be created on macOS (hdiutil)."
    src_dir = stage_dir or dist
    app_bundle = os.path.join(src_dir, f"{name}.app")
    if not os.path.isdir(app_bundle):
        return False, f"{app_bundle} not found: build with --windowed on macOS."
    if not shutil.which("hdiutil"):
        return False, "hdiutil not found."
    os.makedirs(dist, exist_ok=True)
    output = os.path.join(dist, f"{name}.dmg")
    staging = tempfile.mkdtemp(prefix="lila-dmg-")
    try:
        shutil.copytree(app_bundle, os.path.join(staging, f"{name}.app"), symlinks=True)
        os.symlink("/Applications", os.path.join(staging, "Applications"))
        result = subprocess.run(dmg_command(staging, output, name))
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    if result.returncode != 0:
        return False, "hdiutil create failed."
    return True, output


# ──────────────────────────────────────────────────────────────────────────────
# .msix (Microsoft Store)
# ──────────────────────────────────────────────────────────────────────────────
STORE_IMAGES = {
    "StoreLogo.png": 50, "Square44x44Logo.png": 44, "Square150x150Logo.png": 150,
    "Square44x44Logo.targetsize-24_altform-unplated.png": 24, "Square44x44Logo.targetsize-32_altform-unplated.png": 32,
    "Square44x44Logo.targetsize-48_altform-unplated.png": 48, "Square44x44Logo.targetsize-256_altform-unplated.png": 256,
}


def find_sdk_tool(name: str) -> Optional[str]:
    """A tool of the Windows SDK (``makeappx.exe``, ``signtool.exe``...), newest version first."""
    found = shutil.which(name)
    if found:
        return found
    kits = os.path.expandvars(r"%ProgramFiles(x86)%\Windows Kits\10\bin")
    if os.path.isdir(kits):
        for version in sorted(os.listdir(kits), key=lambda v: [int(n) for n in re.findall(r"\d+", v)], reverse=True):
            candidate = os.path.join(kits, version, "x64", name)
            if os.path.isfile(candidate):
                return candidate
    return None


def find_makeappx() -> Optional[str]:
    return find_sdk_tool("makeappx.exe")


def msix_version(value: Optional[str]) -> str:
    """``1.4`` → ``1.4.0.0``. The Store keeps the fourth number and does not accept a first number of 0."""
    major, minor, build = (msi_version(value)).split(".")
    if major == "0":
        raise ValueError(f"The Microsoft Store does not accept version {value}: the first number must be 1 or more.")
    return f"{major}.{minor}.{build}.0"


def msix_identity(value: str) -> str:
    """Package name: letters, digits, dots and hyphens (3-50)."""
    cleaned = re.sub(r"[^A-Za-z0-9.-]+", "-", value or "").strip(".-")[:50].rstrip(".-")
    return cleaned if len(cleaned) >= 3 else f"Lila.{cleaned or 'App'}"


def msix_manifest(name: str, version: str, identity: str, publisher: str, publisher_name: str,
                  description: str = "", language: str = "en") -> str:
    """``AppxManifest.xml`` of a normal desktop program (full trust)."""
    q = quoteattr
    locale = {"es": "es-ES", "pt": "pt-BR", "zh": "zh-CN"}.get((language or "en")[:2].lower(), "en-US")
    title = name.replace("_", " ")
    return f"""<?xml version="1.0" encoding="utf-8"?>
<Package xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10"
         xmlns:uap="http://schemas.microsoft.com/appx/manifest/uap/windows10"
         xmlns:rescap="http://schemas.microsoft.com/appx/manifest/foundation/windows10/restrictedcapabilities"
         IgnorableNamespaces="uap rescap">
  <Identity Name={q(msix_identity(identity))} Publisher={q(publisher)} Version={q(msix_version(version))} ProcessorArchitecture="x64" />
  <Properties>
    <DisplayName>{escape(title)}</DisplayName>
    <PublisherDisplayName>{escape(publisher_name)}</PublisherDisplayName>
    <Logo>Assets\\StoreLogo.png</Logo>
  </Properties>
  <Resources>
    <Resource Language="{locale}" />
  </Resources>
  <Dependencies>
    <TargetDeviceFamily Name="Windows.Desktop" MinVersion="10.0.17763.0" MaxVersionTested="10.0.26100.0" />
  </Dependencies>
  <Capabilities>
    <rescap:Capability Name="runFullTrust" />
  </Capabilities>
  <Applications>
    <Application Id="App" Executable={q(name + ".exe")} EntryPoint="Windows.FullTrustApplication">
      <uap:VisualElements DisplayName={q(title)} Description={q(description or title)} BackgroundColor="transparent"
                          Square150x150Logo="Assets\\Square150x150Logo.png" Square44x44Logo="Assets\\Square44x44Logo.png" />
    </Application>
  </Applications>
</Package>
"""


def store_images(icon: Optional[str], folder: str) -> None:
    """The logos of the package, drawn from the icon of the app (needs Pillow)."""
    from PIL import Image

    source = icon if icon and os.path.isfile(icon) else package_icon()
    os.makedirs(folder, exist_ok=True)
    with Image.open(source) as opened:
        image = opened.convert("RGBA")
    for filename, side in STORE_IMAGES.items():
        # The big tile leaves a margin around the logo; the small ones fill it.
        inner = round(side * 0.66) if side == 150 else side
        logo = image.copy()
        logo.thumbnail((inner, inner), Image.LANCZOS)
        if max(logo.size) < inner:
            ratio = inner / max(logo.size)
            logo = logo.resize((max(1, round(logo.width * ratio)), max(1, round(logo.height * ratio))), Image.LANCZOS)
        canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        canvas.paste(logo, ((side - logo.width) // 2, (side - logo.height) // 2))
        canvas.save(os.path.join(folder, filename))


def _index_images(app_dir: str) -> None:
    """``resources.pri``: without this index Windows ignores the small icons of the taskbar."""
    makepri = find_sdk_tool("makepri.exe")
    if not makepri:
        return
    with tempfile.TemporaryDirectory() as work:
        # Only the images: with the whole app the index would list thousands of files.
        shutil.copytree(os.path.join(app_dir, "Assets"), os.path.join(work, "root", "Assets"))
        shutil.copy(os.path.join(app_dir, "AppxManifest.xml"), os.path.join(work, "root"))
        config = os.path.join(work, "priconfig.xml")
        target = os.path.join(work, "resources.pri")
        commands = (
            [makepri, "createconfig", "/cf", config, "/dq", "en-US", "/o"],
            [makepri, "new", "/pr", os.path.join(work, "root"), "/cf", config, "/of", target, "/o"],
        )
        if all(subprocess.run(cmd, capture_output=True).returncode == 0 for cmd in commands) and os.path.isfile(target):
            shutil.copy(target, app_dir)


def build_msix(name: str, version: str, identity: str, publisher: str, publisher_name: str, icon: Optional[str],
               stage_dir: str, description: str = "", language: str = "en", dist: str = "dist") -> Tuple[bool, str]:
    """Packs the ``--onedir`` build of ``stage_dir`` into ``dist/<name>.msix``."""
    app_dir = os.path.join(stage_dir, name)
    if not os.path.isfile(os.path.join(app_dir, f"{name}.exe")):
        return False, f"{os.path.join(app_dir, name + '.exe')} not found (the PyInstaller build must run on Windows)."
    makeappx = find_makeappx()
    if not makeappx:
        return False, "makeappx was not found. Install the Windows SDK: winget install Microsoft.WindowsSDK.10.0.26100"
    try:
        store_images(icon, os.path.join(app_dir, "Assets"))
    except ImportError:
        return False, "Pillow is needed to draw the logos: pip install pillow"
    with open(os.path.join(app_dir, "AppxManifest.xml"), "w", encoding="utf-8") as fh:
        fh.write(msix_manifest(name, version, identity, publisher, publisher_name, description, language))
    _index_images(app_dir)
    os.makedirs(dist, exist_ok=True)
    output = os.path.join(dist, f"{name}.msix")
    result = subprocess.run([makeappx, "pack", "/o", "/d", app_dir, "/p", output], capture_output=True, text=True, errors="replace")
    if result.returncode != 0:
        lines = [line for line in (result.stdout + "\n" + result.stderr).splitlines() if "rror" in line]
        return False, "makeappx failed:\n   " + "\n   ".join(lines[-6:] or [result.stdout[-600:]])
    return True, output


def default_installer(platform: str = sys.platform) -> Optional[str]:
    return "msi" if platform == "win32" else "dmg" if platform == "darwin" else None


# ──────────────────────────────────────────────────────────────────────────────
# Code signing (unsigned apps are blocked by Gatekeeper / warned by SmartScreen)
# ──────────────────────────────────────────────────────────────────────────────
DEFAULT_TIMESTAMP_URL = "http://timestamp.digicert.com"


def macos_sign_command(path: str, identity: str, entitlements: Optional[str] = None) -> List[str]:
    """Hardened-runtime signature for a .app (or .dmg) with a Developer ID identity."""
    cmd = ["codesign", "--force", "--timestamp", "--options", "runtime", "--sign", identity]
    if path.endswith(".app"):
        cmd.insert(1, "--deep")
    if entitlements:
        cmd += ["--entitlements", entitlements]
    return cmd + [path]


def macos_notarize_commands(dmg: str, profile: str) -> List[List[str]]:
    """``xcrun notarytool store-credentials <profile>`` once, then submit + staple."""
    return [
        ["xcrun", "notarytool", "submit", dmg, "--keychain-profile", profile, "--wait"],
        ["xcrun", "stapler", "staple", dmg],
    ]


def windows_sign_command(path: str, cert: Optional[str] = None, thumbprint: Optional[str] = None,
                         timestamp_url: str = DEFAULT_TIMESTAMP_URL, signtool: str = "signtool") -> List[str]:
    """signtool with a .pfx (password from WINDOWS_SIGN_PASSWORD), a store thumbprint, or /a."""
    cmd = [signtool, "sign", "/fd", "SHA256", "/tr", timestamp_url, "/td", "SHA256"]
    if cert:
        cmd += ["/f", cert]
        password = os.environ.get("WINDOWS_SIGN_PASSWORD")
        if password:
            cmd += ["/p", password]
    elif thumbprint:
        cmd += ["/sha1", thumbprint]
    else:
        cmd += ["/a"]
    return cmd + [path]


def redact(cmd: List[str]) -> str:
    """Printable command without secrets (signtool /p)."""
    out = []
    hide = False
    for part in cmd:
        out.append("****" if hide else part)
        hide = part == "/p"
    return " ".join(out)


def run_commands(commands: List[List[str]]) -> Tuple[bool, str]:
    for cmd in commands:
        if not shutil.which(cmd[0]) and not os.path.isfile(cmd[0]):
            return False, f"{cmd[0]} not found"
        result = subprocess.run(cmd)
        if result.returncode != 0:
            return False, f"failed: {redact(cmd)}"
    return True, ""


def find_signtool() -> Optional[str]:
    return find_sdk_tool("signtool.exe")


# ──────────────────────────────────────────────────────────────────────────────
# Update manifest (read by DesktopBridge.check_update / @lila/desktop)
# ──────────────────────────────────────────────────────────────────────────────
INSTALLER_PLATFORMS = {".msi": "windows", ".exe": "windows", ".dmg": "macos", ".appimage": "linux"}


def sha256_file(path: str) -> str:
    import hashlib

    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_update_manifest(version: str, base_url: str, files: List[str], notes: str = "",
                          previous: Optional[dict] = None) -> dict:
    """``latest.json``: one entry per platform; entries for other platforms of
    the same version are kept, so Windows and macOS CI jobs can each add theirs."""
    import datetime as _dt

    manifest = {"version": version, "notes": notes, "published": _dt.datetime.now(_dt.timezone.utc).isoformat(), "files": {}}
    if previous and str(previous.get("version")) == str(version):
        manifest["files"].update(previous.get("files") or {})
        manifest["notes"] = notes or previous.get("notes", "")
    for path in files:
        key = INSTALLER_PLATFORMS.get(os.path.splitext(path)[1].lower())
        if not key:
            continue
        manifest["files"][key] = {
            "url": f"{base_url.rstrip('/')}/{os.path.basename(path)}",
            "sha256": sha256_file(path),
            "size": os.path.getsize(path),
        }
    return manifest
