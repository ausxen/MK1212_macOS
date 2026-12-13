"""Exercise the native release parser without requiring network access."""
import json
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform == "darwin", "requires Apple Foundation")
class UpdateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.binary = Path(cls.temp.name) / "updates"
        subprocess.run(["xcrun", "clang", "-fobjc-arc", "-framework", "Foundation",
                        "-I", str(ROOT / "src"), "-x", "objective-c", "-", "-o", str(cls.binary)],
                       input=r'''
#import "mk1212_updates.h"
int main(int argc, const char *argv[]) {
    @autoreleasepool {
        NSData *body = [NSFileHandle.fileHandleWithStandardInput readDataToEndOfFile];
        NSDictionary *info = MKReleaseInfo(body, atoi(argv[2]), [NSString stringWithUTF8String:argv[1]]);
        if (info) [NSFileHandle.fileHandleWithStandardOutput writeData:
            [NSJSONSerialization dataWithJSONObject:info options:0 error:NULL]];
    }
}
''', text=True, check=True)

    def release(self, tag, installed="0.8.4", status=200, **fields):
        body = dict(tag_name=tag, draft=False, prerelease=False, assets=[
            dict(name="MK1212-Mac-Launcher.dmg", state="uploaded",
                 browser_download_url="https://example.invalid/wrong.dmg")])
        body.update(fields)
        result = subprocess.check_output([self.binary, installed, str(status)],
                                         input=json.dumps(body).encode())
        return json.loads(result) if result else None

    def test_picker_version_matches_launcher(self):
        versions = [plistlib.loads((ROOT / path).read_bytes())["CFBundleShortVersionString"]
                    for path in ("app/Info.plist", "app/gui/Info.plist")]
        self.assertEqual(versions[0], versions[1])
        self.assertEqual(self.release("v" + versions[0], versions[1])["current"], versions[0])

    def test_equal_or_ahead_has_no_download(self):
        for tag in ("v0.8.4", "0.8.3", "v0.7.99"):
            self.assertNotIn("url", self.release(tag))

    def test_numeric_comparison_and_pinned_download(self):
        for tag in ("v0.8.10", "0.9.0", "v1.0.0"):
            info = self.release(tag)
            self.assertTrue(info["download"])
            self.assertEqual(info["url"], "https://github.com/ausxen/MK1212_macOS/releases/"
                             f"download/{tag}/MK1212-Mac-Launcher.dmg")

    def test_no_installer_falls_back_to_tag(self):
        for assets in (None, [], [{"name": "MK1212-Mac-Launcher.dmg", "state": "starter"}],
                       [{"name": "MK1212-Mac-Launcher.dmg.sha256", "state": "uploaded"}]):
            info = self.release("v0.8.5", assets=assets)
            self.assertNotIn("download", info)
            self.assertEqual(info["url"], "https://github.com/ausxen/MK1212_macOS/releases/tag/v0.8.5")

    def test_failure_never_offers_an_update(self):
        for tag in (None, [], "v0.9.0-rc1", "1.0", "v9.0.0/../../bad", "1.2.3?x", "v1..3"):
            self.assertIsNone(self.release(tag))
        for fields in (dict(status=403), dict(status=429), dict(status=500), dict(draft=True),
                       dict(prerelease=True), dict(installed="unknown")):
            self.assertIsNone(self.release("v9.0.0", **fields))
        self.assertFalse(subprocess.check_output([self.binary, "0.8.4", "200"], input=b"not json"))
