"""Windows PowerShell 5.1 reads a script that has no BOM in the system ANSI code page (GBK on
Chinese Windows). UTF-8 Chinese text then loses string terminators and the file does not parse.
The upload scripts print Chinese messages, so every such script must carry a UTF-8 BOM."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
BOM = b"\xef\xbb\xbf"


class UploadScriptEncodingTests(unittest.TestCase):
    def test_scripts_containing_non_ascii_text_start_with_a_utf8_bom(self):
        scripts = sorted(path for path in ROOT.glob("xiaomi-nas-plugin-*/deploy/*.ps1")
                         if any(byte > 0x7F for byte in path.read_bytes()))
        self.assertTrue(scripts, "no upload script with non-ASCII text was found")
        scripts.append(ROOT / "deploy-plugin-common.ps1")
        for script in scripts:
            with self.subTest(script=script.relative_to(ROOT).as_posix()):
                data = script.read_bytes()
                self.assertTrue(data.startswith(BOM),
                                "Windows PowerShell 5.1 cannot read this file correctly without a UTF-8 BOM")
                data[len(BOM):].decode("utf-8")


if __name__ == "__main__":
    unittest.main()
