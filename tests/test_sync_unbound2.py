"""Unit and local HTTP Range integration tests for scripts/sync_unbound2.py."""
from __future__ import annotations

import io
import subprocess
import sys
import tempfile
import threading
import unittest
import zlib
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from struct import pack

import mmh3
import py7zr
from dspkg_pick import GamePicker

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import sync_unbound2 as su  # noqa: E402


def _make_manifest(
    app_id: str,
    version: str,
    *,
    locale_version: str | None = None,
    url_base: str = "https://example.invalid/",
) -> dict:
    patches = [
        {
            "part": "client",
            "version_from": "",
            "version_to": version,
            "files": [
                {
                    "name": f"{app_id.lower()}_client.dspkg",
                    "url": f"{url_base}client.dspkg",
                    "size": 1000,
                }
            ],
        },
        {
            "part": "locale",
            "version_from": "",
            "version_to": locale_version or version,
            "files": [
                {
                    "name": f"{app_id.lower()}_locale.dspkg",
                    "url": f"{url_base}locale.dspkg",
                    "size": 100,
                }
            ],
        },
    ]
    return {"app_id": app_id, "patches": patches}


def _build_isfp_index(resources: dict[str, bytes], volume_name: str = "res_packages/gui_0001.pkg") -> tuple[bytes, bytes]:
    """Build a valid ISFP v2 index and a matching Store-coded .pkg payload."""
    pkg = bytearray()
    # Map path -> node_key and parent_key
    node_keys: dict[str, int] = {}
    node_list: list[tuple[str, int, int]] = []  # (component, key, parent_key)
    next_key = 1

    def ensure_node(parts: tuple[str, ...]) -> int:
        nonlocal next_key
        full = "/".join(parts)
        if full in node_keys:
            return node_keys[full]
        parent = ensure_node(parts[:-1]) if len(parts) > 1 else next_key
        key = next_key
        next_key += 1
        node_keys[full] = key
        node_list.append((parts[-1], key, parent))
        return key

    entries: list[tuple[int, int, int, int, int, int, int]] = []
    for rel_path, data in sorted(resources.items()):
        parts = tuple(rel_path.split("/"))
        key = ensure_node(parts)
        offset = len(pkg)
        pkg.extend(data)
        crc = zlib.crc32(data) & 0xFFFFFFFF
        entries.append((key, 1, offset, 0, len(data), crc, len(data)))

    n_nodes = len(node_list)
    n_entries = len(entries)
    n_volumes = 1
    off_nodes = 40
    off_entries = off_nodes + n_nodes * 32
    off_volumes = off_entries + n_entries * 48
    str_pool_offset = off_volumes + n_volumes * 24

    string_pool = bytearray()
    node_rows = bytearray()
    for component, key, parent in node_list:
        pos_in_body = len(node_rows) + off_nodes
        raw = component.encode("utf-8") + b"\0"
        str_pos = str_pool_offset + len(string_pool)
        string_pool.extend(raw)
        node_rows.extend(pack("<I4xqQQ", len(raw), str_pos - pos_in_body, key, parent))

    entry_rows = bytearray()
    for key, vol_id, offset, info, comp_len, crc, size in entries:
        entry_rows.extend(pack("<QQQQIII4x", key, vol_id, offset, info, comp_len, crc, size))

    vol_raw = volume_name.encode("utf-8") + b"\0"
    vol_str_pos = str_pool_offset + len(string_pool)
    string_pool.extend(vol_raw)
    vol_rows = pack("<I4xqQ", len(vol_raw), vol_str_pos - off_volumes, 1)

    body = (
        pack("<III4xqqq", n_nodes, n_entries, n_volumes, off_nodes, off_entries, off_volumes)
        + bytes(node_rows)
        + bytes(entry_rows)
        + vol_rows
        + bytes(string_pool)
    )
    index_bytes = pack("<4sII4x", b"ISFP", 0x02000000, mmh3.hash(body, signed=False)) + body
    return index_bytes, bytes(pkg)


def _build_dspkg(build: int, resources: dict[str, bytes]) -> bytes:
    idx_bytes, pkg_bytes = _build_isfp_index(resources)
    buf = io.BytesIO()
    with py7zr.SevenZipFile(buf, "w", filters=[{"id": py7zr.FILTER_LZMA2}]) as archive:
        archive.writestr(idx_bytes, f"bin/{build}/idx/gui.idx")
        archive.writestr(pkg_bytes, "res_packages/gui_0001.pkg")
    return buf.getvalue()


class FakeClient:
    def __init__(self, responses: dict[str, dict | Exception]):
        self.responses = responses
        self.calls: list[str] = []

    def manifest(self, app_id: str) -> dict:
        self.calls.append(app_id)
        item = self.responses[app_id]
        if isinstance(item, Exception):
            raise item
        return item


class _RangeServer:
    def __init__(self, payload: bytes):
        self.payload = payload
        self.range_requests: list[tuple[int, int]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                span = self.headers["Range"][6:]
                start, end = map(int, span.split("-"))
                outer.range_requests.append((start, end))
                chunk = outer.payload[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(outer.payload)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)

            def log_message(self, format, *args):  # noqa: A002 - silence test server logs
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}/client.dspkg"

    def __enter__(self) -> _RangeServer:
        self.thread.start()
        return self

    def __exit__(self, *args) -> None:
        self.server.shutdown()
        self.server.server_close()


class TestSyncUnbound2(unittest.TestCase):
    def test_parse_and_manifest_version_ignores_locale(self):
        self.assertGreater(
            su.parse_version("27.1.0.0.8876522"),
            su.parse_version("26.12.0.0.8873943"),
        )
        manifest = _make_manifest(
            "MK.RU.PRODUCTION",
            "26.12.0.0.8873943",
            locale_version="26.12.0.0.8874381",
        )
        parsed, raw = su.manifest_version(manifest)
        self.assertEqual(raw, "26.12.0.0.8873943")
        self.assertEqual(parsed, (26, 12, 0, 0, 8873943))
        parts = su.build_picker_parts(manifest)
        self.assertEqual([p[0] for p in parts], ["client"])

    def test_select_latest_channel_variants(self):
        ru = _make_manifest("MK.RU.PRODUCTION", "26.12.0.0.8873943")
        rpt = _make_manifest("MK.RPT.PRODUCTION", "27.1.0.0.8876522")
        app_id, _, ver, _ = su.select_latest_channel(
            FakeClient({"MK.RU.PRODUCTION": ru, "MK.RPT.PRODUCTION": rpt}),
            base_delay=0,
        )
        self.assertEqual((app_id, ver), ("MK.RPT.PRODUCTION", "27.1.0.0.8876522"))

        ru_newer = _make_manifest("MK.RU.PRODUCTION", "27.2.0.0.8880000")
        app_id, _, ver, _ = su.select_latest_channel(
            FakeClient({"MK.RU.PRODUCTION": ru_newer, "MK.RPT.PRODUCTION": rpt}),
            base_delay=0,
        )
        self.assertEqual((app_id, ver), ("MK.RU.PRODUCTION", "27.2.0.0.8880000"))

        rpt_tie = _make_manifest("MK.RPT.PRODUCTION", "27.2.0.0.8880000")
        app_id, _, ver, _ = su.select_latest_channel(
            FakeClient({"MK.RU.PRODUCTION": ru_newer, "MK.RPT.PRODUCTION": rpt_tie}),
            base_delay=0,
        )
        self.assertEqual((app_id, ver), ("MK.RU.PRODUCTION", "27.2.0.0.8880000"))

        # RPT offline -> fallback to RU
        app_id, _, ver, _ = su.select_latest_channel(
            FakeClient({"MK.RU.PRODUCTION": ru, "MK.RPT.PRODUCTION": ValueError("offline")}),
            base_delay=0,
        )
        self.assertEqual((app_id, ver), ("MK.RU.PRODUCTION", "26.12.0.0.8873943"))

        # RU offline -> fallback to RPT
        app_id, _, ver, _ = su.select_latest_channel(
            FakeClient({"MK.RU.PRODUCTION": ValueError("offline"), "MK.RPT.PRODUCTION": rpt}),
            base_delay=0,
        )
        self.assertEqual((app_id, ver), ("MK.RPT.PRODUCTION", "27.1.0.0.8876522"))

        # Both fail -> RuntimeError
        with self.assertRaises(RuntimeError):
            su.select_latest_channel(
                FakeClient(
                    {
                        "MK.RU.PRODUCTION": ValueError("down"),
                        "MK.RPT.PRODUCTION": ValueError("down"),
                    }
                ),
                base_delay=0,
            )

        # Explicit selection queries only that channel
        client = FakeClient({"MK.RU.PRODUCTION": ru, "MK.RPT.PRODUCTION": rpt})
        app_id, _, ver, _ = su.select_latest_channel(client, app_selection="MK.RU.PRODUCTION", base_delay=0)
        self.assertEqual((app_id, ver), ("MK.RU.PRODUCTION", "26.12.0.0.8873943"))
        self.assertEqual(client.calls, ["MK.RU.PRODUCTION"])

    def test_format_commit_message(self):
        self.assertEqual(
            su.format_commit_message("27.1.0.0.8876522", "MK.RPT.PRODUCTION"),
            "chore: update unbound2 to 27.1.0.0.8876522 (RPT)",
        )
        self.assertEqual(
            su.format_commit_message("26.12.0.0.8873943", "MK.RU.PRODUCTION"),
            "chore: update unbound2 to 26.12.0.0.8873943 (RU)",
        )

    def test_replace_unbound2_files_and_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scripts").mkdir()
            (root / "scripts" / "keep.py").write_text("keep\n", encoding="utf-8")
            (root / "unbound2" / "pc").mkdir(parents=True)
            (root / "unbound2" / "pc" / "legacy.unbound").write_bytes(b"old")
            (root / "res" / "gui" / "unbound2" / "stale").mkdir(parents=True)
            (root / "res" / "gui" / "unbound2" / "stale" / "old.unbound").write_bytes(b"stale")

            su.replace_unbound2_files(
                root,
                {
                    "gui/unbound2/pc/new.unbound": b"line1\nline2\n",
                    "gui/unbound2/_compendium/extra.bin": b"\x00\x01\x02",
                },
            )
            self.assertFalse((root / "unbound2").exists())
            self.assertFalse((root / "res" / "gui" / "unbound2" / "stale").exists())
            self.assertEqual(
                (root / "res" / "gui" / "unbound2" / "pc" / "new.unbound").read_bytes(),
                b"line1\nline2\n",
            )
            self.assertEqual(
                (root / "res" / "gui" / "unbound2" / "_compendium" / "extra.bin").read_bytes(),
                b"\x00\x01\x02",
            )
            self.assertTrue((root / "scripts" / "keep.py").exists())

            with self.assertRaises(RuntimeError):
                su.replace_unbound2_files(root, {})
            with self.assertRaises(ValueError):
                su.replace_unbound2_files(root, {"gui/unbound2/../evil.txt": b"bad"})
            with self.assertRaises(ValueError):
                su.replace_unbound2_files(root, {"gui/other/file.unbound": b"bad"})

    def test_end_to_end_http_crc_skip_and_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test Bot"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            (repo / "unbound2" / "pc").mkdir(parents=True)
            (repo / "unbound2" / "pc" / "legacy.unbound").write_bytes(b"legacy")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True)

            # Build v1 archive with ~200 KB dummy file before unbound2 so skipping extraction is measurable
            res_v1 = {
                "gui/other.xml": b"X" * 200_000,
                "gui/unbound2/pc/a.unbound": b"alpha-v1\n",
                "gui/unbound2/pc/b.unbound": b"beta-v1\n",
            }
            dspkg_v1 = _build_dspkg(8876522, res_v1)

            with _RangeServer(dspkg_v1) as srv:
                client = FakeClient(
                    {
                        "MK.RU.PRODUCTION": _make_manifest("MK.RU.PRODUCTION", "26.12.0.0.8873943", url_base=srv.url.rsplit("/", 1)[0] + "/"),
                        "MK.RPT.PRODUCTION": {
                            "app_id": "MK.RPT.PRODUCTION",
                            "patches": [
                                {
                                    "part": "client",
                                    "version_from": "",
                                    "version_to": "27.1.0.0.8876522",
                                    "files": [{"name": "client.dspkg", "url": srv.url, "size": len(dspkg_v1)}],
                                }
                            ],
                        },
                    }
                )
                out1 = su.sync(repo_root=repo, client=client, chunk_size_mb=1)
                self.assertEqual(out1["changed"], "true")
                self.assertEqual(out1["commit_message"], "chore: update unbound2 to 27.1.0.0.8876522 (RPT)")
                self.assertEqual(out1["file_count"], "2")
                self.assertFalse((repo / "unbound2").exists())
                self.assertEqual((repo / "res" / "gui" / "unbound2" / "pc" / "a.unbound").read_bytes(), b"alpha-v1\n")

                # Commit using the exact workflow git commands
                subprocess.run(["git", "add", "-A", "--", "res/gui/unbound2"], cwd=repo, check=True)
                subprocess.run(["git", "rm", "-rf", "--ignore-unmatch", "--", "unbound2"], cwd=repo, check=True, capture_output=True)
                subprocess.run(["git", "commit", "-m", out1["commit_message"]], cwd=repo, check=True, capture_output=True)
                log_msg = subprocess.run(["git", "log", "-1", "--pretty=%s"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
                self.assertEqual(log_msg, "chore: update unbound2 to 27.1.0.0.8876522 (RPT)")

                # Second run on identical remote: CRC32 pre-check must skip extract_files()
                extract_calls = []

                def spy_factory(parts):
                    picker = GamePicker(parts, chunk_size=1024 * 1024)
                    original = picker.extract_files

                    def tracked(paths):
                        extract_calls.append(list(paths))
                        return original(paths)

                    picker.extract_files = tracked
                    return picker

                out2 = su.sync(repo_root=repo, client=client, picker_factory=spy_factory, chunk_size_mb=1)
                self.assertEqual(out2["changed"], "false")
                self.assertEqual(extract_calls, [])
                status = subprocess.run(["git", "status", "--porcelain"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
                self.assertEqual(status, "")

            # Third run: 1-byte change + delete b + add c under the SAME version
            res_v2 = {
                "gui/other.xml": b"X" * 200_000,
                "gui/unbound2/pc/a.unbound": b"alpha-v2\n",
                "gui/unbound2/pc/c.unbound": b"gamma-v2\n",
            }
            dspkg_v2 = _build_dspkg(8876522, res_v2)
            with _RangeServer(dspkg_v2) as srv2:
                client2 = FakeClient(
                    {
                        "MK.RPT.PRODUCTION": {
                            "app_id": "MK.RPT.PRODUCTION",
                            "patches": [
                                {
                                    "part": "client",
                                    "version_from": "",
                                    "version_to": "27.1.0.0.8876522",
                                    "files": [{"name": "client.dspkg", "url": srv2.url, "size": len(dspkg_v2)}],
                                }
                            ],
                        }
                    }
                )
                out3 = su.sync(
                    repo_root=repo,
                    app_selection="MK.RPT.PRODUCTION",
                    client=client2,
                    chunk_size_mb=1,
                )
            self.assertEqual(out3["changed"], "true")
            self.assertEqual((repo / "res" / "gui" / "unbound2" / "pc" / "a.unbound").read_bytes(), b"alpha-v2\n")
            self.assertFalse((repo / "res" / "gui" / "unbound2" / "pc" / "b.unbound").exists())
            self.assertEqual((repo / "res" / "gui" / "unbound2" / "pc" / "c.unbound").read_bytes(), b"gamma-v2\n")

            # Verify attach_fetch_retries recovers from a transient OSError
            class DummySource:
                def __init__(self):
                    self.calls = 0

                def _fetch(self, start, end):
                    self.calls += 1
                    if self.calls == 1:
                        raise OSError("transient disconnect")

            class DummyPicker:
                def __init__(self):
                    self.sources = [DummySource()]

            dp = DummyPicker()
            su.attach_fetch_retries(dp, attempts=3, base_delay=0)
            dp.sources[0]._fetch(0, 10)
            self.assertEqual(dp.sources[0].calls, 2)


if __name__ == "__main__":
    unittest.main()
