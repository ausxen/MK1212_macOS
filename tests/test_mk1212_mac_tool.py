#!/usr/bin/env python3

import importlib.util
import argparse
import json
import os
import shutil
import subprocess
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SOURCE = Path(__file__).with_name("mk1212_mac_tool.py")
if not SOURCE.is_file():
    SOURCE = Path(__file__).resolve().parents[1] / "src/mk1212_mac_tool.py"
SPEC = importlib.util.spec_from_file_location("mk1212_mac_tool", SOURCE)
tool = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = tool
SPEC.loader.exec_module(tool)


def dds_header(width, height, mips, fourcc=b"\0\0\0\0", rgb_bits=32, pf_flags=0x41):
    header = bytearray(128)
    header[:4] = b"DDS "
    struct.pack_into("<I", header, 4, 124)
    struct.pack_into("<6I", header, 8, 0xA1007 if mips > 1 else 0x81007,
                     height, width, width * 4, 0, mips if mips > 1 else 0)
    struct.pack_into("<2I", header, 76, 32, pf_flags)
    header[84:88] = fourcc
    struct.pack_into("<I", header, 88, rgb_bits)
    struct.pack_into("<4I", header, 92, 0x00FF0000, 0x0000FF00, 0x000000FF, 0xFF000000)
    struct.pack_into("<I", header, 108, 0x401008 if mips > 1 else 0x1000)
    return bytes(header)


def write_pack(path, members, pack_type=3):
    encoded = [(name.encode("utf-8"), data) for name, data in members]
    index_bytes = sum(4 + len(name) + 1 for name, _ in encoded)
    body = bytearray(struct.pack("<4s5I", b"PFH4", pack_type, 0, 0, len(encoded), index_bytes))
    body.extend(struct.pack("<I", 0))
    for name, data in encoded:
        body.extend(struct.pack("<I", len(data)))
        body.extend(name + b"\0")
    for _, data in encoded:
        body.extend(data)
    path.write_bytes(body)


@unittest.skipUnless(sys.platform == "darwin", "requires macOS architecture tools")
class ArchitectureTests(unittest.TestCase):
    def test_launcher_selects_arm_python_from_rosetta_parent(self):
        probe = subprocess.run(["/usr/bin/arch", "-x86_64", "/bin/zsh", "-c", "true"], capture_output=True)
        if probe.returncode:
            self.skipTest("Rosetta is unavailable")
        native_probe = subprocess.run([
            "/usr/bin/arch", "-x86_64", "/bin/zsh", "-c",
            "for p in /usr/bin/python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do "
            "[[ -x $p ]] && /usr/bin/arch -arm64 $p -c "
            "'import platform,sys; raise SystemExit(sys.version_info < (3,9) or platform.machine() != \"arm64\")' "
            "2>/dev/null && exit 0; done; exit 1"], capture_output=True)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            macos = root / "Test.app/Contents/MacOS"
            resources = root / "Test.app/Contents/Resources"
            macos.mkdir(parents=True)
            resources.mkdir()
            launcher = macos / "Launcher"
            shutil.copyfile(Path(__file__).resolve().parents[1] / "app/launcher", launcher)
            (resources / "mk1212_mac_tool.py").write_text(
                "import platform\nfrom pathlib import Path\n"
                "Path(__file__).with_name('architecture.txt').write_text(platform.machine())\n")
            env = dict(os.environ, HOME=directory)
            subprocess.run(["/usr/bin/arch", "-x86_64", "/bin/zsh", str(launcher)],
                           env=env, check=True, capture_output=True, timeout=30)
            self.assertEqual((resources / "architecture.txt").read_text(), "arm64" if native_probe.returncode == 0 else "x86_64")

    def test_built_converter_loads_and_runs_in_both_python_architectures(self):
        with tempfile.TemporaryDirectory() as directory:
            codec = Path(directory) / "codec.dylib"
            script = Path(__file__).resolve().parents[1] / "scripts/build-dds-codec"
            subprocess.run([str(script), str(codec)], check=True, capture_output=True)
            architectures = subprocess.check_output(["/usr/bin/lipo", "-archs", str(codec)], text=True).split()
            self.assertEqual(set(architectures), {"arm64", "x86_64"})
            program = ("import ctypes,sys; c=ctypes.CDLL(sys.argv[1]); f=c.mk1212_dds_resize; "
                       "f.argtypes=[ctypes.c_void_p,ctypes.c_int,ctypes.c_int,ctypes.c_int,"
                       "ctypes.c_void_p,ctypes.c_int,ctypes.c_int]; f.restype=ctypes.c_int; "
                       "s=ctypes.create_string_buffer(bytes([12,34,56,78])*16); "
                       "d=ctypes.create_string_buffer(16); "
                       "assert f(s,4,4,4,d,2,2)==0 and d.raw==bytes([12,34,56,78])*4")
            for architecture in ("arm64", "x86_64"):
                with self.subTest(architecture=architecture):
                    probe = subprocess.run(["/usr/bin/arch", "-" + architecture, "/usr/bin/python3", "-c", "pass"], capture_output=True)
                    if probe.returncode:
                        continue  # That execution architecture is unavailable on this CI machine.
                    subprocess.run(["/usr/bin/arch", "-" + architecture, "/usr/bin/python3", "-c", program, str(codec)],
                                   check=True, capture_output=True, timeout=30)


class DDSTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.codec_dir = tempfile.TemporaryDirectory()
        codec = Path(cls.codec_dir.name) / "codec.dylib"
        source = Path(__file__).resolve().parents[1] / "src/mk1212_dds_codec.cpp"
        if not source.exists():
            raise unittest.SkipTest("native DDS codec source is unavailable")
        subprocess.run(["c++", "-std=c++17", "-O2", "-shared", "-fPIC", str(source), "-o", str(codec)], check=True, capture_output=True)
        tool._DDS_CODEC_PATH = codec
        tool._DDS_CODEC = None

    @classmethod
    def tearDownClass(cls):
        tool._DDS_CODEC = None
        tool._DDS_CODEC_PATH = None
        cls.codec_dir.cleanup()

    def test_codec_load_error_keeps_cause_without_personal_paths(self):
        tool._DDS_CODEC = None
        with patch.object(tool.ctypes, "CDLL", side_effect=OSError("dlopen(/Users/private/codec.dylib): code signature invalid")):
            with self.assertRaises(tool.ToolError) as error:
                tool.load_dds_codec()
        self.assertIn("code signature invalid", str(error.exception))
        self.assertNotIn("/Users/private", str(error.exception))

    def test_missing_codec_reports_missing_or_inaccessible(self):
        tool._DDS_CODEC = None
        with patch.object(tool, "_DDS_CODEC_PATH", Path(self.codec_dir.name) / "missing.dylib"):
            with self.assertRaisesRegex(tool.ToolError, "missing or inaccessible"):
                tool.load_dds_codec()

    def test_packaged_launch_checks_converter_before_preparing_cache(self):
        args = argparse.Namespace(state_dir=self.codec_dir.name)
        with patch.object(tool, "__file__", "/test/Example.app/Contents/Resources/mk1212_mac_tool.py"), \
             patch.object(tool, "game_running", return_value=False), \
             patch.object(tool, "preflight_launch_executable"), \
             patch.object(tool, "load_dds_codec", side_effect=tool.ToolError("missing converter")), \
             patch.object(tool, "prepare_launch_state") as prepare:
            with self.assertRaisesRegex(tool.ToolError, "missing converter"):
                tool.launch_command(args)
            prepare.assert_not_called()

    def test_reported_texture_dimensions_are_padded_with_complete_mips(self):
        header = dds_header(2048, 2020, 12, b"DXT5", 0, 4)
        info = tool.parse_dds(header)
        source = header + bytes(sum(tool.dds_level_size(info, max(1, 2048 >> i), max(1, 2020 >> i)) for i in range(12)))
        target = tool.parse_dds(dds_header(2048, 2048, 12, b"DXT5", 0, 4))
        result, _ = tool.transform_dds(source, target)
        repaired = tool.parse_dds(result)
        self.assertEqual((repaired.width, repaired.height, repaired.effective_mips), (2048, 2048, 12))
        tool.validate_dds_size(result, repaired)

    def test_dxt_edge_padding_preserves_pixels_and_repeats_last_row(self):
        for fourcc, block_size in ((b"DXT1", 8), (b"DXT3", 16), (b"DXT5", 16)):
            with self.subTest(fourcc=fourcc):
                # Distinct index rows make accidental repetition or damage visible.
                block = bytes(range(block_size))
                raw = block * (16 * 16)
                source = dds_header(64, 63, 7, fourcc, 0, 4)
                info = tool.parse_dds(source)
                sizes = [tool.dds_level_size(info, max(1, 64 >> i), max(1, 63 >> i)) for i in range(7)]
                source += b"".join((block * (size // block_size)) for size in sizes)
                target = tool.parse_dds(dds_header(64, 64, 7, fourcc, 0, 4))
                result, reason = tool.transform_dds(source, target)
                output_info = tool.parse_dds(result)
                output = tool.split_dds_levels(result, output_info)
                self.assertEqual((output_info.width, output_info.height, len(output)), (64, 64, 7))
                self.assertIn("bottom edge extended", reason)
                self.assertEqual(output[0][:-16 * block_size], raw[:-16 * block_size])
                before, after = block, output[0][-block_size:]
                fields = [(4, 4, 8)] if fourcc == b"DXT1" else ([(0, 8, 16), (12, 4, 8)] if fourcc == b"DXT3" else [(2, 6, 12), (12, 4, 8)])
                for offset, size, row_bits in fields:
                    old = int.from_bytes(before[offset:offset + size], "little")
                    new = int.from_bytes(after[offset:offset + size], "little")
                    mask = (1 << row_bits) - 1
                    self.assertEqual(new & ((1 << (3 * row_bits)) - 1), old & ((1 << (3 * row_bits)) - 1))
                    self.assertEqual((new >> (3 * row_bits)) & mask, (old >> (2 * row_bits)) & mask)

    def test_large_and_incomplete_nonuniform_dxt_promotions_are_converted(self):
        for height, mips in ((32, 7), (63, 1)):
            with self.subTest(height=height, mips=mips):
                header = dds_header(64, height, mips, b"DXT5", 0, 4)
                info = tool.parse_dds(header)
                source = header + bytes(sum(tool.dds_level_size(info, max(1, 64 >> i), max(1, height >> i)) for i in range(mips)))
                target = tool.parse_dds(dds_header(64, 64, 7, b"DXT5", 0, 4))
                transformed, _ = tool.transform_dds(source, target)
                info = tool.parse_dds(transformed)
                self.assertEqual((info.width, info.height, info.effective_mips), (64, 64, 7))
                tool.validate_dds_size(transformed, info)

    def test_missing_mips_preserve_original_top_level_in_every_dxt_format(self):
        for fourcc, block in ((b"DXT1", b"\x00\xf8\x00\xf8" + bytes(4)),
                              (b"DXT3", bytes([0xff]) * 8 + b"\x00\xf8\x00\xf8" + bytes(4)),
                              (b"DXT5", b"\xff\xff" + bytes(6) + b"\x00\xf8\x00\xf8" + bytes(4))):
            with self.subTest(format=fourcc):
                header = dds_header(16, 16, 1, fourcc, 0, 4)
                raw = block * 16
                target = tool.parse_dds(dds_header(16, 16, 5, fourcc, 0, 4))
                converted, _ = tool.transform_dds(header + raw, target)
                levels = tool.split_dds_levels(converted, tool.parse_dds(converted))
                self.assertEqual(levels[0], raw)
                self.assertEqual(len(levels), 5)
                # Independently inspect the red RGB565 endpoints of a generated mip.
                color = levels[1][0 if fourcc == b"DXT1" else 8:]
                c0, c1 = struct.unpack_from("<HH", color)
                self.assertGreaterEqual(max(c0 >> 11, c1 >> 11), 30)
                self.assertIn(0xf800, (c0, c1))

    def test_new_conversion_is_used_by_pack_planning_and_overlay(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stock_dir = root / "TotalWarAttilaData/data"
            stock_dir.mkdir(parents=True)
            source_pack = root / "source.pack"
            raw = bytes.fromhex("00f800f800000000") * 8
            source = dds_header(16, 8, 1, b"DXT1", 0, 4) + raw
            original = source_pack
            write_pack(original, [("textures/leaf.dds", source)])
            before = original.read_bytes()
            write_pack(stock_dir / "data.pack", [("textures/leaf.dds", dds_header(32, 32, 6, b"DXT1", 0, 4))], 4)
            plan, _ = tool.plan_compatibility(root, [original])
            self.assertEqual(len(plan[0]["repairs"]), 1)
            overlay = root / "overlay.pack"
            tool.write_overlay(overlay, plan[0]["repairs"], 0)
            _, entries = tool.read_pack(overlay)
            with overlay.open("rb") as stream:
                converted = tool.read_entry(stream, entries[0])
            info = tool.parse_dds(converted)
            self.assertEqual((info.width, info.height, info.effective_mips), (32, 32, 6))
            tool.validate_dds_size(converted, info)
            self.assertEqual(original.read_bytes(), before)

    def test_truncated_compressed_texture_is_refused(self):
        source = dds_header(16, 16, 1, b"DXT5", 0, 4) + bytes(16)
        target = tool.parse_dds(dds_header(32, 32, 6, b"DXT5", 0, 4))
        with self.assertRaisesRegex(tool.ToolError, "truncated"):
            tool.transform_dds(source, target)

    def test_transparent_dxt1_mips_keep_transparency(self):
        block = bytes(4) + bytes([255]) * 4  # BC1 index 3 is transparent.
        source = dds_header(16, 16, 1, b"DXT1", 0, 4) + block * 16
        target = tool.parse_dds(dds_header(16, 16, 5, b"DXT1", 0, 4))
        result, _ = tool.transform_dds(source, target)
        levels = tool.split_dds_levels(result, tool.parse_dds(result))
        self.assertEqual(levels[1][:8], block)

    def test_uniform_alpha_is_preserved_in_generated_dxt5_mips(self):
        block = bytes([128, 128]) + bytes(6) + bytes.fromhex("00f800f800000000")
        source = dds_header(16, 16, 1, b"DXT5", 0, 4) + block * 16
        target = tool.parse_dds(dds_header(16, 16, 5, b"DXT5", 0, 4))
        result, _ = tool.transform_dds(source, target)
        levels = tool.split_dds_levels(result, tool.parse_dds(result))
        self.assertEqual(levels[1][:2], bytes([128, 128]))

    def test_dxt5_to_stock_bgra_preserves_colour_and_alpha(self):
        block = bytes([128, 128]) + bytes(6) + bytes.fromhex("00f800f800000000")
        source = dds_header(4, 4, 1, b"DXT5", 0, 4) + block
        stock = tool.parse_dds(dds_header(4, 4, 3))
        converted, reason = tool.convert_dds_format(source, stock)
        info = tool.parse_dds(converted)
        levels = tool.split_dds_levels(converted, info)
        self.assertEqual((info.fourcc, info.rgb_bits, info.masks), ("", 32, stock.masks))
        self.assertEqual(levels[0], bytes([0, 0, 255, 128]) * 16)
        self.assertEqual(levels[1], bytes([0, 0, 255, 128]) * 4)
        self.assertIn("stock format contract", reason)

    def test_format_conversion_decodes_varied_dxt_colour_and_alpha_indices(self):
        # Literal BC blocks make the expected colors and alpha values
        # independent of the encoder being tested.
        colour_indices = sum((i % 4) << (2 * i) for i in range(16))
        colour = struct.pack("<HHI", 0xf800, 0x001f, colour_indices)
        alpha3 = sum(i << (4 * i) for i in range(16)).to_bytes(8, "little")
        alpha5 = bytes([255, 0]) + sum((i % 8) << (3 * i) for i in range(16)).to_bytes(6, "little")
        cases = ((b"DXT1", colour), (b"DXT3", alpha3 + colour), (b"DXT5", alpha5 + colour))
        expected_colours = ((0, 0, 255), (255, 0, 0), (85, 0, 170), (170, 0, 85))
        expected_alpha5 = (255, 0, 218, 182, 145, 109, 72, 36)
        for fourcc, block in cases:
            with self.subTest(format=fourcc):
                source = dds_header(4, 4, 1, fourcc, 0, 4) + block
                converted, _ = tool.convert_dds_format(source, tool.parse_dds(dds_header(4, 4, 3)))
                raw = tool.split_dds_levels(converted, tool.parse_dds(converted))[0]
                for i in range(16):
                    alpha = 255 if fourcc == b"DXT1" else (i * 17 if fourcc == b"DXT3" else expected_alpha5[i % 8])
                    self.assertEqual(tuple(raw[i * 4:i * 4 + 4]), expected_colours[i % 4] + (alpha,))

    def test_bc1_stock_matches_opaque_bgra_and_preserves_translucent_bgra(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stock_dir = root / "TotalWarAttilaData/data"
            stock_dir.mkdir(parents=True)
            pack = root / "source.pack"
            pixels = bytes([0, 0, 255, 255, 255, 0, 0, 255]) * 8
            source = dds_header(4, 4, 1) + pixels
            write_pack(pack, [("a.dds", source), ("b.dds", source[:-1] + bytes([128]))])
            stock = dds_header(4, 4, 3, b"DXT1", 0, 4) + bytes(24)
            write_pack(stock_dir / "data.pack", [("a.dds", stock), ("b.dds", stock)], 4)
            plan, _ = tool.plan_compatibility(root, [pack])
            opaque, translucent = [r["data"] for r in plan[0]["repairs"]]
            info = tool.parse_dds(opaque)
            self.assertEqual((info.fourcc, info.effective_mips, len(opaque)), ("DXT1", 3, len(stock)))
            decoded, _ = tool.convert_dds_format(opaque, tool.parse_dds(source))
            self.assertEqual(decoded[128:192], pixels)
            info = tool.parse_dds(translucent)
            self.assertEqual((info.fourcc, info.rgb_bits, info.effective_mips), ("", 32, 3))
            self.assertEqual(info.masks, tool.parse_dds(source).masks)
            levels = tool.split_dds_levels(translucent, info)
            self.assertEqual([len(level) for level in levels], [64, 16, 4])
            self.assertEqual(levels[0], pixels[:-1] + bytes([128]))

    def test_opaque_bc1_requires_matching_dimensions_and_all_authored_levels(self):
        source = dds_header(4, 4, 2) + bytes([1, 2, 3, 255]) * 20
        info = tool.parse_dds(source)
        stock = tool.parse_dds(dds_header(4, 4, 3, b"DXT1", 0, 4))
        self.assertTrue(tool.needs_bc1_opaque(source, info, stock))
        for alpha in (0, 127, 254):
            self.assertFalse(tool.needs_bc1_opaque(source[:-1] + bytes([alpha]), info, stock))
        larger = tool.parse_dds(dds_header(8, 8, 4, b"DXT1", 0, 4))
        self.assertFalse(tool.needs_bc1_opaque(source, info, larger))
        self.assertFalse(tool.needs_bc1_opaque(source, info, tool.replace(stock, mip_count=2)))
        with self.assertRaisesRegex(tool.ToolError, "truncated"):
            tool.needs_bc1_opaque(source[:-1], info, stock)

    def test_settlement_strip_uses_exact_authored_levels_and_stock_count(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "TotalWarAttilaData/data"
            folder.mkdir(parents=True)
            key = "unseen/future_pack/example_gloss_map.dds"
            header = dds_header(16, 128, 8, b"DXT1", 0, 4)
            info = tool.parse_dds(header)
            levels = [bytes([i]) * tool.dds_level_size(info, max(1, 16 >> i), 128 >> i)
                      for i in range(8)]
            stock = dds_header(4, 32, 5, b"DXT1", 0, 4) + bytes(sum(map(len, levels[2:7])))
            write_pack(folder / "data.pack", [(k, stock) for k in tool.material_keys(key)], 4)
            pack = root / "mod.pack"
            write_pack(pack, [(key, header + b"".join(levels))])
            before = pack.read_bytes()
            plan, _ = tool.plan_compatibility(root, [pack])
            output = plan[0]["repairs"][0]["data"]
            result = tool.parse_dds(output)
            self.assertEqual((result.width, result.height, result.pitch_or_linear), (4, 32, 64))
            self.assertEqual(tool.split_dds_levels(output, result), levels[2:7])
            self.assertEqual(pack.read_bytes(), before)

    def test_settlement_strip_generates_missing_levels_and_rejects_truncation(self):
        source = dds_header(32, 256, 1, b"DXT5", 0, 4) + (bytes([128])*2 + bytes(14))*512
        info = tool.parse_dds(source)
        stock = tool.parse_dds(dds_header(4, 32, 6, b"DXT5", 0, 4))
        key = "rigidmodels/campaign/settlements/textures/new_normal.dds"
        contracts = {k: stock for k in tool.material_keys(key)}
        self.assertEqual(tool.atlas_offset(key, info, stock, contracts), 3)
        result, _ = tool.fit_atlas(source, info, stock, 3)
        levels = tool.split_dds_levels(result, tool.parse_dds(result))
        self.assertEqual(len(levels), 6)
        self.assertTrue(all(level[:2] == bytes([128,128]) for level in levels))
        with self.assertRaisesRegex(tool.ToolError, "truncated"):
            tool.fit_atlas(source[:-1], info, stock, 3)
        for other in [tool.replace(stock, height=16), tool.replace(stock, fourcc="DXT1"),
                      tool.replace(stock, width=4, height=4)]:
            self.assertEqual(tool.atlas_offset(key, info, other, contracts), 0)
        self.assertEqual(tool.atlas_offset("ui/new_normal.dds", info, stock, contracts), 0)

    def test_binary_cutout_repair_matches_stock_and_preserves_mask(self):
        colour = bytes.fromhex("00f800f800000000")
        stock = dds_header(4, 4, 3, b"DXT1", 0, 4) + bytes(24)
        for fmt, alpha in [(b"DXT3", bytes([0xf0])*8),
                           (b"DXT5", bytes([0,255]) + sum((i%2) << (3*i) for i in range(16)).to_bytes(6, "little"))]:
            with self.subTest(fmt=fmt), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                folder = root / "TotalWarAttilaData/data"
                folder.mkdir(parents=True)
                source = dds_header(4, 4, 1, fmt, 0, 4) + alpha + colour
                write_pack(root / "mod.pack", [("mask.dds", source)])
                write_pack(folder / "data.pack", [("mask.dds", stock)], 4)
                plan, _ = tool.plan_compatibility(root, [root / "mod.pack"])
                result = plan[0]["repairs"][0]["data"]
                self.assertEqual(tool.parse_dds(result).fourcc, "DXT1")
                self.assertEqual(len(result), len(stock))
                decoded, _ = tool.convert_dds_format(result, tool.parse_dds(dds_header(4,4,3)))
                self.assertEqual(decoded[131:192:4], bytes([0,255])*8)

    def test_bc1_accepts_opaque_and_rejects_graded_lower_mip(self):
        target = tool.parse_dds(dds_header(4,4,3,b"DXT1",0,4))
        header = dds_header(4,4,2,b"DXT3",0,4)
        opaque = bytes([255])*8 + bytes(8)
        binary = bytes([0xf0])*8 + bytes(8)
        graded = bytes([0x88])*8 + bytes(8)
        self.assertTrue(tool.needs_bc1_compressed(header + opaque * 2, tool.parse_dds(header), target))
        for blocks in [binary + graded, graded + binary]:
            self.assertFalse(tool.needs_bc1_compressed(header + blocks, tool.parse_dds(header), target))

    def test_priority_and_opaque_rule_for_unseen_paths_and_complete_chains(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "TotalWarAttilaData/data"
            folder.mkdir(parents=True)
            key = "future/arbitrary.dds"
            stock = dds_header(4,4,3,b"DXT1",0,4) + bytes(24)
            write_pack(folder / "data.pack", [(key, stock)], 4)
            packs = [root / "high.pack", root / "low.pack"]
            for n, pack in enumerate(packs):
                block = bytes([255,255]) + bytes(6) + struct.pack("<HHI", 0xf800 >> n, 0, 0)
                write_pack(pack, [(key.upper() if n else key, dds_header(4,4,3,b"DXT5",0,4) + block*3)])
            for order in (packs, packs[::-1]):
                plan, _ = tool.plan_compatibility(root, order)
                self.assertEqual(plan[0]["source"], order[0])
                self.assertEqual(plan[1]["dds_audit"]["shadowed"], 1)
                for item in plan:
                    repair = item["repairs"][0]
                    self.assertEqual(repair["winning_order"], 1)
                    self.assertEqual(tool.parse_dds(repair["data"]).fourcc, "DXT1")
                self.assertNotEqual(plan[0]["repairs"][0]["data"], plan[1]["repairs"][0]["data"])

    def test_validator_rejects_pitch_truncation_and_wrong_channels(self):
        data = dds_header(4,4,3,b"DXT1",0,4) + bytes(24)
        info = tool.parse_dds(data)
        good = tool.patch_dds_header(data,4,4,3,8) + data[128:]
        tool.validate_repair(good, info, info)
        for bad in (data, good[:-1]):
            with self.assertRaises(tool.ToolError):
                tool.validate_repair(bad, info, info)
        with self.assertRaises(tool.ToolError):
            tool.validate_repair(good, info, tool.replace(info, fourcc="DXT5"))

    def test_luminance_storage_and_bgra_reorder(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "TotalWarAttilaData/data"
            folder.mkdir(parents=True)
            lum = bytearray(dds_header(4,4,3,bytes(4),8,0x20000))
            struct.pack_into("<4I", lum, 92, 255,0,0,0)
            write_pack(folder / "data.pack", [("a.dds", lum + bytes(21)),
                       ("b.dds", dds_header(4,4,3) + bytes(84))], 4)
            rgba = bytearray(dds_header(4,4,3))
            struct.pack_into("<4I", rgba, 92, 255,65280,16711680,4278190080)
            write_pack(root / "mod.pack", [("a.dds", dds_header(4,4,1,b"DXT5",0,4) + bytes(16)),
                       ("b.dds", rgba + bytes([1,2,3,4])*21)])
            plan, _ = tool.plan_compatibility(root, [root / "mod.pack"])
            a,b = plan[0]["repairs"]
            self.assertEqual(tool.parse_dds(a["data"]).fourcc, "DXT5")
            self.assertEqual(b["data"][128:], bytes([3,2,1,4])*21)

    def test_truncated_matching_override_is_refused_even_without_conversion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "TotalWarAttilaData/data"
            folder.mkdir(parents=True)
            data = dds_header(4,4,3,b"DXT1",0,4) + bytes(24)
            write_pack(folder / "data.pack", [("same.dds", data)], 4)
            write_pack(root / "mod.pack", [("same.dds", data[:-1])])
            with self.assertRaisesRegex(tool.ToolError, "truncated DDS"):
                tool.plan_compatibility(root, [root / "mod.pack"])

    def test_source_change_during_build_cannot_publish_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "mod.pack"
            write_pack(path, [("new.lua", b"-- first")])
            records = [tool.source_record(path, 3)]
            def progress(message):
                if message.startswith("Cloning pack"):
                    os.utime(path, ns=(records[0]["mtime_ns"], records[0]["mtime_ns"] - 1000000000))
            with self.assertRaisesRegex(tool.ToolError, "changed during cache preparation"):
                tool.build_profile_cache(root / "state", root, records, progress=progress)
            self.assertFalse(list((root / "TotalWarAttilaData/.mk1212-cache/profiles").iterdir()))

    def test_bc1_four_colour_block_preserved_and_normal_flag_not_invented(self):
        block = struct.pack("<HHI", 0xf800, 0x001f, 0xe4e4e4e4)
        source = dds_header(4, 4, 1, b"DXT1", 0, 4) + block
        stock = tool.parse_dds(dds_header(4, 4, 3, b"DXT5", 0, 0x80000004))
        output, _ = tool.convert_dds_format(source, stock)
        self.assertEqual(output[136:144], block)
        self.assertEqual(tool.parse_dds(output).pf_flags, 4)

    def test_missing_mips_filter_before_compression(self):
        # The 2x2 mip cannot represent all four colors in a single BC1 block.
        colours = [bytes(c) for c in [(0,0,255,255), (255,0,0,255),
                                      (0,255,0,255), (255,255,255,255)]]
        pixels = b"".join(colours[(y//2)*2+x//2] for y in range(4) for x in range(4))
        source = dds_header(4, 4, 1) + pixels
        target = tool.parse_dds(dds_header(4, 4, 3, b"DXT1", 0, 4))
        output, _ = tool.convert_dds_format(source, target)
        decoded, _ = tool.convert_dds_format(output, tool.parse_dds(source))
        for channel in decoded[-4:-1]:
            self.assertLessEqual(abs(channel - 128), 5)

    def test_dxt1_to_stock_dxt5_preserves_transparency(self):
        block = bytes(4) + bytes([255]) * 4
        source = dds_header(4, 4, 1, b"DXT1", 0, 4) + block
        stock = tool.parse_dds(dds_header(4, 4, 3, b"DXT5", 0, 4))
        converted, _ = tool.convert_dds_format(source, stock)
        info = tool.parse_dds(converted)
        self.assertEqual(info.fourcc, "DXT5")
        for level in tool.split_dds_levels(converted, info):
            self.assertEqual(level[:2], bytes(2))

    def test_format_contract_repair_is_planned_for_same_size_mips(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stock_dir = root / "TotalWarAttilaData/data"
            stock_dir.mkdir(parents=True)
            pack = root / "source.pack"
            block = bytes.fromhex("00f800f800000000")
            source = dds_header(4, 4, 3, b"DXT1", 0, 4) + block * 3
            write_pack(pack, [("textures/example.dds", source)])
            stock = dds_header(4, 4, 3, b"DXT5", 0, 4) + bytes(48)
            write_pack(stock_dir / "data.pack", [("textures/example.dds", stock)], 4)
            before = pack.read_bytes()
            plan, _ = tool.plan_compatibility(root, [pack])
            self.assertEqual(len(plan[0]["repairs"]), 1)
            repaired = plan[0]["repairs"][0]["data"]
            self.assertEqual(tool.parse_dds(repaired).fourcc, "DXT5")
            self.assertEqual(pack.read_bytes(), before)

    def test_format_contract_checks_row_size_and_lower_mips(self):
        for width, height, stock_width, stock_height in ((8, 16, 8, 8), (8, 8, 4, 4)):
            with self.subTest(source=(width, height), stock=(stock_width, stock_height)), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                stock_dir = root / "TotalWarAttilaData/data"
                stock_dir.mkdir(parents=True)
                header = dds_header(width, height, max(width, height).bit_length(), b"DXT1", 0, 4)
                info = tool.parse_dds(header)
                source = header + bytes(sum(tool.dds_level_size(info, max(1, width >> i), max(1, height >> i)) for i in range(info.effective_mips)))
                stock_header = dds_header(stock_width, stock_height, max(stock_width, stock_height).bit_length(), b"DXT5", 0, 4)
                stock_info = tool.parse_dds(stock_header)
                stock = stock_header + bytes(sum(tool.dds_level_size(stock_info, max(1, stock_width >> i), max(1, stock_height >> i)) for i in range(stock_info.effective_mips)))
                pack = root / "source.pack"
                write_pack(pack, [("textures/example.dds", source)])
                write_pack(stock_dir / "data.pack", [("textures/example.dds", stock)], 4)
                plan, _ = tool.plan_compatibility(root, [pack])
                self.assertEqual(len(plan[0]["repairs"]), 1)
                self.assertEqual(tool.parse_dds(plan[0]["repairs"][0]["data"]).fourcc, "DXT5")

    def test_format_conversion_refuses_unknown_stock_channel_masks(self):
        block = bytes([128, 128]) + bytes(6) + bytes.fromhex("00f800f800000000")
        source = dds_header(4, 4, 1, b"DXT5", 0, 4) + block
        header = bytearray(dds_header(4, 4, 3))
        struct.pack_into("<I", header, 104, 0)
        with self.assertRaisesRegex(tool.ToolError, "unsupported DDS pixel layout"):
            tool.convert_dds_format(source, tool.parse_dds(header))

    def test_promoted_missing_mips_preserve_existing_matching_level(self):
        block = bytes.fromhex("00f800f800000000")
        source = dds_header(16, 16, 1, b"DXT1", 0, 4) + block * 16
        target = tool.parse_dds(dds_header(32, 32, 6, b"DXT1", 0, 4))
        result, _ = tool.transform_dds(source, target)
        levels = tool.split_dds_levels(result, tool.parse_dds(result))
        self.assertEqual(levels[1], block * 16)

    def test_nonuniform_rgba_promotion_updates_pitch(self):
        source = dds_header(3, 2, 1) + bytes([10, 20, 30, 40]) * 6
        target = tool.parse_dds(dds_header(6, 5, 3))
        result, _ = tool.transform_dds(source, target)
        info = tool.parse_dds(result)
        self.assertEqual((info.width, info.height, info.pitch_or_linear), (6, 5, 120))
        self.assertEqual(tool.split_dds_levels(result, info)[0], bytes([10, 20, 30, 40]) * 30)

    def test_uncompressed_header_uses_declared_pitch_or_linear_size(self):
        for flags, expected in ((0x81007, 8 * 4 * 4), (0x100f, 8 * 4)):
            with self.subTest(flags=flags):
                header = bytearray(dds_header(8, 4, 1))
                struct.pack_into("<I", header, 8, flags)
                source = bytes(header) + bytes(8 * 4 * 4)
                target = tool.parse_dds(dds_header(8, 4, 4))
                result, _ = tool.transform_dds(source, target)
                info = tool.parse_dds(result)
                self.assertEqual(info.pitch_or_linear, expected)
                self.assertEqual(info.flags & (0x8 | 0x80000), flags & (0x8 | 0x80000))

    def test_odd_dimensions_can_be_promoted_and_generated(self):
        header = dds_header(5, 3, 1, b"DXT5", 0, 4)
        source = header + bytes(32)
        target = tool.parse_dds(dds_header(10, 6, 4, b"DXT5", 0, 4))
        converted, _ = tool.transform_dds(source, target)
        info = tool.parse_dds(converted)
        self.assertEqual((info.width, info.height, info.effective_mips), (10, 6, 4))
        tool.validate_dds_size(converted, info)

    def test_invalid_mip_count_is_refused(self):
        source = dds_header(4, 4, 9, b"DXT1", 0, 4) + bytes(72)
        target = tool.parse_dds(dds_header(8, 8, 4, b"DXT1", 0, 4))
        with self.assertRaisesRegex(tool.ToolError, "invalid DDS mip count"):
            tool.transform_dds(source, target)

    def test_cubemap_and_volume_contracts_are_refused(self):
        source = dds_header(4, 4, 1, b"DXT1", 0, 4) + bytes(8)
        for flags in (0x200, 0x200000):
            with self.subTest(flags=flags):
                header = bytearray(dds_header(8, 8, 4, b"DXT1", 0, 4))
                struct.pack_into("<I", header, 112, flags)
                with self.assertRaisesRegex(tool.ToolError, "cubemap/volume"):
                    tool.transform_dds(source, tool.parse_dds(header))

    def test_uncompressed_missing_mips_are_synthesized(self):
        width, height = 8, 4
        raw = bytes((i % 251 for i in range(width * height * 4)))
        source = dds_header(width, height, 1) + raw
        lower_data = dds_header(width, height, 4) + raw + bytes(4 * 2 * 4 + 2 * 1 * 4 + 1 * 1 * 4)
        lower = tool.parse_dds(lower_data)
        transformed, reason = tool.transform_dds(source, lower)
        info = tool.parse_dds(transformed)
        self.assertEqual((info.width, info.height, info.mip_count), (8, 4, 4))
        self.assertEqual(tool.split_dds_levels(transformed, info)[0], raw)
        self.assertIn("1 mips -> 8x4/4", reason)

    def test_dxt1_two_x_promotion_can_fill_final_block_mips(self):
        source_block = b"\x00\x00\xff\xff" + (0xE4E4E4E4).to_bytes(4, "little")
        source = dds_header(4, 4, 1, b"DXT1", 0, 0x4) + source_block
        lower = tool.parse_dds(dds_header(8, 8, 4, b"DXT1", 0, 0x4) + bytes(32 + 8 + 8 + 8))
        transformed, _ = tool.transform_dds(source, lower)
        info = tool.parse_dds(transformed)
        self.assertEqual((info.width, info.height, info.mip_count), (8, 8, 4))

    def test_real_dxt1_chain_can_be_promoted(self):
        # A complete 4x4 chain has three 8-byte BC1 levels.
        block = b"\x00\x00\xff\xff" + (0xE4E4E4E4).to_bytes(4, "little")
        source = dds_header(4, 4, 3, b"DXT1", 0, 0x4) + block * 3
        lower = tool.parse_dds(dds_header(8, 8, 4, b"DXT1", 0, 0x4) + bytes(56))
        transformed, _ = tool.transform_dds(source, lower)
        info = tool.parse_dds(transformed)
        levels = tool.split_dds_levels(transformed, info)
        self.assertEqual((info.width, info.height, info.mip_count), (8, 8, 4))
        self.assertEqual(levels[1:], [block, block, block])


class ManifestTests(unittest.TestCase):
    def test_manifest_preserves_no_final_newline(self):
        raw = b"a.pack\t1\nb.pack\t2"
        updated = tool.replace_manifest_entries(raw, {"a.pack"}, [("c.pack", 3)])
        self.assertEqual(updated, b"b.pack\t2\nc.pack\t3")
        self.assertFalse(updated.endswith(b"\n"))


class LoadOrderTests(unittest.TestCase):
    def test_explicit_order_preserves_names_and_comments(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "order.txt"
            path.write_text("# highest listed first\nTweaks.pack\n\nSmoke.pack\n", encoding="utf-8")
            self.assertEqual(tool.load_order_names(path), ["Tweaks.pack", "Smoke.pack"])

    def test_explicit_order_rejects_duplicates(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "order.txt"
            path.write_text("Smoke.pack\nsmoke.PACK\n", encoding="utf-8")
            with self.assertRaises(tool.ToolError):
                tool.load_order_names(path)


class TransientProfileTests(unittest.TestCase):
    def test_new_submod_combination_uses_visible_progress(self):
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            done_path = state_dir / "done.json"
            state = {
                "game_root": directory,
                "source_packs": [{"name": "one.pack", "path": "/one.pack"}],
                "profiles": {},
            }
            expected = {"key": "prepared-profile"}
            with patch.object(tool, "profile_key", return_value="new-key"), \
                 patch.object(tool, "start_rebuild_progress_window", return_value=done_path), \
                 patch.object(tool, "ensure_profile", return_value=expected) as prepare, \
                 patch.object(tool.time, "sleep"):
                profile = tool.ensure_profile_with_progress(
                    state_dir, state, ["one.pack"],
                )

            self.assertIs(profile, expected)
            self.assertIsNotNone(prepare.call_args.kwargs["progress"])
            self.assertEqual(json.loads(done_path.read_text())["status"], "success")

    def test_fresh_launch_prepares_state_with_visible_progress(self):
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            done_path = state_dir / "done.json"

            def fake_install(args):
                tool.save_json(Path(args.state_dir) / "state.json", {"status": "prepared"})

            args = argparse.Namespace(game_root=None)
            with patch.object(tool, "start_rebuild_progress_window", return_value=done_path), \
                 patch.object(tool, "install_command", side_effect=fake_install), \
                 patch.object(tool.time, "sleep"):
                state = tool.prepare_launch_state(args, state_dir)

            self.assertEqual(state["status"], "prepared")
            self.assertEqual(json.loads(done_path.read_text())["status"], "success")

    def test_uninstall_is_idempotent_after_cache_was_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            tool.save_json(state_dir / "state.json", {"status": "uninstalled"})
            with patch.object(tool, "game_running", return_value=False):
                tool.uninstall_command(argparse.Namespace(state_dir=str(state_dir)))

    def missing_cache_state(self, root):
        game_data = root / "TotalWarAttilaData"
        data_root = game_data / "data"
        data_root.mkdir(parents=True)
        manifest = game_data / "feral/en/manifest.txt"
        manifest.parent.mkdir(parents=True)
        manifest.write_bytes(b"vanilla.pack\t123\n")
        return {
            "status": "prepared", "profile": "mk1212", "game_root": str(root),
            "data_root": str(data_root), "manifest": str(manifest),
            "cache_root": str(game_data / ".mk1212-cache"),
            "profiles": {"old": {"files": [{"relative_path": "old.lua"}]}},
            "source_packs": [{"name": name, "optional": True}
                             for name in ("one.pack", "two.pack")],
            "optional_load_order": ["two.pack", "one.pack"],
            "selected_optional_packs": ["two.pack"],
        }

    def test_launch_rebuilds_missing_cache_and_preserves_optional_choices(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            state = self.missing_cache_state(root)
            tool.save_json(state_dir / "state.json", state)
            done_path = state_dir / "done.json"

            def install(args):
                self.assertEqual(args.game_root, str(root))
                self.assertEqual(args.profile, "mk1212")
                tool.save_json(state_dir / "state.json", {
                    "status": "prepared", "profiles": {},
                    "source_packs": state["source_packs"] + [{"name": "new.pack", "optional": True}],
                    "optional_load_order": ["one.pack", "two.pack", "new.pack"],
                    "selected_optional_packs": ["one.pack", "two.pack", "new.pack"],
                })

            with patch.object(tool, "game_running", return_value=False), \
                 patch.object(tool, "start_rebuild_progress_window", return_value=done_path), \
                 patch.object(tool, "report_rebuild_progress"), \
                 patch.object(tool, "install_command", side_effect=install), \
                 patch.object(tool.time, "sleep"):
                recovered = tool.prepare_launch_state(argparse.Namespace(game_root=None), state_dir)
            self.assertEqual(recovered["optional_load_order"], ["two.pack", "one.pack", "new.pack"])
            self.assertEqual(recovered["selected_optional_packs"], ["two.pack"])
            self.assertEqual(tool.load_state(state_dir), recovered)

    def test_uninstall_accepts_missing_cache_only_with_inactive_live_tree(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            state = self.missing_cache_state(root)
            tool.save_json(state_dir / "state.json", state)
            manifest = Path(state["manifest"])
            clean_manifest = manifest.read_bytes()
            leftover = Path(state["data_root"]) / "old.lua"
            leftover.write_text("return nil")
            with patch.object(tool, "game_running", return_value=False):
                args = argparse.Namespace(state_dir=str(state_dir))
                with self.assertRaisesRegex(tool.ToolError, "compatibility files are active"):
                    tool.uninstall_command(args)
                self.assertEqual(tool.load_state(state_dir)["status"], "prepared")
                self.assertTrue(leftover.exists())
                leftover.unlink()
                tool.uninstall_command(args)
                tool.uninstall_command(args)
            self.assertEqual(tool.load_state(state_dir)["status"], "uninstalled")
            self.assertEqual(manifest.read_bytes(), clean_manifest)
            self.assertFalse(Path(state["cache_root"]).exists())

    def test_native_picker_returns_drag_order_and_selection(self):
        state = {
            "source_packs": [
                {"name": "one.pack", "optional": True},
                {"name": "two.pack", "optional": True},
            ],
            "selected_optional_packs": ["one.pack"],
        }
        returned = json.dumps({
            "action": "confirm", "selected": ["two.pack"],
            "order": ["two.pack", "one.pack"],
        })
        with patch.object(tool, "launcher_gui_path", return_value=Path("/tmp/gui")), \
             patch.object(tool.subprocess, "run",
                          return_value=tool.subprocess.CompletedProcess([], 0, returned, "")) as run:
            choice = tool.choose_optional_packs(state, "Launch")
        self.assertEqual(choice, {
            "action": "confirm", "selected": ["two.pack"],
            "order": ["two.pack", "one.pack"],
        })
        config = json.loads(run.call_args.args[0][1])
        self.assertEqual([item["name"] for item in config["items"]], ["one.pack", "two.pack"])
        self.assertIn("Do not enable any mods", config["helpText"])

    def test_rebuild_clears_nonempty_cache_including_interrupted_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = self.missing_cache_state(root)
            cache = Path(state["cache_root"])
            (cache / "profiles/.interrupted").mkdir(parents=True)
            (cache / "profiles/.interrupted/large.pack").write_bytes(b"old output")
            (cache / "leftover").write_text("old")
            state_dir = root / "state"
            with patch.object(tool, "game_running", return_value=False), \
                 patch.object(tool, "report_rebuild_progress"), \
                 patch.object(tool, "rebuild_profiles_for_current_sources") as rebuild:
                tool.force_rebuild_profile_cache(state_dir, state)
            self.assertFalse(cache.exists())
            self.assertEqual(state["profiles"], {})
            self.assertEqual(state["selected_optional_packs"], ["two.pack"])
            rebuild.assert_called_once_with(state_dir, state)

    def test_damaged_cache_is_rebuilt_with_visible_progress(self):
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            state = {"profiles": {"bad": {"files": []}}}
            done = state_dir / "done.json"
            with patch.object(tool, "verify_profile", return_value=["missing Lua file"]), \
                 patch.object(tool, "start_rebuild_progress_window", return_value=done), \
                 patch.object(tool, "force_rebuild_profile_cache") as rebuild, \
                 patch.object(tool.time, "sleep"):
                tool.repair_incomplete_cache(state_dir, state)
            rebuild.assert_called_once_with(state_dir, state)
            self.assertEqual(json.loads(done.read_text())["status"], "success")

    def test_picker_is_reachable_before_cache_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            state = {"status": "prepared", "game_root": directory}
            args = argparse.Namespace(state_dir=directory, core_only=False, no_picker=False)
            with patch.object(tool, "game_running", return_value=False), \
                 patch.object(tool, "preflight_launch_executable"), \
                 patch.object(tool, "prepare_launch_state", return_value=state), \
                 patch.object(tool, "recover_stale_activation"), \
                 patch.object(tool, "validate_supported_game_executable", return_value=(Path("/game"), "hash")), \
                 patch.object(tool, "refresh_optional_sources"), \
                 patch.object(tool, "choose_with_cache_actions", return_value=None) as picker, \
                 patch.object(tool, "verify_command") as verify:
                tool.launch_command(args)
            picker.assert_called_once()
            verify.assert_not_called()

    def test_valid_cache_does_not_trigger_repair(self):
        with patch.object(tool, "verify_profile", return_value=[]), \
             patch.object(tool, "force_rebuild_profile_cache") as rebuild:
            tool.repair_incomplete_cache(Path("/unused"), {"profiles": {"good": {}}})
        rebuild.assert_not_called()

    def test_rebuild_twice_writes_verified_cache_over_existing_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = self.missing_cache_state(root)
            state.update(source_packs=[], profiles={}, optional_load_order=[],
                         selected_optional_packs=[])
            cache = Path(state["cache_root"])
            cache.mkdir()
            (cache / "stale.pack").write_bytes(b"stale")
            with patch.object(tool, "game_running", return_value=False), \
                 patch.object(tool, "report_rebuild_progress"), \
                 patch.object(tool, "plan_compatibility", return_value=([], {})):
                for _ in range(2):
                    tool.force_rebuild_profile_cache(root / "state", state)
                    profile = state["profiles"][state["default_profile_key"]]
                    self.assertEqual(tool.verify_profile(profile), [])
            self.assertFalse((cache / "stale.pack").exists())

    def test_clear_cache_is_repeatable_and_preserves_external_symlink_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = self.missing_cache_state(root)
            cache = Path(state["cache_root"])
            cache.mkdir()
            outside = root / "Workshop.pack"
            outside.write_bytes(b"original")
            (cache / "link").symlink_to(outside)
            with patch.object(tool, "game_running", return_value=False):
                tool.clear_profile_cache(root / "state", state)
                tool.clear_profile_cache(root / "state", state)
            self.assertEqual(outside.read_bytes(), b"original")
            self.assertFalse(cache.exists())

    def test_clear_refuses_active_game_or_symlinked_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = self.missing_cache_state(root)
            cache = Path(state["cache_root"])
            cache.mkdir()
            with patch.object(tool, "game_running", return_value=True):
                with self.assertRaises(tool.ToolError):
                    tool.clear_profile_cache(root / "state", state)
            cache.rmdir()
            cache.symlink_to(root, target_is_directory=True)
            with patch.object(tool, "game_running", return_value=False):
                with self.assertRaises(tool.ToolError):
                    tool.force_rebuild_profile_cache(root / "state", state)

    def test_nested_gui_app_is_detected_from_its_executable(self):
        executable = Path("/tmp/MK1212 Launcher UI.app/Contents/MacOS/mk1212-launcher-gui")
        self.assertEqual(tool.launcher_gui_app(executable),
                         Path("/tmp/MK1212 Launcher UI.app"))
        self.assertIsNone(tool.launcher_gui_app(Path("/tmp/mk1212-launcher-gui")))

    def test_progress_window_receives_status_and_done_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            with patch.object(tool, "launcher_gui_path", return_value=Path("/tmp/gui")), \
                 patch.object(tool.subprocess, "Popen") as popen:
                done_path = tool.start_rebuild_progress_window(state_dir)
            config = json.loads((state_dir / "rebuild-progress-ui-config.json").read_text())
            self.assertEqual(config["mode"], "progress")
            self.assertEqual(config["progressPath"], str(state_dir / "rebuild-progress.json"))
            self.assertEqual(config["donePath"], str(done_path))
            popen.assert_called_once()

    def test_progress_reporting_never_posts_system_notification(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(tool.Path, "home", return_value=root), \
                 patch.object(tool.subprocess, "run") as run:
                tool.report_rebuild_progress(root / "state", "Preparing", notify=True)
            run.assert_not_called()
            self.assertTrue((root / "state/rebuild-progress.json").is_file())

    def test_supported_executable_passes_launch_preflight(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            game_root = root / "game"
            executable = game_root / tool.EXECUTABLE_RELATIVE
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"supported executable fixture")
            state_dir = root / "state"
            tool.save_json(state_dir / "state.json", {
                "status": "prepared", "game_root": str(game_root),
            })
            args = argparse.Namespace(game_root=None)
            with patch.object(
                tool, "sha256_path", return_value=tool.SUPPORTED_RUNTIME_EXECUTABLE_SHA256
            ):
                detected_path, digest = tool.preflight_launch_executable(args, state_dir)
            self.assertEqual(detected_path, executable.resolve())
            self.assertEqual(digest, tool.SUPPORTED_RUNTIME_EXECUTABLE_SHA256)

    def test_unknown_executable_hash_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            game_root = Path(directory)
            executable = game_root / tool.EXECUTABLE_RELATIVE
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"unknown executable fixture")
            with patch.object(tool, "sha256_path", return_value="f" * 64):
                with self.assertRaises(tool.UnsupportedGameExecutableError) as raised:
                    tool.validate_supported_game_executable(game_root)
            self.assertEqual(raised.exception.path, executable)
            self.assertEqual(raised.exception.detected_sha256, "f" * 64)

    def test_unsupported_executable_stops_before_setup_activation_or_launch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            game_root = root / "game"
            executable = game_root / tool.EXECUTABLE_RELATIVE
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"updated executable fixture")
            state_dir = root / "state"
            tool.save_json(state_dir / "state.json", {
                "status": "prepared", "game_root": str(game_root),
            })
            args = argparse.Namespace(
                state_dir=str(state_dir), game_root=None,
                core_only=False, no_picker=False,
            )
            with patch.object(tool, "game_running", return_value=False), \
                 patch.object(tool, "sha256_path", return_value="e" * 64), \
                 patch.object(tool, "show_native_error") as show_error, \
                 patch.object(tool, "prepare_launch_state") as prepare, \
                 patch.object(tool, "activate_profile") as activate, \
                 patch.object(tool, "prepare_isolated_home") as isolated_home, \
                 patch.object(tool.subprocess, "Popen") as popen:
                with self.assertRaises(tool.NativeErrorDisplayed):
                    tool.launch_command(args)
            prepare.assert_not_called()
            activate.assert_not_called()
            isolated_home.assert_not_called()
            popen.assert_not_called()
            self.assertEqual(show_error.call_args.kwargs["title"], "ATTILA has been updated")
            self.assertIn("has not been modified", show_error.call_args.kwargs["message"])

    def test_missing_executable_has_distinct_user_facing_error(self):
        missing = Path("/missing/game") / tool.EXECUTABLE_RELATIVE
        with self.assertRaises(tool.MissingGameExecutableError) as raised:
            tool.validate_supported_game_executable(Path("/missing/game"))
        presentation = tool.executable_error_presentation(raised.exception)
        self.assertEqual(presentation["title"], "ATTILA could not be found")
        self.assertNotIn("updated", presentation["message"].casefold())
        self.assertIn(str(missing), presentation["detail"])

    def test_unsupported_error_presentation_includes_supported_build_and_detail_hash(self):
        error = tool.UnsupportedGameExecutableError(Path("/game/ATTILA"), "d" * 64)
        presentation = tool.executable_error_presentation(error)
        self.assertEqual(presentation["title"], "ATTILA has been updated")
        self.assertIn("480285.103778", presentation["message"])
        self.assertIn("stopped rather than applying", presentation["message"])
        self.assertIn("d" * 64, presentation["detail"])

    def test_executable_hashing_error_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            game_root = Path(directory)
            executable = game_root / tool.EXECUTABLE_RELATIVE
            executable.parent.mkdir(parents=True)
            executable.write_bytes(b"unreadable executable fixture")
            with patch.object(tool, "sha256_path", side_effect=OSError("read failed")):
                with self.assertRaises(tool.GameExecutableVerificationError):
                    tool.validate_supported_game_executable(game_root)

    def test_stale_activation_is_recovered_before_executable_preflight(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            game_root = root / "game"
            tool.save_json(state_dir / "state.json", {
                "status": "prepared", "game_root": str(game_root),
            })
            tool.save_json(state_dir / "activation.json", {"id": "stale"})
            order = []

            def recover(*_args):
                order.append("recover")

            def validate(root_arg):
                order.append("validate")
                return root_arg / tool.EXECUTABLE_RELATIVE, tool.SUPPORTED_RUNTIME_EXECUTABLE_SHA256

            with patch.object(tool, "recover_stale_activation", side_effect=recover), \
                 patch.object(tool, "validate_supported_game_executable", side_effect=validate):
                tool.preflight_launch_executable(argparse.Namespace(game_root=None), state_dir)
            self.assertEqual(order, ["recover", "validate"])

    def test_workshop_changes_refresh_automatically_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pack = root / "new.pack"
            pack.write_bytes(b"abc")
            record = tool.source_record(pack, 3)
            state = {"source_packs": [record]}
            with patch.object(tool, "game_running", return_value=False), \
                 patch.object(tool, "start_rebuild_progress_window", return_value=root / "done") as window, \
                 patch.object(tool, "rebuild_profiles_for_current_sources") as rebuild:
                tool.rebuild_changed_workshop_sources_for_launch(root, state)
                window.assert_not_called()
                pack.write_bytes(b"def")
                os.utime(pack, ns=(record["mtime_ns"], record["mtime_ns"]))
                record["ctime_ns"] -= 1
                self.assertTrue(tool.rebuild_changed_workshop_sources_for_launch(root, state))
                rebuild.assert_called_once_with(root, state)
                self.assertEqual(json.loads((root / "done").read_text())["status"], "success")
                rebuild.side_effect = tool.ToolError("invalid pack")
                with self.assertRaisesRegex(tool.ToolError, "invalid pack"):
                    tool.rebuild_changed_workshop_sources_for_launch(root, state)
                self.assertEqual(json.loads((root / "done").read_text())["status"], "failed")
                (root / "activation.json").touch()
                with self.assertRaisesRegex(tool.ToolError, "inactive"):
                    tool.rebuild_changed_workshop_sources_for_launch(root, state)
                self.assertEqual(rebuild.call_count, 2)

    def test_native_error_helper_receives_error_mode_configuration(self):
        with patch.object(tool, "launcher_gui_path", return_value=Path("/tmp/gui")), \
             patch.object(
                 tool.subprocess, "run",
                 return_value=tool.subprocess.CompletedProcess([], 0, "", ""),
             ) as run:
            tool.show_native_error("ATTILA has been updated", "Stopped safely", "hash")
        config = json.loads(run.call_args.args[0][1])
        self.assertEqual(config["mode"], "error")
        self.assertEqual(config["errorTitle"], "ATTILA has been updated")
        self.assertEqual(config["errorMessage"], "Stopped safely")
        self.assertEqual(config["errorDetail"], "hash")

    def test_refresh_discovers_new_workshop_pack_without_feral_record(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pack = root / "Tycherious' 4TPY Updated Event Timing 2.0.pack"
            write_pack(pack, [("campaigns/test.lua", b"return true")], pack_type=3)
            state = {"game_root": str(root), "source_packs": []}
            with patch.object(tool, "inventory_packs", return_value={pack.name.casefold(): [pack]}), \
                 patch.object(tool, "feral_mod_records", return_value=[]):
                self.assertEqual(tool.refresh_optional_sources(state), [pack.name])
            self.assertEqual(state["source_packs"][0]["name"], pack.name)
            self.assertTrue(state["source_packs"][0]["optional"])

    def test_refresh_appends_new_pack_after_legacy_optional_order(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pack = root / "new-submod.pack"
            write_pack(pack, [("campaigns/test.lua", b"return true")], pack_type=3)
            state = {"game_root": str(root), "source_packs": [
                {"name": "existing-submod.pack", "optional": True},
            ]}
            with patch.object(tool, "inventory_packs",
                              return_value={pack.name.casefold(): [pack]}), \
                 patch.object(tool, "feral_mod_records", return_value=[]):
                self.assertEqual(tool.refresh_optional_sources(state), [pack.name])
            self.assertEqual(tool.optional_load_order(state),
                             ["existing-submod.pack", pack.name])

    def test_safe_destination_rejects_traversal_and_absolute_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for unsafe in ("../escape", "a/../../escape", "/absolute", r"C:\\escape"):
                with self.subTest(unsafe=unsafe), self.assertRaises(tool.ToolError):
                    tool.safe_destination(root, unsafe)

    def test_safe_destination_keeps_generated_path_under_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(tool.safe_destination(root, "script/campaign/file.lua"),
                             root / "script/campaign/file.lua")

    def test_optional_selection_preserves_authoritative_source_order(self):
        state = {"source_packs": [
            {"name": "core-a.pack", "optional": False},
            {"name": "submod-high.pack", "optional": True},
            {"name": "core-b.pack", "optional": False},
            {"name": "submod-low.pack", "optional": True},
        ]}
        self.assertEqual(
            tool.selected_names(state, ["submod-low.pack", "submod-high.pack"]),
            ["submod-high.pack", "submod-low.pack", "core-a.pack", "core-b.pack"],
        )
        self.assertEqual(tool.selected_names(state, []), ["core-a.pack", "core-b.pack"])

    def test_optional_selection_uses_persisted_load_order(self):
        state = {"source_packs": [
            {"name": "core-a.pack", "optional": False},
            {"name": "submod-high.pack", "optional": True},
            {"name": "submod-low.pack", "optional": True},
            {"name": "core-b.pack", "optional": False},
        ], "optional_load_order": ["submod-low.pack", "submod-high.pack"]}
        self.assertEqual(
            tool.selected_names(state, ["submod-high.pack", "submod-low.pack"]),
            ["submod-low.pack", "submod-high.pack", "core-a.pack", "core-b.pack"],
        )

    def test_profile_records_follow_selected_load_order(self):
        state = {"source_packs": [
            {"name": "core.pack", "optional": False},
            {"name": "submod-low.pack", "optional": True},
            {"name": "submod-high.pack", "optional": True},
        ]}
        records = tool.records_for_names(
            state, ["submod-high.pack", "submod-low.pack", "core.pack"]
        )
        self.assertEqual(
            [record["name"] for record in records],
            ["submod-high.pack", "submod-low.pack", "core.pack"],
        )

    def test_optional_load_order_appends_new_packs_without_reordering_existing(self):
        state = {"source_packs": [
            {"name": "submod-a.pack", "optional": True},
            {"name": "submod-b.pack", "optional": True},
            {"name": "submod-new.pack", "optional": True},
        ], "optional_load_order": ["submod-b.pack", "submod-a.pack"]}
        self.assertEqual(tool.optional_load_order(state),
                         ["submod-b.pack", "submod-a.pack", "submod-new.pack"])

    def test_profile_key_changes_with_source_selection(self):
        first = {"name": "core.pack", "sha256": "a" * 64}
        optional = {"name": "submod.pack", "sha256": "b" * 64}
        self.assertNotEqual(tool.profile_key([first]), tool.profile_key([first, optional]))

    def test_profile_key_changes_with_compatibility_revision(self):
        record = {"name": "core.pack", "sha256": "a" * 64}
        self.assertNotEqual(tool.profile_key([record], "before"),
                            tool.profile_key([record], "after"))

    def test_feral_faction_layout_preserves_child_bounds(self):
        original = (b"before\n"
                    b"faction_details_parent_uic:Resize(436, 616);\n"
                    b"middle\n"
                    b"faction_details_parent_uic:Resize(436, 616);\n"
                    b"after\n")
        patched, repairs = tool.apply_lua_compatibility(
            "lua_scripts/frontend_scripted.lua", original
        )
        self.assertEqual(patched.count(b"Resize(436, 616, false)"), 2)
        self.assertNotIn(b"Resize(436, 616);", patched)
        self.assertEqual(len(repairs), 1)

    def test_feral_custom_battle_popup_preserves_child_bounds_and_alignment(self):
        original = (b"if popup_menu_uic and popup_menu_uic:Visible() then\n"
                    b"\t\t\t\t\t\t\ttm:callback(\n"
                    b"popup_menu_uic:Resize((225 * num_columns), (30 * max_rows) + 12);\n"
                    b"\t\t\t\t\t\t\t\t\t\t\t--popup_menu_uic:SetMoveable(true);\n"
                    b"\t\t\t\t\t\t\t\t\t\t\t--popup_menu_uic:MoveTo(popup_menuX - ((boundsX * num_columns) / 2), popup_menuY);\n"
                    b"\t\t\t\t\t\t\t\t\t\t\t--popup_menu_uic:SetMoveable(false);\n"
                    b"\n"
                    b"\t\t\t\t\t\t\t\t\t\t\tpopup_listX, popup_listY = popup_list_uic:Position(); -- Reset pos.\n"
                    b"uic:SetMoveable(false);\n"
                    b"\t\t\t\t\t\t\t\t\t\t\t\tuic:SetVisible(true);\n"
                    b"\t\t\t\t\t\t\t\t\t\t\tend\n")
        patched, repairs = tool.apply_lua_compatibility(
            "lua_scripts/frontend_scripted.lua", original
        )
        self.assertIn(
            b"popup_menu_uic:Resize((225 * num_columns), (30 * max_rows) + 12, false);",
            patched,
        )
        self.assertNotIn(
            b"popup_menu_uic:Resize((225 * num_columns), (30 * max_rows) + 12);",
            patched,
        )
        self.assertIn(b"Keep the pre-resize popup-list origin on Feral", patched)
        self.assertNotIn(b"popup_listX, popup_listY = popup_list_uic:Position(); -- Reset pos.", patched)
        self.assertNotIn(b"popup_menu_uic:MoveTo(", patched)
        self.assertNotIn(b"popup_menuX - ((boundsX * num_columns) / 2)", patched)
        self.assertEqual(patched.count(b"popup_list_uic:SetVisible(false);"), 1)
        self.assertEqual(patched.count(b"popup_list_uic:SetVisible(true);"), 1)
        self.assertEqual(len(repairs), 1)

    def test_macos_slot_helper_ui_is_removed_but_listener_entry_point_remains(self):
        source_pack = (Path.home() /
            "Library/Application Support/Steam/steamapps/workshop/content/325610/1934544571/1-1212scripts.pack")
        if not source_pack.is_file():
            self.skipTest("local MK1212 Scripts pack is unavailable")
        _, entries = tool.read_pack(source_pack)
        entry = next(
            item for item in entries
            if item.relative_path.casefold() == "campaigns/main_attila/mk1212_slots.lua"
        )
        with source_pack.open("rb") as stream:
            original = tool.read_entry(stream, entry)
        patched, repairs = tool.apply_lua_compatibility(entry.relative_path, original)
        self.assertIn(b'function Add_MK1212_Slots_Listeners()', patched)
        self.assertIn(b'UIComponent(button_found):SetVisible(false)', patched)
        self.assertNotIn(b'CreateComponent', patched)
        self.assertNotIn(b'ComponentLClickUp', patched)
        self.assertNotIn(b'SimulateClick', patched)
        self.assertNotIn(b'MK1212_10slots.exe', patched)
        self.assertNotIn(b'os.execute', patched)
        self.assertEqual(len(repairs), 1)

    def test_frontend_windows_helper_prompt_is_not_constructed(self):
        source_pack = (Path.home() /
            "Library/Application Support/Steam/steamapps/workshop/content/325610/1934544571/1-1212scripts.pack")
        if not source_pack.is_file():
            self.skipTest("local MK1212 Scripts pack is unavailable")
        _, entries = tool.read_pack(source_pack)
        entry = next(item for item in entries
                     if item.relative_path.casefold() == "lua_scripts/frontend_disclaimer.lua")
        with source_pack.open("rb") as stream:
            original = tool.read_entry(stream, entry)
        patched, repairs = tool.apply_lua_compatibility(entry.relative_path, original)
        self.assertNotIn(b'CreateComponent', patched)
        self.assertNotIn(b'add_listener', patched)
        self.assertNotIn(b'MK1212_10slots.exe', patched)
        self.assertEqual(len(repairs), 1)

    def test_preferences_cleanup_returns_early_without_appdata(self):
        source = (
            b'function CheckPreferences()\r\n'
            b'\tlocal army_setups_path = os.getenv("APPDATA")..[[\\The Creative Assembly\\Attila\\army_setups\\]];\r\n'
            b'\tlocal battle_preferences_path = os.getenv("APPDATA")..[[\\The Creative Assembly\\Attila\\battle_preferences\\]];\r\n'
        )
        patched, repairs = tool.apply_lua_compatibility(
            "lua_scripts/frontend_cb_crash_fix.lua", source
        )
        self.assertTrue(patched.startswith(
            b'function CheckPreferences()\r\n\tif not os.getenv("APPDATA") then return end'
        ))
        self.assertEqual(patched.count(b"\r\n"), source.count(b"\r\n") + 1)
        self.assertEqual(patched.count(b"\n"), patched.count(b"\r\n"))
        self.assertTrue(patched.endswith(source[len(b"function CheckPreferences()\r\n"):]))
        self.assertEqual(len(repairs), 1)

    def test_preferences_cleanup_refuses_an_unexpected_shape(self):
        with self.assertRaises(tool.ToolError):
            tool.apply_lua_compatibility(
                "lua_scripts/frontend_cb_crash_fix.lua",
                b'function CheckPreferences()\n\tlocal p = os.getenv("APPDATA");\n',
            )

    def test_ironman_save_rename_uses_feral_save_folder_without_appdata(self):
        source = (
            b'\t\tend\r\n\r\n'
            b'\t\tlocal save_path = os.getenv("APPDATA")..[[\\The Creative Assembly\\Attila\\save_games\\]];\r\n'
            b'\t\tlocal auto_save_path = save_path.."auto_save.save";\r\n'
        )
        patched, repairs = tool.apply_lua_compatibility(
            "campaigns/main_attila/ironman/ironman.lua", source
        )
        self.assertIn(b'\t\tif os.getenv("APPDATA") then\r\n', patched)
        self.assertIn(
            b'/Library/Application Support/Feral Interactive/Total War ATTILA/VFS/User/'
            b'AppData/Roaming/The Creative Assembly/Attila/save_games/";\r\n',
            patched,
        )
        self.assertTrue(patched.endswith(b'\t\tend\r\n\t\tlocal auto_save_path = save_path.."auto_save.save";\r\n'))
        self.assertEqual(patched.count(b"\n"), patched.count(b"\r\n"))
        self.assertEqual(len(repairs), 1)

    def test_ironman_save_rename_refuses_an_unexpected_shape(self):
        with self.assertRaises(tool.ToolError):
            tool.apply_lua_compatibility("campaigns/main_attila/ironman/ironman.lua",
                                         b'local save_path = os.getenv("APPDATA");\n')

    def test_change_capital_refuses_an_unexpected_script(self):
        with self.assertRaises(tool.ToolError):
            tool.apply_lua_compatibility(
                "campaigns/main_attila/mk1212_change_capital.lua",
                b"function Add_MK1212_Change_Capital_Listeners() end\n",
            )

    def test_change_capital_helper_is_removed_but_listener_entry_point_remains(self):
        source_pack = (Path.home() /
            "Library/Application Support/Steam/steamapps/workshop/content/325610/1934544571/1-1212scripts.pack")
        if not source_pack.is_file():
            self.skipTest("local MK1212 Scripts pack is unavailable")
        _, entries = tool.read_pack(source_pack)
        entry = next(
            item for item in entries
            if item.relative_path.casefold() == "campaigns/main_attila/mk1212_change_capital.lua"
        )
        with source_pack.open("rb") as stream:
            original = tool.read_entry(stream, entry)
        patched, repairs = tool.apply_lua_compatibility(entry.relative_path, original)
        self.assertIn(b"function Add_MK1212_Change_Capital_Listeners()", patched)
        self.assertIn(b"UIComponent(button_found):SetVisible(false)", patched)
        for removed in (b"CreateComponent", b"ComponentLClickUp", b"faction_capital_change.exe",
                        b"os.execute", b"io.open", b"quick_load", b"autosave"):
            self.assertNotIn(removed, patched)
        self.assertEqual(len(repairs), 1)

    def test_hre_logging_is_left_unchanged_pending_a_b_test(self):
        source = (
            b'    local logFilePath = "C:\\\\Users\\\\mitch\\\\AppData\\\\Roaming\\\\The Creative Assembly\\\\Attila\\\\logs\\\\mitch_debug_log.txt"\n'
            b'    local file = io.open(logFilePath, "a")'
        )
        patched, repairs = tool.apply_lua_compatibility(
            "campaigns/main_attila/mechanics/hre/mechanics_hre.lua", source
        )
        self.assertEqual(patched, source)
        self.assertEqual(repairs, [])

    def test_discord_command_is_left_unchanged_pending_a_b_test(self):
        source = b'\tos.execute("start https://discord.com/invite/WzbeUxR");'
        patched, repairs = tool.apply_lua_compatibility(
            "lua_scripts/frontend_discord.lua", source
        )
        self.assertEqual(patched, source)
        self.assertEqual(repairs, [])

    def test_hre_ui_is_left_unchanged_pending_a_b_test(self):
        source = (
            b'settlement_captured_uic:Resize(settlement_captured_uicbX - 275, settlement_captured_uicbY);\n'
            b'button_parent_uic:Resize(button_parent_uicbX - 275, button_parent_uicbY);\n'
            b'panReformsView:Resize(545, 300);\n'
        )
        patched, repairs = tool.apply_lua_compatibility(
            "campaigns/main_attila/mechanics/hre/mechanics_hre_ui.lua", source
        )
        self.assertEqual(patched, source)
        self.assertEqual(repairs, [])

    def test_decisions_ui_is_left_unchanged_until_tested(self):
        source = (
            b'mapParchment:Resize(sizeX + 120, sizeY + 100);\n'
            b'mapParchmentPanel:Resize(sizeX + 120, sizeY + 100);\n'
        )
        patched, repairs = tool.apply_lua_compatibility(
            "campaigns/main_attila/mechanics/decisions/mechanics_decisions_ui.lua", source
        )
        self.assertEqual(patched, source)
        self.assertEqual(repairs, [])

    def test_first_pack_remains_loose_lua_winner(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "TotalWarAttilaData/data").mkdir(parents=True)
            high, low = root / "high.pack", root / "low.pack"
            write_pack(high, [("script/shared.lua", b"high")])
            write_pack(low, [("script/shared.lua", b"low")])
            _, winners = tool.plan_compatibility(root, [high, low])
            self.assertEqual(winners["script/shared.lua"][0], high)

    def test_high_priority_pack_gets_later_movie_filename(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "TotalWarAttilaData/data").mkdir(parents=True)
            high, low = root / "high.pack", root / "low.pack"
            write_pack(high, [("campaigns/main_attila/startpos.esf", b"high")])
            write_pack(low, [("campaigns/main_attila/startpos.esf", b"low")])
            plan, _ = tool.plan_compatibility(root, [high, low])
            self.assertEqual([item["order"] for item in plan], [1, 2])
            self.assertEqual([item["autoload_order"] for item in plan], [2, 1])
            self.assertGreater(plan[0]["content_name"], plan[1]["content_name"])

    def test_mod_dds_is_checked_against_stock_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "TotalWarAttilaData/data").mkdir(parents=True)
            high = root / "high.pack"
            stock = root / "TotalWarAttilaData/data/models.pack"
            high_dds = dds_header(4, 4, 3) + bytes(4 * 4 * 4 + 2 * 2 * 4 + 1 * 1 * 4)
            stock_dds = dds_header(8, 8, 4) + bytes(8 * 8 * 4 + 4 * 4 * 4 + 2 * 2 * 4 + 1 * 1 * 4)
            write_pack(high, [("textures/shared.dds", high_dds)])
            write_pack(stock, [("textures/shared.dds", stock_dds)], pack_type=4)
            plan, _ = tool.plan_compatibility(root, [high])
            self.assertEqual(len(plan[0]["repairs"]), 1)
            self.assertGreater(plan[0]["overlay_name"], plan[0]["content_name"])
            repaired = tool.parse_dds(plan[0]["repairs"][0]["data"])
            self.assertEqual((repaired.width, repaired.height, repaired.mip_count), (8, 8, 4))

    def test_mod_to_mod_dds_difference_is_not_rewritten(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "TotalWarAttilaData/data").mkdir(parents=True)
            high, low = root / "high.pack", root / "low.pack"
            high_dds = dds_header(4, 4, 3) + bytes(4 * 4 * 4 + 2 * 2 * 4 + 1 * 1 * 4)
            low_dds = dds_header(8, 8, 4) + bytes(8 * 8 * 4 + 4 * 4 * 4 + 2 * 2 * 4 + 1 * 1 * 4)
            write_pack(high, [("textures/shared.dds", high_dds)])
            write_pack(low, [("textures/shared.dds", low_dds)])
            plan, _ = tool.plan_compatibility(root, [high, low])
            self.assertEqual([len(item["repairs"]) for item in plan], [0, 0])


class NativeClonePatchTests(unittest.TestCase):
    def test_native_clone_gets_only_a_sibling_data_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "shim-state"
            clone_root = state_dir / "native-clone"
            clone_root.mkdir(parents=True)
            data_root = root / "Steam game" / "TotalWarAttilaData"
            data_directory = data_root / "data"
            data_directory.mkdir(parents=True)
            state = {"data_root": str(data_directory)}
            link = tool.ensure_native_clone_data_link(state_dir, state)
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.resolve(), data_root.resolve())
            self.assertEqual(link.parent, clone_root)

    def test_native_clone_patch_changes_only_guarded_instructions(self):
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "Total War ATTILA"
            executable.touch()
            with executable.open("r+b") as stream:
                for item in tool.NATIVE_SLOT_PATCHES:
                    stream.seek(item["file_offset"] - 4)
                    stream.write(item["before_context"])
            applied = tool.patch_native_clone(executable)
            self.assertEqual(len(applied), 2)
            with executable.open("rb") as stream:
                for item in tool.NATIVE_SLOT_PATCHES:
                    stream.seek(item["file_offset"] - 4)
                    self.assertEqual(stream.read(len(item["after_context"])), item["after_context"])

    def test_native_clone_patch_refuses_wrong_preimage_without_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "Total War ATTILA"
            executable.touch()
            first, second = tool.NATIVE_SLOT_PATCHES
            with executable.open("r+b") as stream:
                stream.seek(first["file_offset"] - 4)
                stream.write(first["before_context"])
                stream.seek(second["file_offset"] - 4)
                stream.write(bytes(len(second["before_context"])))
            with self.assertRaises(tool.ToolError):
                tool.patch_native_clone(executable)
            with executable.open("rb") as stream:
                stream.seek(first["file_offset"] - 4)
                self.assertEqual(stream.read(len(first["before_context"])), first["before_context"])


if __name__ == "__main__":
    unittest.main()
