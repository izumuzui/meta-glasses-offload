import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from metaoffload import caption as cap
from metaoffload.checks import decode_check
from metaoffload.layout import Layout, UnsafeWrite
from metaoffload.manifest import parse_manifest_text, parse_size
from metaoffload.pipeline import run
from metaoffload.state import connect

HAVE_FFMPEG = shutil.which("ffmpeg") and shutil.which("ffprobe")
FIXTURES = {}


def setUpModule():
    if not HAVE_FFMPEG:
        return
    d = Path(tempfile.mkdtemp(prefix="mgo-fixtures-"))
    FIXTURES["dir"] = d
    video = d / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=30",
                    "-t", "4", "-g", "15", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-movflags", "+faststart", str(video)], check=True)
    image = d / "photo.jpg"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x240",
                    "-frames:v", "1", str(image)], check=True)
    FIXTURES["video"], FIXTURES["image"] = video, image


def tearDownModule():
    if "dir" in FIXTURES:
        shutil.rmtree(FIXTURES["dir"], ignore_errors=True)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def ok_decoder(path, kind):
    from metaoffload.checks import DecodeResult
    return DecodeResult(True, None, 4.0)


class ManifestTests(unittest.TestCase):
    def test_sizes(self):
        self.assertEqual(parse_size("12345678"), 12345678)
        self.assertEqual(parse_size("12,345,678"), 12345678)
        self.assertEqual(parse_size("12.345.678"), 12345678)
        self.assertEqual(parse_size("12 345 678 bytes"), 12345678)
        self.assertEqual(parse_size("12,345,678 バイト"), 12345678)
        self.assertIsNone(parse_size("12.3 MB"))
        self.assertIsNone(parse_size("12.3"))
        self.assertIsNone(parse_size("1,23,456"))

    def test_manifest_fields(self):
        m = parse_manifest_text("﻿size=1,024\r\nsha256=" + "A" * 64 + "\r\ncreated=x\r\n")
        self.assertEqual(m.size, 1024)
        self.assertEqual(m.sha256, "a" * 64)
        self.assertEqual(m.problems, ())
        m = parse_manifest_text("size=1.2 MB\nsha256=nothex")
        self.assertIsNone(m.size)
        self.assertIsNone(m.sha256)
        self.assertIn("size_not_exact", m.problems)
        self.assertIn("sha256_malformed", m.problems)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mgo-test-"))
        self.layout = Layout(self.tmp / "MetaGlasses")
        self.layout.media.mkdir(parents=True)
        self.conn = connect(self.tmp / "state.sqlite3")

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def put(self, key, data: bytes, manifest: str | None = "auto"):
        self.layout.media_path(key).write_bytes(data)
        if manifest == "auto":
            manifest = f"size={len(data)}\nsha256={sha(data)}\n"
        if manifest is not None:
            self.layout.manifest_path(key).write_text(manifest)

    def deletable(self):
        text = (self.layout.status / "deletable.txt").read_text()
        return [l.strip("|") for l in text.splitlines() if l.startswith("|")]

    def status(self, key):
        return self.conn.execute("SELECT status, reason FROM items WHERE key=?", (key,)).fetchone()


class VerifyTests(Base):
    def test_a1_pending_without_manifest(self):
        self.put("20261214_101500_IMG_0001.MP4", b"x" * 10, manifest=None)
        run(self.conn, self.layout, decoder=ok_decoder)
        self.assertEqual(self.status("20261214_101500_IMG_0001.MP4")["reason"], "no_manifest_yet")
        self.assertEqual(self.deletable(), [])

    def test_a2_hash_match_listed_size_only_not_by_default(self):
        self.put("a.MP4", b"a" * 100)
        self.put("b.MP4", b"b" * 100, manifest="size=100\n")
        run(self.conn, self.layout, decoder=ok_decoder)
        self.assertEqual(self.deletable(), ["a.MP4"])
        self.assertEqual(self.status("b.MP4")["status"], "pending")
        run(self.conn, self.layout, decoder=ok_decoder, allow_size_only=True)
        self.assertEqual(self.deletable(), ["a.MP4", "b.MP4"])

    def test_a3_mismatch_and_decode_failure(self):
        data = b"c" * 100
        self.put("size.MP4", data, manifest=f"size=99\nsha256={sha(data)}\n")
        self.put("hash.MP4", data, manifest=f"size=100\nsha256={sha(b'other')}\n")
        run(self.conn, self.layout, decoder=ok_decoder)
        self.assertEqual(self.deletable(), [])
        self.assertTrue(self.status("size.MP4")["reason"].startswith("size_mismatch"))
        self.assertEqual(self.status("hash.MP4")["reason"], "sha256_mismatch")
        retry = (self.layout.status / "retry.txt").read_text()
        self.assertIn("|hash.MP4|", retry)
        self.assertIn("|size.MP4|", retry)

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
    def test_a3_real_truncated_video_fails_and_intact_passes(self):
        full = FIXTURES["video"].read_bytes()
        cut = full[: len(full) * 6 // 10]
        self.put("good.MP4", full)
        # The phone's manifest matches the truncated bytes: only decoding can catch it.
        self.put("cut.MP4", cut)
        self.put("p.JPG", FIXTURES["image"].read_bytes())
        self.put("badimg.JPG", FIXTURES["image"].read_bytes()[:300])
        run(self.conn, self.layout)
        self.assertEqual(self.deletable(), ["good.MP4", "p.JPG"])
        self.assertEqual(self.status("cut.MP4")["status"], "failed")
        self.assertEqual(self.status("badimg.JPG")["status"], "failed")
        # Hash matched the phone, so the phone's copy is broken: not re-sent, reported separately.
        self.assertTrue(self.status("cut.MP4")["reason"].startswith("phone_copy_broken"))
        retry = (self.layout.status / "retry.txt").read_text()
        self.assertNotIn("cut.MP4", retry)
        report = (self.layout.status / "report.txt").read_text()
        self.assertIn("iPhone 側の原本が壊れている可能性", report)
        self.assertNotIn(str(self.layout.media), report)

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
    def test_null_muxer_timestamp_warning_is_not_a_failure(self):
        # Variable-frame-rate clips (like iPhone ones) make the null muxer warn about dts.
        src = FIXTURES["dir"] / "vfr.mp4"
        base = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                "testsrc=size=320x240:rate=30", "-t", "3", "-vf",
                "setpts='if(eq(N,10),PREV_OUTPTS,PTS)'"]
        tail = ["-c:v", "libx264", str(src)]
        # -fps_mode needs ffmpeg >= 5.1; older builds (e.g. Ubuntu 22.04) use -vsync.
        if subprocess.run(base + ["-fps_mode", "passthrough"] + tail).returncode != 0:
            subprocess.run(base + ["-vsync", "passthrough"] + tail, check=True)
        self.assertTrue(decode_check(src, "video", full=True).ok)

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
    def test_decode_check_direct(self):
        self.assertTrue(decode_check(FIXTURES["video"], "video").ok)
        self.assertTrue(decode_check(FIXTURES["video"], "video", full=True).ok)

    def test_a4_format_and_atomic(self):
        self.put("20261214_101500_IMG_0001.MP4", b"z" * 10)
        run(self.conn, self.layout, decoder=ok_decoder)
        text = (self.layout.status / "deletable.txt").read_text()
        self.assertIn("\n|20261214_101500_IMG_0001.MP4|\n", text)
        self.assertEqual([p.name for p in self.layout.status.iterdir() if p.name.startswith(".")], [])

    def test_a5_recheck_removes_changed_or_missing(self):
        self.put("a.MP4", b"a" * 100)
        self.put("b.MP4", b"b" * 100)
        run(self.conn, self.layout, decoder=ok_decoder)
        self.assertEqual(self.deletable(), ["a.MP4", "b.MP4"])
        self.layout.media_path("a.MP4").unlink()
        self.layout.media_path("b.MP4").write_bytes(b"B" * 100)  # same size, new content
        os.utime(self.layout.media_path("b.MP4"), (1, 1))
        run(self.conn, self.layout, decoder=ok_decoder)
        self.assertEqual(self.deletable(), [])
        self.assertEqual(self.status("a.MP4")["status"], "missing")
        self.assertEqual(self.status("b.MP4")["reason"], "sha256_mismatch")

    def test_a6_receipts(self):
        self.put("a.MP4", b"a" * 10)
        self.put("b.MP4", b"b" * 10)
        run(self.conn, self.layout, decoder=ok_decoder)
        self.layout.deleted.mkdir(parents=True, exist_ok=True)
        (self.layout.deleted / "deleted-20261214-2100.txt").write_text("|a.MP4|\nnot-ours.MP4\n")
        stats = run(self.conn, self.layout, decoder=ok_decoder)
        # Just written: may still be in flight over SMB, so it waits for the next run.
        self.assertEqual((stats.receipts_waiting, stats.deletions_recorded), (1, 0))
        stats = run(self.conn, self.layout, decoder=ok_decoder, receipt_settle_seconds=0)
        self.assertEqual(self.deletable(), ["b.MP4"])
        self.assertEqual(stats.deletions_recorded, 1)
        self.assertEqual(stats.unknown_deletions, 1)
        self.assertIsNone(self.status("not-ours.MP4"))
        # The NAS original of a deleted item disappearing is loud.
        self.layout.media_path("a.MP4").unlink()
        stats = run(self.conn, self.layout, decoder=ok_decoder, receipt_settle_seconds=0)
        self.assertEqual(stats.lost_after_delete, ["a.MP4"])
        self.assertIn("警告", (self.layout.status / "report.txt").read_text())

    def test_a7_media_untouched_and_writes_confined(self):
        self.put("a.MP4", b"a" * 10)
        self.put("bad.MP4", b"b" * 10, manifest="size=11\n")
        before = {p.name: (p.read_bytes(), p.stat().st_mtime) for p in self.layout.media.iterdir()}
        run(self.conn, self.layout, decoder=ok_decoder,
            caption_config=cap.VLMConfig("http://x/v1/chat/completions", None, True),
            available=lambda c: True,
            describer=lambda p, d, c: cap.Caption("説明", ["t"], 5, 0.1))
        after = {p.name: (p.read_bytes(), p.stat().st_mtime) for p in self.layout.media.iterdir()}
        self.assertEqual(before, after)
        for bad in (self.layout.media / "x.txt", self.layout.root / "x.txt",
                    self.layout.status / ".." / "media" / "x.txt", self.layout.status):
            with self.assertRaises(UnsafeWrite):
                self.layout.write_text_atomic(bad, "no")

    def test_a8_caption_saved_and_vlm_absent_does_not_block(self):
        self.put("v.MP4", b"v" * 10)
        self.put("p.JPG", b"p" * 10)
        config = cap.VLMConfig("http://x/v1/chat/completions", None, True)
        stats = run(self.conn, self.layout, decoder=ok_decoder, caption_config=config,
                    available=lambda c: False)
        self.assertEqual(stats.caption_skipped, "VLM に接続できない")
        self.assertEqual(self.deletable(), ["p.JPG", "v.MP4"])
        stats = run(self.conn, self.layout, decoder=ok_decoder, caption_config=config,
                    available=lambda c: True,
                    describer=lambda p, d, c: cap.Caption("台所で料理をしている。", ["台所"], 5, 1.0))
        self.assertEqual(stats.captioned, 1)
        data = json.loads(self.layout.caption_path("v.MP4").read_text())
        self.assertEqual(data["summary"], "台所で料理をしている。")
        self.assertFalse(self.layout.caption_path("p.JPG").exists())
        # Same version: not described again.
        stats = run(self.conn, self.layout, decoder=ok_decoder, caption_config=config,
                    available=lambda c: True, describer=lambda *a: self.fail("re-described"))
        self.assertEqual(stats.captioned, 0)

    def test_caption_error_isolated(self):
        self.put("a.MP4", b"a" * 10)
        self.put("b.MP4", b"b" * 10)

        def flaky(path, d, c):
            if path.name == "a.MP4":
                raise ValueError("boom")
            return cap.Caption("ok", [], 5, 0.1)
        stats = run(self.conn, self.layout, decoder=ok_decoder,
                    caption_config=cap.VLMConfig("http://x/v1/chat/completions", None, True),
                    available=lambda c: True, describer=flaky)
        self.assertEqual((stats.captioned, stats.caption_errors), (1, 1))

    def test_parse_vlm_reply(self):
        self.assertEqual(cap._parse_json('```json\n{"summary": "a", "tags": []}\n```')["summary"], "a")


class FailClosedTests(Base):
    def test_unexpected_error_empties_previous_list(self):
        self.put("a.MP4", b"a" * 10)
        run(self.conn, self.layout, decoder=ok_decoder)
        self.assertEqual(self.deletable(), ["a.MP4"])
        self.put("b.MP4", b"b" * 10)

        def boom(path, kind):
            raise RuntimeError("bug")
        with self.assertRaises(RuntimeError):
            run(self.conn, self.layout, decoder=boom)
        self.assertEqual(self.deletable(), [])
        self.assertIn("error=1", (self.layout.status / "deletable.txt").read_text())

    def test_per_file_io_error_is_pending_not_fatal(self):
        self.put("a.MP4", b"a" * 10)
        self.put("b.MP4", b"b" * 10)

        def no_ffmpeg(path, kind):
            if path.name == "a.MP4":
                raise FileNotFoundError("ffprobe")
            return ok_decoder(path, kind)
        stats = run(self.conn, self.layout, decoder=no_ffmpeg)
        self.assertEqual(self.deletable(), ["b.MP4"])
        self.assertEqual(self.status("a.MP4")["reason"], "io_error: FileNotFoundError")
        self.assertEqual(stats.io_errors, 1)
        run(self.conn, self.layout, decoder=ok_decoder)
        self.assertEqual(self.deletable(), ["a.MP4", "b.MP4"])

    def test_media_root_missing_is_distinct(self):
        from metaoffload.pipeline import MediaRootMissing
        shutil.rmtree(self.layout.media)
        with self.assertRaises(MediaRootMissing):
            run(self.conn, self.layout, decoder=ok_decoder)

    def test_changed_during_check_not_listed(self):
        self.put("a.MP4", b"a" * 10)

        def touching(path, kind):
            os.utime(path, (5, 5))
            return ok_decoder(path, kind)
        run(self.conn, self.layout, decoder=touching)
        self.assertEqual(self.status("a.MP4")["reason"], "changed_during_check")
        self.assertEqual(self.deletable(), [])

    def test_listed_keys_are_rehashed_daily(self):
        self.put("a.MP4", b"a" * 10)
        run(self.conn, self.layout, decoder=ok_decoder)
        self.conn.execute("UPDATE items SET verified_at = '2026-01-01T00:00:00+09:00'")
        self.conn.commit()
        st = self.layout.media_path("a.MP4").stat()
        with open(self.layout.media_path("a.MP4"), "r+b") as fh:  # bit rot, same size/mtime
            fh.write(b"X")
        os.utime(self.layout.media_path("a.MP4"), ns=(st.st_atime_ns, st.st_mtime_ns))
        stats = run(self.conn, self.layout, decoder=ok_decoder)
        self.assertEqual(stats.rehashed, 1)
        self.assertEqual(self.status("a.MP4")["reason"], "sha256_mismatch")
        self.assertEqual(self.deletable(), [])

    def test_separate_status_mount_and_symlink_guard(self):
        status = self.tmp / "status-rw"
        layout = Layout(self.layout.root, status=status, captions=self.tmp / "cap-rw")
        self.put("a.MP4", b"a" * 10)
        run(self.conn, layout, decoder=ok_decoder)
        self.assertIn("|a.MP4|", (status / "deletable.txt").read_text())
        self.assertFalse(self.layout.status.exists())
        (status / "evil").symlink_to(self.layout.media)
        with self.assertRaises(UnsafeWrite):
            layout.write_text_atomic(status / "evil" / "x.txt", "no")


class CliTests(Base):
    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
    def test_exit_codes(self):
        from unittest import mock
        from metaoffload import cli
        self.put("a.MP4", FIXTURES["video"].read_bytes())
        args = ["run", "--root", str(self.layout.root), "--state", str(self.tmp / "c.sqlite3")]
        self.assertEqual(cli.main(args), 0)
        self.assertEqual(self.deletable(), ["a.MP4"])
        self.put("b.MP4", FIXTURES["video"].read_bytes() + b"")
        with mock.patch("subprocess.run", side_effect=FileNotFoundError("ffprobe")):
            self.assertEqual(cli.main(args), 1)      # unreadable -> visible failure
        self.assertEqual(self.deletable(), ["a.MP4"])
        self.assertIn("io_error: FileNotFoundError 1",
                      (self.layout.status / "report.txt").read_text())
        self.assertEqual(cli.main(["run", "--root", str(self.tmp / "none"),
                                   "--state", str(self.tmp / "c.sqlite3")]), 3)


class SummaryTests(Base):
    def test_b1_b2_summary_header(self):
        self.put("a.MP4", b"a" * 1500)
        self.put("b.MP4", b"b" * 500)
        self.put("wait.MP4", b"w" * 10, manifest=None)
        self.put("resend.MP4", b"r" * 10, manifest=f"size=10\nsha256={sha(b'x')}\n")

        def dec(path, kind):
            from metaoffload.checks import DecodeResult
            return DecodeResult(path.name != "broken.MP4", "bad", 1.0)
        self.put("broken.MP4", b"k" * 10)
        run(self.conn, self.layout, decoder=dec)
        text = (self.layout.status / "deletable.txt").read_text()
        self.assertIn("# summary count=2 bytes=2000 waiting=2 attention=1", text)
        self.assertIn("# 消せる: 2 件（0 MB）／確認待ち 2 件／要確認 1 件", text)
        self.assertIn("消せる: 2 件", (self.layout.status / "report.txt").read_text())
        # Deleted on the phone, then the NAS copy vanished: needs attention.
        self.layout.deleted.mkdir(parents=True, exist_ok=True)
        (self.layout.deleted / "d.txt").write_text("|a.MP4|\n")
        run(self.conn, self.layout, decoder=dec, receipt_settle_seconds=0)
        self.layout.media_path("a.MP4").unlink()
        run(self.conn, self.layout, decoder=dec)
        text = (self.layout.status / "deletable.txt").read_text()
        self.assertIn("# summary count=1 bytes=500 waiting=2 attention=2", text)

    def test_b1_empty_list_has_summary(self):
        self.put("a.MP4", b"a" * 10)

        def boom(path, kind):
            raise RuntimeError("bug")
        with self.assertRaises(RuntimeError):
            run(self.conn, self.layout, decoder=boom)
        text = (self.layout.status / "deletable.txt").read_text()
        self.assertIn("# summary count=0 bytes=0 waiting=0 attention=0 error=1", text)
        self.assertIn("# 消せる: 0 件（確認に失敗しました", text)

    def test_human_bytes(self):
        from metaoffload.pipeline import human_bytes
        self.assertEqual(human_bytes(2_340_000_000), "2.3 GB")
        self.assertEqual(human_bytes(48_800_000), "49 MB")


class BudgetAndSignalTests(Base):
    def test_time_budget_defers_rest_and_still_writes_lists(self):
        self.put("a.MP4", b"a" * 10)
        run(self.conn, self.layout, decoder=ok_decoder)
        self.put("b.MP4", b"b" * 10)
        self.put("c.MP4", b"c" * 10)
        stats = run(self.conn, self.layout, decoder=ok_decoder, budget_seconds=-1)
        self.assertEqual(stats.deferred, 2)               # a.MP4 is already verified
        self.assertEqual(self.deletable(), ["a.MP4"])   # earlier result still listed
        self.assertIn("waiting=2", (self.layout.status / "deletable.txt").read_text())
        run(self.conn, self.layout, decoder=ok_decoder)
        self.assertEqual(self.deletable(), ["a.MP4", "b.MP4", "c.MP4"])

    def test_sigterm_fails_closed(self):
        import signal as sig
        from metaoffload import cli
        self.put("a.MP4", b"a" * 10)
        run(self.conn, self.layout, decoder=ok_decoder)

        def killed(path, kind):
            os.kill(os.getpid(), sig.SIGTERM)
        self.put("b.MP4", b"b" * 10)
        old = sig.getsignal(sig.SIGTERM)
        sig.signal(sig.SIGTERM, cli._terminate)
        try:
            with self.assertRaises(SystemExit):
                run(self.conn, self.layout, decoder=killed)
        finally:
            sig.signal(sig.SIGTERM, old)
        self.assertEqual(self.deletable(), [])
        self.assertIn("error=1", (self.layout.status / "deletable.txt").read_text())

    def test_missing_without_receipt_needs_attention_and_gone_is_not_waiting(self):
        self.put("a.MP4", b"a" * 10)
        self.put("g.MP4", b"g" * 10, manifest=None)
        run(self.conn, self.layout, decoder=ok_decoder)
        self.layout.media_path("a.MP4").unlink()
        self.layout.media_path("g.MP4").unlink()
        run(self.conn, self.layout, decoder=ok_decoder)
        self.assertIn("count=0 bytes=0 waiting=0 attention=1",
                      (self.layout.status / "deletable.txt").read_text())


class ValidityTests(Base):
    def test_validity_window_is_fixed_width_local_minutes(self):
        from datetime import datetime, timezone, timedelta
        from metaoffload.pipeline import validity_line
        at = datetime(2026, 12, 14, 23, 50, tzinfo=timezone(timedelta(hours=9)))
        self.assertEqual(validity_line(at), "# valid_from=202612142335 valid_until=202612150150")
        self.put("a.MP4", b"a" * 10)
        run(self.conn, self.layout, decoder=ok_decoder)
        import re
        text = (self.layout.status / "deletable.txt").read_text()
        m = re.search(r"valid_from=(\d{12}) valid_until=(\d{12})", text)
        self.assertIsNotNone(m)
        self.assertLess(int(m.group(1)), int(m.group(2)))


def heif_bytes(mdat_len=200):
    ftyp = (24).to_bytes(4, "big") + b"ftyp" + b"heic" + b"\0\0\0\0" + b"mif1heic"
    meta = (40).to_bytes(4, "big") + b"meta" + b"m" * 32
    mdat = (8 + mdat_len).to_bytes(4, "big") + b"mdat" + b"x" * mdat_len
    return ftyp + meta + mdat


class HeifTests(Base):
    def test_heif_structure(self):
        from metaoffload.checks import decode_check
        good = self.tmp / "a.heic"
        good.write_bytes(heif_bytes())
        self.assertTrue(decode_check(good, "image").ok)
        cut = self.tmp / "b.heic"
        cut.write_bytes(heif_bytes()[:-50])
        self.assertEqual(decode_check(cut, "image").reason.split(":")[0], "heif_box_overruns_file")
        jpeg_named_heic = self.tmp / "c.heic"
        jpeg_named_heic.write_bytes(b"\xff\xd8\xff" + b"0" * 100)
        self.assertFalse(decode_check(jpeg_named_heic, "image").ok)
        no_mdat = self.tmp / "d.heic"
        no_mdat.write_bytes(heif_bytes()[:64])
        self.assertFalse(decode_check(no_mdat, "image").ok)

    def test_recheck_failed_after_checker_fix(self):
        from metaoffload.checks import DecodeResult
        self.put("p.HEIC", heif_bytes())

        def old_checker(path, kind):
            return DecodeResult(False, "probe_failed: Invalid data found when processing input")
        run(self.conn, self.layout, decoder=old_checker)
        self.assertTrue(self.status("p.HEIC")["reason"].startswith("phone_copy_broken"))
        run(self.conn, self.layout)                       # unchanged: stays failed
        self.assertEqual(self.status("p.HEIC")["status"], "failed")
        run(self.conn, self.layout, recheck_failed=True)  # real checker, forced recheck
        self.assertEqual(self.status("p.HEIC")["status"], "verified")
        self.assertEqual(self.deletable(), ["p.HEIC"])


class DescribeRetryTests(unittest.TestCase):
    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
    def test_retries_once_on_non_json_reply(self):
        from unittest import mock
        replies = iter(["sorry", '{"summary": "説明", "tags": ["a"]}'])

        class Resp:
            def __init__(self, text): self.text = text
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self):
                return json.dumps({"choices": [{"finish_reason": "stop",
                                                "message": {"content": self.text}}]}).encode()
        config = cap.VLMConfig("http://x/v1/chat/completions", None, True)
        with mock.patch("urllib.request.urlopen", lambda req, timeout: Resp(next(replies))):
            result = cap.describe(FIXTURES["video"], 4.0, config)
        self.assertEqual(result.summary, "説明")
        replies = iter(["no", "still no"])
        with mock.patch("urllib.request.urlopen", lambda req, timeout: Resp(next(replies))):
            with self.assertRaisesRegex(ValueError, "attempt=2"):
                cap.describe(FIXTURES["video"], 4.0, config)


if __name__ == "__main__":
    unittest.main()
