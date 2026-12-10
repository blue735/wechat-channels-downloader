"""验证公开安装包的文件边界和与旧安装的兼容性。"""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
ISS_PATH = ROOT / "installer" / "视频号采集器.iss"
BUILD_PATH = ROOT / "build_installer.ps1"


class InstallerSourceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.script = ISS_PATH.read_text(encoding="utf-8-sig")
        cls.build = BUILD_PATH.read_text(encoding="utf-8-sig")

    def test_chinese_files_have_bom_for_windows_compilers(self):
        for path in (ISS_PATH, BUILD_PATH):
            with self.subTest(path=path.name):
                self.assertTrue(path.read_bytes().startswith(b"\xef\xbb\xbf"))

    def test_per_user_upgrade_uses_existing_product_and_path(self):
        for directive in (
            "AppId={{5C1E9B7A-3D2F-4A68-8F1C-B0E4A7D95C31}",
            r"DefaultDirName={localappdata}\{#AppName}",
            "PrivilegesRequired=lowest",
            "UsePreviousAppDir=yes",
            "ArchitecturesAllowed=x64compatible",
        ):
            with self.subTest(directive=directive):
                self.assertIn(directive, self.script)

    def test_only_program_files_and_licenses_are_installed(self):
        sources = re.findall(r'^Source: "([^\"]+)"', self.script, flags=re.MULTILINE)
        self.assertCountEqual(sources, (
            r"{#AppDist}\{#AppExe}",
            r"{#AppDist}\_internal\*",
            r"{#AppDist}\LICENSE.txt",
            r"{#AppDist}\third-party-licenses\*.txt",
        ))
        self.assertNotIn("[InstallDelete]", self.script)
        self.assertNotIn("[UninstallDelete]", self.script)
        self.assertNotIn("[Code]", self.script)

    def test_release_installer_name_matches_client(self):
        from wechat_dl.updater import INSTALLER_FILENAME

        name = INSTALLER_FILENAME.format("{#AppVersion}").removesuffix(".exe")
        self.assertIn(f"OutputBaseFilename={name}", self.script)
        self.assertIn('"/DAppVersion=$version"', self.build)


if __name__ == "__main__":
    unittest.main()
