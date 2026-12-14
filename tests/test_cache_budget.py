"""The cache policy: the registry, reserve/commit/remove, the eviction run and the disk floor.

Hermetic: one temporary directory per cache under a temporary root, and the volume faked
through the `_disk_usage` seam so the floor can be put anywhere. The fake volume's "used" figure is a
fixed base plus every byte under the temporary tree, so an eviction moves it the way a real
deletion would.
"""

import collections
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "scripts"))

import cache_budget as cb  # noqa: E402

KB = 1000
ENV_NAMES = ("NETRADIO_CACHE_ROOT", "NETRADIO_DOWNLOAD_ROOT", "NETRADIO_DISK_MAX_PCT",
             "NETRADIO_CACHE_EVENTS_DAYS")


class CacheBudgetBase(unittest.TestCase):
    VOLUME = 100 * KB           # the fake volume's size, used + free

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        saved = {k: os.environ.get(k) for k in os.environ if k.startswith("NETRADIO_")
                 and ("CACHE" in k or k in ENV_NAMES)}
        for k in saved:
            os.environ.pop(k)
        self.addCleanup(self._restore_env, saved)
        self.root = os.path.join(self.tmp, "cache")
        os.environ["NETRADIO_CACHE_ROOT"] = self.root
        self.addCleanup(self._restore_registry, dict(cb._REGISTRY), dict(cb._STATS))
        cb._REGISTRY.clear()
        cb._STATS.clear()
        refused = dict(cb._REFUSED)
        self.addCleanup(lambda: (cb._REFUSED.clear(), cb._REFUSED.update(refused)))
        cb._REFUSED.clear()
        self.base = 0               # bytes "used" on the fake volume outside the temp tree
        self.addCleanup(setattr, cb, "_disk_usage", cb._disk_usage)
        cb._disk_usage = self._fake_disk_usage

    @staticmethod
    def _restore_env(saved):
        for k in [k for k in os.environ if k.startswith("NETRADIO_")
                  and ("CACHE" in k or k in ENV_NAMES)]:
            os.environ.pop(k)
        for k, v in saved.items():
            os.environ[k] = v

    @staticmethod
    def _restore_registry(reg, stats):
        cb._REGISTRY.clear()
        cb._REGISTRY.update(reg)
        cb._STATS.clear()
        cb._STATS.update(stats)

    def _tree_bytes(self):
        total = 0
        for dirpath, _dirs, files in os.walk(self.tmp):
            for f in files:
                if f.endswith(".jsonl") or f == cb.LOCK_NAME:
                    continue
                total += os.path.getsize(os.path.join(dirpath, f))
        return total

    def _fake_disk_usage(self, _path):
        used = self.base + self._tree_bytes()
        return (self.VOLUME, used, self.VOLUME - used)

    def cache(self, name, **kw):
        kw.setdefault("dir", os.path.join(self.tmp, name))
        os.makedirs(kw["dir"], exist_ok=True)
        return cb.register(name, **kw)

    def file(self, rec, name, size=KB, age_s=0):
        path = os.path.join(rec["dir"], name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(b"x" * size)
        t = time.time() - age_s
        os.utime(path, (t, t))
        return path

    def names(self, rec):
        return sorted(os.listdir(rec["dir"]))

    def events(self):
        path = cb.events_path()
        if not os.path.isfile(path):
            return []
        with open(path) as fh:
            return [json.loads(line) for line in fh]


class Dark(CacheBudgetBase):
    """No NETRADIO_CACHE_ROOT: the module records nothing and changes nothing."""

    def setUp(self):
        super().setUp()
        os.environ.pop("NETRADIO_CACHE_ROOT")

    def test_everything_is_a_no_op(self):
        d = os.path.join(self.tmp, "clips")
        os.makedirs(d)
        self.assertIsNone(cb.register("clips", dir=d, cap=1))
        self.assertFalse(cb.registered("clips"))
        self.assertIsNone(cb.dir_of("clips"))
        with open(os.path.join(d, "a"), "wb") as fh:
            fh.write(b"x" * 10)
        self.assertTrue(cb.reserve("clips", 10 ** 12))
        cb.commit("clips", os.path.join(d, "a"))
        self.assertFalse(cb.remove("clips", os.path.join(d, "a"), "test"))
        self.assertFalse(cb.run_eviction()["ran"])
        st = cb.status()
        self.assertFalse(st["enabled"])
        self.assertIn("NETRADIO_CACHE_ROOT", st["reason"])
        self.assertEqual(os.listdir(d), ["a"])
        self.assertFalse(os.path.exists(self.root))       # no lock file, no event log


class Environment(CacheBudgetBase):
    """The variables of the one contract, read by the names given there."""

    def test_defaults(self):
        rec = self.cache("thing")
        self.assertEqual(rec["cap"], 4 * cb.GB)
        self.assertEqual(rec["headroom"], 0)
        self.assertIsNone(rec["max_age"])
        self.assertEqual(rec["order"], "oldest-added")
        self.assertEqual(cb.disk_max_pct(), 82)
        self.assertEqual(cb.events_days(), 30)

    def test_the_default_dir_is_under_the_root(self):
        rec = cb.register("thing")
        self.assertEqual(rec["dir"], os.path.join(self.root, "thing"))

    def test_the_environment_overrides_the_registration(self):
        os.environ["NETRADIO_STREAM_MP3_CACHE_GB"] = "0.25"
        os.environ["NETRADIO_STREAM_MP3_CACHE_HEADROOM_MB"] = "500"
        os.environ["NETRADIO_STREAM_MP3_CACHE_MAX_AGE_DAYS"] = "14"
        os.environ["NETRADIO_STREAM_MP3_CACHE_DIR"] = os.path.join(self.tmp, "elsewhere")
        os.environ["NETRADIO_DISK_MAX_PCT"] = "75"
        os.environ["NETRADIO_CACHE_EVENTS_DAYS"] = "7"
        rec = cb.register("stream_mp3", dir=os.path.join(self.tmp, "x"), cap=cb.GB)
        self.assertEqual(rec["cap"], 250 * cb.MB)
        self.assertEqual(rec["headroom"], 500 * cb.MB)
        self.assertEqual(rec["max_age"], 14)
        self.assertEqual(rec["dir"], os.path.join(self.tmp, "elsewhere"))
        self.assertEqual(cb.disk_max_pct(), 75)
        self.assertEqual(cb.events_days(), 7)

    def test_none_means_no_cap_and_no_age(self):
        os.environ["NETRADIO_KEEP_CACHE_GB"] = "none"
        os.environ["NETRADIO_KEEP_CACHE_MAX_AGE_DAYS"] = "none"
        rec = cb.register("keep", max_age=5)
        self.assertIsNone(rec["cap"])
        self.assertIsNone(rec["max_age"])

    def test_a_bad_value_falls_back_to_the_default(self):
        os.environ["NETRADIO_CLIPS_CACHE_GB"] = "lots"
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cb.register("clips", cap=7)["cap"], 7)
        self.assertIn("NETRADIO_CLIPS_CACHE_GB", out.getvalue())

    def test_a_non_finite_or_negative_value_falls_back_to_the_default(self):
        for bad in ("inf", "nan", "-1"):
            os.environ["NETRADIO_CLIPS_CACHE_GB"] = bad
            os.environ["NETRADIO_CLIPS_CACHE_HEADROOM_MB"] = bad
            with contextlib.redirect_stdout(io.StringIO()):
                rec = cb.register("clips", cap=7, headroom=3)
            self.assertEqual((rec["cap"], rec["headroom"]), (7, 3), bad)

    def test_a_directory_that_holds_the_root_or_overlaps_another_cache_is_refused(self):
        self.cache("a")
        for name, d in (("b", os.path.join(self.tmp, "a")),            # shares a's
                        ("c", os.path.join(self.tmp, "a", "inner")),   # inside a's
                        ("d", self.tmp),                               # holds a's, and the root
                        ("e", self.root)):                             # the root itself
            with self.assertRaises(cb.CacheRefused) as caught:
                cb.register(name, dir=d)
            self.assertIn("not registering", str(caught.exception))
            self.assertFalse(cb.registered(name))
        self.assertIsNotNone(self.cache("a"))                         # re-registering is fine

    def _refused(self, name, d):
        """A refused directory raises (a refused cache would be an uncapped one, so the start
        stops), and the name stays unregistered."""
        with self.assertRaises(cb.CacheRefused) as caught:
            cb.register(name, dir=d)
        self.assertIn("not registering", str(caught.exception))
        self.assertFalse(cb.registered(name))
        return str(caught.exception)

    def test_a_directory_with_a_git_entry_at_its_top_level_is_refused(self):
        checkout = os.path.join(self.tmp, "checkout")
        os.makedirs(os.path.join(checkout, ".git", "objects"))
        self.assertIn(".git", self._refused("a", checkout))
        worktree = os.path.join(self.tmp, "worktree")     # a worktree's .git is a file
        os.makedirs(worktree)
        with open(os.path.join(worktree, ".git"), "w") as fh:
            fh.write("gitdir: elsewhere\n")
        self._refused("b", worktree)
        self.assertIsNotNone(self.cache("c", dir=os.path.join(checkout, "sub")))  # below it

    def test_the_home_directory_or_one_that_holds_it_is_refused(self):
        home = os.path.join(self.tmp, "home")
        os.makedirs(home)
        saved = os.environ.get("HOME")
        self.addCleanup(lambda: os.environ.pop("HOME", None) if saved is None
                        else os.environ.__setitem__("HOME", saved))
        os.environ["HOME"] = home
        self.assertIn("home directory", self._refused("a", home))
        os.environ["NETRADIO_B_CACHE_DIR"] = "~"          # the mistype arrives by the setting
        self._refused("b", None)
        self._refused("c", self.tmp)                      # holds home (and the root)
        self.assertIsNotNone(self.cache("d", dir=os.path.join(home, "cache-d")))

    def test_the_download_root_or_one_that_holds_it_is_refused_and_one_inside_is_not(self):
        dl = os.path.join(self.tmp, "media", "dl")
        os.makedirs(dl)
        os.environ["NETRADIO_DOWNLOAD_ROOT"] = dl
        self.assertIn("download root", self._refused("a", dl))
        self._refused("b", os.path.join(self.tmp, "media"))
        self.assertIsNotNone(self.cache("c", dir=os.path.join(dl, "inside")))
        cb._REGISTRY.pop("c")
        os.environ.pop("NETRADIO_DOWNLOAD_ROOT")
        self.assertIsNotNone(self.cache("e", dir=dl))     # the rule reads the variable

    def test_a_case_variant_of_a_guarded_directory_is_refused(self):
        """On a case-insensitive volume a mistyped case names the same directory."""
        home = os.path.join(self.tmp, "home")
        os.makedirs(home)
        variant = os.path.join(self.tmp, "HOME")
        if not os.path.isdir(variant):
            self.skipTest("this volume is case-sensitive: the variant is another directory")
        saved = os.environ.get("HOME")
        self.addCleanup(lambda: os.environ.pop("HOME", None) if saved is None
                        else os.environ.__setitem__("HOME", saved))
        os.environ["HOME"] = home
        self.assertIn("home directory", self._refused("a", variant))
        dl = os.path.join(self.tmp, "dl")
        os.makedirs(dl)
        os.environ["NETRADIO_DOWNLOAD_ROOT"] = dl
        self.assertIn("download root", self._refused("b", os.path.join(self.tmp, "DL")))

    def test_a_case_variant_of_a_directory_not_yet_created_is_refused(self):
        """The cache root and another cache's directory may not exist yet at registration."""
        if not os.path.isdir(self.tmp.swapcase()):
            self.skipTest("this volume is case-sensitive: the variant is another directory")
        self.assertFalse(os.path.exists(self.root))
        self.assertIn("cache root", self._refused("a", self.root.swapcase()))
        first = os.path.join(self.tmp, "later", "c1")
        self.assertIsNotNone(cb.register("b", dir=first))
        self.assertIn("overlaps", self._refused("c", os.path.join(self.tmp, "later", "C1")))

    def test_a_refused_directory_is_never_evicted_from(self):
        checkout = os.path.join(self.tmp, "checkout")
        os.makedirs(os.path.join(checkout, ".git"))
        old = os.path.join(checkout, "precious")
        with open(old, "wb") as fh:
            fh.write(b"x" * (5 * KB))
        os.environ["NETRADIO_CLIPS_CACHE_DIR"] = checkout
        with self.assertRaises(cb.CacheRefused):
            cb.register("clips", cap=KB)
        cb.run_eviction()
        self.assertTrue(os.path.isfile(old))

    def test_the_event_log_sits_under_the_download_root_when_there_is_one(self):
        self.assertEqual(cb.events_path(), os.path.join(self.root, "events.jsonl"))
        os.environ["NETRADIO_DOWNLOAD_ROOT"] = os.path.join(self.tmp, "dl")
        self.assertEqual(cb.events_path(), os.path.join(self.tmp, "dl", "events.jsonl"))

    def test_an_unknown_order_or_a_score_order_without_a_score_is_refused(self):
        with self.assertRaises(ValueError):
            cb.register("x", order="random")
        with self.assertRaises(ValueError):
            cb.register("x", order="by-score")


class RegistryAndEvictionRun(CacheBudgetBase):

    def test_reserve_evicts_oldest_first_to_fit(self):
        rec = self.cache("c", cap=3 * KB)
        self.file(rec, "a", age_s=300)
        self.file(rec, "b", age_s=200)
        self.file(rec, "c", age_s=100)
        self.assertTrue(cb.reserve("c", KB))
        self.assertEqual(self.names(rec), ["b", "c"])

    def test_newest_added_evicts_the_newest(self):
        rec = self.cache("c", cap=3 * KB, order="newest-added")
        self.file(rec, "a", age_s=300)
        self.file(rec, "b", age_s=200)
        self.file(rec, "c", age_s=100)
        self.assertTrue(cb.reserve("c", KB))
        self.assertEqual(self.names(rec), ["a", "b"])

    def test_by_score_evicts_the_lowest_score(self):
        scores = {"a": 5, "b": 1, "c": 9}
        rec = self.cache("c", cap=3 * KB, order="by-score",
                         score=lambda p: scores[os.path.basename(p)])
        for n in "abc":
            self.file(rec, n)
        self.assertTrue(cb.reserve("c", KB))
        self.assertEqual(self.names(rec), ["a", "c"])

    def test_a_pinned_entry_is_skipped_and_counted(self):
        rec = self.cache("c", cap=3 * KB, pinned=lambda p: p.endswith("a"))
        self.file(rec, "a", age_s=300)
        self.file(rec, "b", age_s=200)
        self.file(rec, "c", age_s=100)
        self.assertTrue(cb.reserve("c", KB))
        self.assertEqual(self.names(rec), ["a", "c"])
        row = cb.status()["caches"][0]
        self.assertEqual(row["pinned"], 1)
        self.assertEqual(row["entries"], 2)

    def test_a_write_in_progress_is_counted_and_never_evicted(self):
        rec = self.cache("c", cap=2 * KB)
        self.file(rec, "old.part", age_s=900)
        self.file(rec, "b", age_s=100)
        self.file(rec, "c", age_s=50)
        cb.run_eviction()
        self.assertEqual(self.names(rec), ["c", "old.part"])

    def test_a_write_that_died_part_way_is_evicted_after_an_hour(self):
        rec = self.cache("c", cap=2 * KB)
        self.file(rec, "dead.tmp", age_s=2 * 3600)
        self.file(rec, "b", age_s=100)
        self.file(rec, "c", age_s=50)
        cb.run_eviction()
        self.assertEqual(self.names(rec), ["b", "c"])
        stale = self.file(rec, "dead2.part", age_s=2 * 3600)
        self.assertTrue(cb.remove("c", stale, "cleanup"))
        self.assertTrue(cb.remove("c", stale, "cleanup"))   # already gone: gone, not pinned

    def test_the_in_progress_age_is_a_setting(self):
        self.assertEqual(cb.in_progress_s(), 60 * 60)           # default 60 minutes
        os.environ["NETRADIO_CACHE_IN_PROGRESS_MIN"] = "10"
        self.assertEqual(cb.in_progress_s(), 10 * 60)
        rec = self.cache("c", cap=2 * KB)
        self.file(rec, "slow.tmp", age_s=5 * 60)                # held: younger than 10 minutes
        self.file(rec, "dead.part", age_s=15 * 60)              # older: a write that died
        self.file(rec, "b", age_s=100)
        self.file(rec, "c", age_s=50)
        cb.run_eviction()
        self.assertEqual(self.names(rec), ["c", "slow.tmp"])
        os.environ["NETRADIO_CACHE_IN_PROGRESS_MIN"] = "soon"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cb.in_progress_s(), 60 * 60)       # a bad value keeps the default

    def test_the_lock_file_and_the_event_log_are_never_entries(self):
        rec = self.cache("c", cap=KB)
        for fname in (cb.LOCK_NAME, cb.EVENTS_NAME):
            self.file(rec, fname, 5 * KB, age_s=900)
        self.file(rec, "a")
        cb.run_eviction()
        self.assertEqual(self.names(rec), sorted([cb.LOCK_NAME, cb.EVENTS_NAME, "a"]))
        self.assertEqual(cb.status()["caches"][0]["size"], KB)

    def test_evict_never_deletes_outside_the_directory(self):
        rec = self.cache("c")
        other = self.cache("d")
        outside = self.file(other, "x")
        self.assertFalse(cb._evict(rec, (outside, KB, 0), "cap"))
        self.assertTrue(os.path.exists(outside))

    def test_the_floor_pass_skips_a_cache_on_another_volume(self):
        here = self.cache("here", rank=2)
        away = self.cache("away", rank=1)
        self.file(here, "h", 4 * KB)
        self.file(away, "a", 4 * KB)
        self.addCleanup(setattr, cb, "_device", cb._device)
        cb._device = lambda p: 2 if os.path.realpath(p).startswith(
            os.path.realpath(away["dir"])) else 1
        self.base = 80 * KB
        cb._disk_usage = self._two_volumes(away["dir"], away_used=10 * KB)
        cb.run_eviction()
        self.assertEqual(self.names(away), ["a"])     # its own volume is under the floor
        self.assertEqual(self.names(here), [])

    def _two_volumes(self, away_dir, away_used):
        """A fake volume per device: the root's as the base fixture reads it, and a second one
        holding `away_dir` whose "used" is `away_used` plus every byte under that directory."""
        away_real = os.path.realpath(away_dir)

        def usage(path):
            if os.path.realpath(path).startswith(away_real):
                used = away_used + sum(os.path.getsize(os.path.join(d, f))
                                       for d, _s, fs in os.walk(away_dir) for f in fs)
                return (self.VOLUME, used, self.VOLUME - used)
            return self._fake_disk_usage(path)
        return usage

    def test_the_floor_is_kept_on_a_second_volume_by_its_own_reading(self):
        """A cache on another volume past the floor is relieved by that volume's
        reading, while the root's volume, under the floor, gives up nothing."""
        here = self.cache("here", rank=1)
        away = self.cache("away", rank=2)
        self.file(here, "h", 4 * KB)
        self.file(away, "a1", 4 * KB, age_s=60)
        self.file(away, "a2", 4 * KB)
        self.addCleanup(setattr, cb, "_device", cb._device)
        cb._device = lambda p: 2 if os.path.realpath(p).startswith(
            os.path.realpath(away["dir"])) else 1
        cb._disk_usage = self._two_volumes(away["dir"], away_used=76 * KB)   # 84 %: past 82
        cb.run_eviction()
        self.assertEqual(self.names(here), ["h"])
        self.assertEqual(self.names(away), ["a2"])    # the oldest went; 80 % is under the floor
        self.assertEqual([(e["event"], e["reason"]) for e in self.events()], [("evict", "floor")])

    def test_volume_reads_every_volume_a_cache_sits_on(self):
        here = self.cache("here", rank=1)
        away = self.cache("away", rank=2)
        self.addCleanup(setattr, cb, "_device", cb._device)
        cb._device = lambda p: 2 if os.path.realpath(p).startswith(
            os.path.realpath(away["dir"])) else 1
        self.addCleanup(setattr, cb, "_mount_of", cb._mount_of)
        cb._mount_of = lambda p: "/Volumes/Away" if cb._device(p) == 2 else "/"
        cb._disk_usage = self._two_volumes(away["dir"], away_used=85 * KB)
        st = cb.volume()
        self.assertEqual(len(st["volumes"]), 2)
        root_vol, away_vol = st["volumes"]
        self.assertEqual((root_vol["holds_root"], root_vol["past_floor"]), (True, False))
        self.assertEqual(root_vol["caches"], ["here"])
        self.assertEqual((away_vol["mount"], away_vol["caches"], away_vol["past_floor"]),
                         ("/Volumes/Away", ["away"], True))
        self.assertEqual(cb.status_row("away")["disk_pct"], 85.0)
        self.assertLess(cb.status_row(here["name"])["disk_pct"], 82)

    def test_commit_reads_the_floor_on_the_cache_s_own_volume(self):
        away = self.cache("away", rank=1)
        old = self.file(away, "old", 4 * KB, age_s=60)
        self.addCleanup(setattr, cb, "_device", cb._device)
        cb._device = lambda p: 2 if os.path.realpath(p).startswith(
            os.path.realpath(away["dir"])) else 1
        cb._disk_usage = self._two_volumes(away["dir"], away_used=76 * KB)
        new = self.file(away, "new", 4 * KB)
        cb.commit("away", new)
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(new))

    def test_all_pinned_is_refused_and_over_cap_reported(self):
        rec = self.cache("c", cap=2 * KB, pinned=lambda p: True)
        self.file(rec, "a")
        self.file(rec, "b")
        self.file(rec, "c")
        self.assertFalse(cb.reserve("c", KB))
        cb.run_eviction()
        self.assertEqual(self.names(rec), ["a", "b", "c"])
        self.assertTrue(cb.status()["caches"][0]["over_cap"])

    def test_a_size_that_is_not_a_byte_count_is_refused(self):
        """A negative size would raise the target past the cap and admit a write into room that
        was never there; NaN, infinity and a non-number are no size at all."""
        rec = self.cache("c", cap=2 * KB)
        self.file(rec, "a", age_s=20)
        self.file(rec, "b", age_s=10)
        for bad in (-KB, float("nan"), float("inf"), "1000", True):
            self.assertFalse(cb.reserve("c", bad), bad)
        self.assertEqual(self.names(rec), ["a", "b"])            # nothing evicted for them
        self.assertEqual([(e["event"], e["reason"]) for e in self.events()],
                         [("refuse", "size")] * 5)
        self.assertTrue(cb.reserve("c", 0))                     # zero is a size

    def test_a_reserve_whose_evictions_could_not_be_carried_out_is_refused(self):
        """Nothing is pinned, so the entries are chosen for eviction — but the unlinks fail (a
        read-only directory, a permission, an immutable flag) and the cache is still at its cap.
        The write is refused rather than admitted into room that was never freed."""
        rec = self.cache("c", cap=3 * KB)
        for n in "abc":
            self.file(rec, n)
        os.chmod(rec["dir"], 0o555)
        self.addCleanup(os.chmod, rec["dir"], 0o755)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertFalse(cb.reserve("c", KB))
        self.assertIn("could not evict", out.getvalue())
        self.assertEqual(self.names(rec), ["a", "b", "c"])
        self.assertEqual([(e["event"], e["reason"], e["op"]) for e in self.events()],
                         [("refuse", "cap", "reserve")])

    def test_a_lowered_cap_evicts_on_the_next_run(self):
        rec = self.cache("c", cap=10 * KB)
        for i, n in enumerate("abcd"):
            self.file(rec, n, age_s=400 - i * 100)
        cb.run_eviction()
        self.assertEqual(len(self.names(rec)), 4)
        os.environ["NETRADIO_C_CACHE_GB"] = str(2 * KB / cb.GB)   # 2 KB, set in the environment
        rec = self.cache("c", cap=10 * KB)
        summary = cb.run_eviction()
        self.assertEqual(self.names(rec), ["c", "d"])
        self.assertEqual(summary["evicted"]["c"], 2)
        self.assertFalse(cb.status()["caches"][0]["over_cap"])

    def test_max_age_evicts_by_time(self):
        rec = self.cache("c", max_age=7)
        self.file(rec, "old", age_s=10 * 86400)
        self.file(rec, "sub/older", age_s=20 * 86400)
        self.file(rec, "new", age_s=86400)
        cb.run_eviction()
        self.assertEqual(self.names(rec), ["new", "sub"])
        self.assertEqual(os.listdir(os.path.join(rec["dir"], "sub")), [])
        self.assertEqual({e["reason"] for e in self.events() if e["event"] == "evict"}, {"age"})

    def test_the_floor_refuses_every_cache_at_once(self):
        a = self.cache("a", cap=None)
        b = self.cache("b", cap=10 * KB)
        self.file(a, "x")
        self.file(b, "y")
        self.base = 90 * KB                         # 92 % used
        for name in ("a", "b"):
            self.assertFalse(cb.reserve(name, None))
            self.assertFalse(cb.reserve(name, 10))
        self.assertEqual(self.names(a), ["x"])       # a refusal evicts nothing
        self.assertEqual(self.names(b), ["y"])
        self.assertEqual({e["reason"] for e in self.events()}, {"floor"})

    def test_a_planned_write_that_would_pass_the_floor_is_refused(self):
        rec = self.cache("a")
        self.base = 80 * KB
        self.assertTrue(cb.reserve("a", KB))
        self.assertFalse(cb.reserve("a", 3 * KB))
        self.assertTrue(rec)

    def test_a_cache_off_the_floor_is_admitted_past_it_up_to_its_cap(self):
        small = self.cache("small", cap=4 * KB, floor=False)
        other = self.cache("other", cap=10 * KB)
        self.base = 90 * KB                         # 90 % used: past the floor
        self.assertFalse(cb.reserve("other", KB))   # an ordinary cache is still refused
        self.assertTrue(cb.reserve("small", KB))
        self.assertTrue(cb.reserve("small", None))
        for i, n in enumerate("abcd"):
            self.file(small, n, age_s=400 - i * 100)
        self.assertTrue(cb.reserve("small", KB))    # the cap still binds: the oldest goes
        self.assertEqual(self.names(small), ["b", "c", "d"])
        self.assertTrue(other)
        self.assertEqual({(e["cache"], e["event"], e["reason"]) for e in self.events()},
                         {("other", "refuse", "floor"), ("small", "evict", "cap")})

    def test_a_cache_off_the_floor_gives_up_nothing_to_it(self):
        first = self.cache("first", rank=1)
        small = self.cache("small", cap=10 * KB, floor=False)
        self.file(first, "f1", 4 * KB, age_s=300)
        self.file(small, "s1", 4 * KB, age_s=900)
        os.environ["NETRADIO_DISK_MAX_PCT"] = "50"
        self.base = 60 * KB
        summary = cb.run_eviction()
        self.assertEqual(self.names(first), [])
        self.assertEqual(self.names(small), ["s1"])
        self.assertEqual(summary["evicted"]["small"], 0)
        self.assertFalse(cb.settings("small")["floor"])
        self.assertTrue(cb.settings("first")["floor"])

    def test_off_the_floor_needs_a_cap_and_no_rank(self):
        with self.assertRaises(ValueError):
            self.cache("ranked", cap=KB, floor=False, rank=3)
        with unittest.mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            rec = self.cache("uncapped", cap=None, floor=False)   # no cap: back under the floor
        self.assertIn("stays under the disk floor", out.getvalue())
        self.assertTrue(rec["floor"])
        self.assertNotIn("uncapped", cb.refusals())
        self.base = 90 * KB
        self.assertFalse(cb.reserve("uncapped", KB))

    def test_a_breached_floor_evicts_by_the_ranking_each_cache_in_its_own_order(self):
        first = self.cache("first", rank=1)
        second = self.cache("second", rank=2, order="newest-added")
        never = self.cache("never", rank=None)
        self.file(first, "f1", 4 * KB, age_s=300)
        self.file(first, "f2", 4 * KB, age_s=200)
        self.file(second, "s1", 4 * KB, age_s=300)
        self.file(second, "s2", 4 * KB, age_s=100)
        self.file(never, "n1", 4 * KB, age_s=900)
        # 60 + 20 = 80 KB used; the floor is 70 %: 12 KB must go, which is 3 entries
        os.environ["NETRADIO_DISK_MAX_PCT"] = "70"
        self.base = 60 * KB
        summary = cb.run_eviction()
        self.assertEqual(self.names(first), [])
        self.assertEqual(self.names(second), ["s1"])   # its own order: the newest went first
        self.assertEqual(self.names(never), ["n1"])
        self.assertEqual(summary["evicted"], {"first": 2, "second": 1, "never": 0})
        self.assertEqual({e["reason"] for e in self.events()}, {"floor"})

    def test_under_the_floor_and_the_caps_nothing_is_evicted(self):
        rec = self.cache("c", cap=10 * KB, rank=1)
        self.file(rec, "a")
        self.base = 50 * KB
        cb.run_eviction()
        self.assertEqual(self.names(rec), ["a"])
        self.assertEqual(self.events(), [])

    def test_two_runs_on_one_directory_serialise(self):
        active = []
        overlap = []

        def slow_pin(_path):
            active.append(1)
            if len(active) > 1:
                overlap.append(1)
            time.sleep(0.02)
            active.pop()
            return True

        rec = self.cache("c", cap=KB, pinned=slow_pin)
        for n in "abcde":
            self.file(rec, n)
        threads = [threading.Thread(target=cb.run_eviction) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(overlap, [])

    def test_the_lock_is_machine_wide(self):
        """A second process holding the lock file holds every run here."""
        self.cache("c")
        os.makedirs(self.root, exist_ok=True)
        holder = subprocess.Popen(
            [sys.executable, "-c",
             "import fcntl, os, sys, time\n"
             "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT)\n"
             "fcntl.flock(fd, fcntl.LOCK_EX)\n"
             "print('held', flush=True)\n"
             "time.sleep(0.6)\n",
             os.path.join(self.root, cb.LOCK_NAME)],
            stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.wait)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        started = time.monotonic()
        cb.run_eviction()
        self.assertGreater(time.monotonic() - started, 0.3)
        holder.stdout.close()


class DeletionsThroughTheApi(CacheBudgetBase):

    def test_remove_deletes_records_the_reason_and_updates_the_accounting(self):
        rec = self.cache("c")
        a = self.file(rec, "a", 3 * KB)
        self.file(rec, "b", 2 * KB)
        self.assertEqual(cb.status()["caches"][0]["size"], 5 * KB)
        self.assertTrue(cb.remove("c", a, "heard"))
        row = cb.status()["caches"][0]
        self.assertEqual((row["size"], row["entries"], row["removed_since_start"]), (2 * KB, 1, 1))
        [ev] = self.events()
        self.assertEqual((ev["event"], ev["entry"], ev["reason"], ev["bytes"]),
                         ("remove", "a", "heard", 3 * KB))

    def test_remove_refuses_a_path_outside_the_cache(self):
        rec = self.cache("c")
        other = self.cache("d")
        outside = self.file(other, "x")
        self.assertFalse(cb.remove("c", outside, "heard"))
        self.assertFalse(cb.remove("c", os.path.join(rec["dir"], "..", "d", "x"), "heard"))
        self.assertFalse(cb.remove("c", rec["dir"], "heard"))
        self.assertTrue(os.path.exists(outside))
        self.assertEqual([(e["event"], e["reason"], e["why"]) for e in self.events()],
                         [("refuse", "heard", "outside the cache")] * 3)

    def test_remove_refuses_a_pinned_entry(self):
        rec = self.cache("c", pinned=lambda p: True)
        a = self.file(rec, "a")
        self.assertFalse(cb.remove("c", a, "broken-entry"))
        self.assertTrue(os.path.exists(a))
        [ev] = self.events()
        self.assertEqual((ev["event"], ev["reason"], ev["why"]),
                         ("refuse", "broken-entry", "pinned"))


class Companions(CacheBudgetBase):
    """A file that belongs to an entry (`companions`): counted with it, never a candidate alone,
    deleted with it and before it."""

    @staticmethod
    def side(path):
        return path + ".side"

    def comp_cache(self, **kw):
        kw.setdefault("companions", lambda p: [] if p.endswith(".side") else [self.side(p)])
        return self.cache("c", **kw)

    def pair(self, rec, name, size=KB, side=100, age_s=0):
        main = self.file(rec, name, size, age_s)
        self.file(rec, name + ".side", side, age_s)
        return main

    def test_a_companion_counts_with_its_entry_and_is_not_an_entry_of_its_own(self):
        rec = self.comp_cache()
        a = self.pair(rec, "a", 3 * KB, 100)
        row = cb.status()["caches"][0]
        self.assertEqual((row["size"], row["entries"]), (3 * KB + 100, 1))
        self.assertEqual([e[0] for e in cb._candidates(rec, cb._scan(rec))], [a])

    def test_a_companion_with_no_entry_is_an_entry_of_its_own(self):
        rec = self.comp_cache()
        lone = self.file(rec, "gone.side", 100)
        self.assertEqual([e[0] for e in cb._scan(rec)], [lone])

    def test_an_eviction_deletes_the_companion_first(self):
        rec = self.comp_cache(cap=2 * KB)
        self.pair(rec, "old", KB, 100, age_s=60)
        self.pair(rec, "new", KB, 100)
        order = []
        real = os.unlink
        with unittest.mock.patch.object(cb.os, "unlink",
                                        side_effect=lambda p: order.append(os.path.basename(p))
                                        or real(p)):
            cb.run_eviction("c")
        self.assertEqual(order, ["old.side", "old"])
        self.assertEqual(self.names(rec), ["new", "new.side"])
        [ev] = [e for e in self.events() if e["event"] == "evict"]
        self.assertEqual((ev["entry"], ev["bytes"]), ("old", KB + 100))

    def test_remove_deletes_the_companion_first_and_counts_its_bytes(self):
        rec = self.comp_cache()
        a = self.pair(rec, "a", KB, 100)
        order = []
        real = os.unlink
        with unittest.mock.patch.object(cb.os, "unlink",
                                        side_effect=lambda p: order.append(os.path.basename(p))
                                        or real(p)):
            self.assertTrue(cb.remove("c", a, "heard"))
        self.assertEqual(order, ["a.side", "a"])
        [ev] = self.events()
        self.assertEqual((ev["event"], ev["bytes"]), ("remove", KB + 100))

    def test_an_entry_no_longer_at_its_path_keeps_its_companion(self):
        rec = self.comp_cache()
        a = self.pair(rec, "a")
        os.unlink(a)
        self.assertTrue(cb.remove("c", a, "heard"))
        self.assertTrue(os.path.exists(self.side(a)))

    def test_a_held_entry_or_companion_keeps_both(self):
        held = set()
        rec = self.comp_cache(cap=KB, pinned=lambda p: p in held)
        a = self.pair(rec, "a", 2 * KB, 100)
        held.add(self.side(a))
        cb.run_eviction("c")
        self.assertFalse(cb.remove("c", a, "heard"))
        self.assertEqual(self.names(rec), ["a", "a.side"])
        held.clear()
        held.add(a)
        self.assertFalse(cb.remove("c", a, "heard"))
        self.assertEqual(self.names(rec), ["a", "a.side"])

    def test_an_eviction_of_an_entry_moved_away_records_nothing(self):
        rec = self.comp_cache(cap=KB)
        a = self.pair(rec, "a", 2 * KB, 100)
        entries = cb._scan(rec)
        os.rename(a, a + ".moved")
        os.rename(self.side(a), self.side(a) + ".moved")
        with cb._machine_lock():
            self.assertTrue(cb._evict(rec, entries[0], "cap"))
        self.assertEqual(cb._STATS["c"]["evicted"], 0)
        self.assertEqual([e for e in self.events() if e["event"] == "evict"], [])

    def test_locked_lets_a_removal_and_a_commit_run_inside_it(self):
        rec = self.comp_cache()
        a = self.pair(rec, "a")
        b = self.file(rec, "b")
        done = []

        def inside():
            with cb.locked():
                done.append(cb.remove("c", a, "heard"))
                cb.commit("c", b)
                done.append(True)
        t = threading.Thread(target=inside, daemon=True)
        t.start()
        t.join(5)
        self.assertFalse(t.is_alive(), "a call inside locked() waited on the lock forever")
        self.assertEqual(done, [True, True])

    def test_locked_still_excludes_another_thread(self):
        rec = self.comp_cache()
        a = self.pair(rec, "a")
        order = []
        with cb.locked():
            t = threading.Thread(target=lambda: order.append(("removed", cb.remove("c", a, "x"))))
            t.start()
            t.join(0.3)
            order.append("released")
        t.join(5)
        self.assertEqual(order, ["released", ("removed", True)])

    def test_a_commit_of_the_companion_protects_its_entry(self):
        # A writer that lands the companion last, as its completion mark, commits that path.
        rec = self.comp_cache(cap=KB + 150, order="newest-added")
        self.pair(rec, "old", KB, 100, age_s=60)
        new = self.pair(rec, "new", KB, 100)
        cb.commit("c", self.side(new))
        self.assertEqual(self.names(rec), ["new", "new.side"])
        admit = [e for e in self.events() if e["event"] == "admit"]
        self.assertEqual(admit[0]["bytes"], 100)

    def test_the_admit_record_counts_the_companions(self):
        rec = self.comp_cache()
        a = self.pair(rec, "a", KB, 100)
        cb.commit("c", a)
        [ev] = [e for e in self.events() if e["event"] == "admit"]
        self.assertEqual(ev["bytes"], KB + 100)

    def test_a_companion_that_cannot_be_deleted_is_named_in_the_refusal(self):
        rec = self.comp_cache()
        a = self.pair(rec, "a")
        real = os.unlink

        def unlink(p):
            if p.endswith(".side"):
                raise PermissionError(13, "Permission denied", p)
            return real(p)
        with unittest.mock.patch.object(cb.os, "unlink", side_effect=unlink), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(cb.remove("c", a, "heard"))
        self.assertEqual(self.names(rec), ["a", "a.side"])
        [ev] = self.events()
        self.assertEqual(ev["event"], "refuse")
        self.assertTrue(ev["why"].startswith("companion: "), ev["why"])
        self.assertIn("Permission denied", ev["why"])

    def test_an_entry_that_stays_after_its_companions_went_is_printed(self):
        rec = self.comp_cache()
        a = self.pair(rec, "a")
        real = os.unlink

        def unlink(p):
            if not p.endswith(".side"):
                raise PermissionError(13, "Permission denied", p)
            return real(p)
        out = io.StringIO()
        with unittest.mock.patch.object(cb.os, "unlink", side_effect=unlink), \
                contextlib.redirect_stdout(out):
            self.assertFalse(cb.remove("c", a, "heard"))
        self.assertEqual(self.names(rec), ["a"])
        self.assertIn("stays without its companions", out.getvalue())

    def test_many_pairs_each_count_their_companion_once(self):
        # The scan folds each companion into its entry in one pass (no per-file sum over every
        # pair); each file is asked for its companions once.
        asked = []

        def companions(p):
            asked.append(p)
            return [] if p.endswith(".side") else [self.side(p)]
        rec = self.comp_cache(companions=companions)
        for i in range(50):
            self.pair(rec, "e%02d" % i, KB, 100)
        entries = cb._scan(rec)
        self.assertEqual(len(entries), 50)
        self.assertEqual({e[1] for e in entries}, {KB + 100})
        self.assertEqual(max(collections.Counter(asked).values()), 1)
        # The candidates and the holds use the scan's answers: nothing is asked again.
        del asked[:]
        cb._candidates(rec, entries, protect={entries[0][0]})
        self.assertEqual(asked, [])

    def test_a_two_way_answer_still_counts_the_pair_and_enforces_the_cap(self):
        # The audio names its sidecar and the sidecar names its audio: one file is the entry,
        # the other its companion, and the cap still holds.
        def both(p):
            return [p[:-len(".side")]] if p.endswith(".side") else [self.side(p)]
        rec = self.comp_cache(cap=10 * KB, companions=both)
        for i in range(5):
            self.pair(rec, "e%d" % i, 10 * KB, KB, age_s=60 - i)
        row = cb.status()["caches"][0]
        self.assertEqual((row["size"], row["entries"]), (5 * 11 * KB, 5))
        cb.run_eviction("c")
        self.assertLessEqual(cb.status()["caches"][0]["size"], 10 * KB)

    def test_a_chain_counts_every_byte_once(self):
        # a names b, b names c: b is a's companion, and c, claimed by no entry, is its own.
        rec = self.cache("c", companions=lambda p: {"a": [p[:-1] + "b"],
                                                    "b": [p[:-1] + "c"]}.get(p[-1], []))
        self.file(rec, "a", 100)
        self.file(rec, "b", 200)
        self.file(rec, "c", 400)
        entries = cb._scan(rec)
        self.assertEqual(sum(e[1] for e in entries), 700)
        # The walk is in name order, so the fold is the same on every filesystem: a walk that
        # lists the files in reverse gives the same entries.
        self.assertEqual(sorted((os.path.basename(e[0]), e[1]) for e in entries),
                         [("a", 300), ("c", 400)])
        real = os.walk

        def reversed_walk(top, *a, **k):
            for dirpath, dirs, files in real(top, *a, **k):
                yield dirpath, dirs, list(reversed(sorted(files)))
        with unittest.mock.patch.object(cb.os, "walk", side_effect=reversed_walk):
            again = cb._scan(rec)
        self.assertEqual(sorted((os.path.basename(e[0]), e[1]) for e in again),
                         [("a", 300), ("c", 400)])

    def test_two_entries_naming_one_companion_count_it_once_and_either_deletes_it(self):
        # The documented rule: overlapping companion sets count the file with one entry and
        # delete it with either.
        rec = self.cache("c", companions=lambda p: [] if p.endswith(".shared")
                         else [os.path.join(os.path.dirname(p), "x.shared")])
        a = self.file(rec, "a", 100)
        b = self.file(rec, "b", 200)
        shared = self.file(rec, "x.shared", 50)
        entries = cb._scan(rec)
        self.assertEqual(sorted(os.path.basename(e[0]) for e in entries), ["a", "b"])
        self.assertEqual(sum(e[1] for e in entries), 350, "the shared file counted once")
        self.assertTrue(cb.remove("c", b, "heard"))
        self.assertFalse(os.path.exists(shared), "deleted with either entry")
        self.assertTrue(os.path.exists(a))

    def test_a_companion_that_fails_after_another_went_names_both(self):
        rec = self.comp_cache(companions=lambda p: [] if p.endswith((".side", ".x"))
                              else [p + ".side", p + ".x"])
        a = self.file(rec, "a")
        self.file(rec, "a.side", 100)
        self.file(rec, "a.x", 100)
        real = os.unlink

        def unlink(p):
            if p.endswith(".x"):
                raise PermissionError(13, "Permission denied", p)
            return real(p)
        out = io.StringIO()
        with unittest.mock.patch.object(cb.os, "unlink", side_effect=unlink), \
                contextlib.redirect_stdout(out):
            self.assertFalse(cb.remove("c", a, "heard"))
        self.assertIn("these companions were removed: %s" % (a + ".side"), out.getvalue())

    def test_an_eviction_refused_by_a_companion_is_recorded(self):
        rec = self.comp_cache(cap=KB)
        self.pair(rec, "a", 2 * KB, 100)
        real = os.unlink

        def unlink(p):
            if p.endswith(".side"):
                raise PermissionError(13, "Permission denied", p)
            return real(p)
        with unittest.mock.patch.object(cb.os, "unlink", side_effect=unlink), \
                contextlib.redirect_stdout(io.StringIO()):
            cb.run_eviction("c")
        [ev] = [e for e in self.events() if e["event"] == "refuse"]
        self.assertEqual((ev["op"], ev["reason"], ev["entry"]), ("evict", "cap", "a"))
        self.assertTrue(ev["why"].startswith("companion: "), ev["why"])

    def test_an_entry_without_companions_is_asked_again_at_deletion(self):
        held = set()
        rec = self.cache("c", pinned=lambda p: p in held)
        a = self.file(rec, "a")
        held.add(a)                         # pinned between the scan and the deletion
        self.assertEqual(cb._unlink_entry(rec, a), "pinned")
        self.assertTrue(os.path.exists(a))

    def test_locked_is_a_no_op_while_dark_and_the_machine_lock_otherwise(self):
        with cb.locked():
            self.assertTrue(os.path.exists(os.path.join(self.root, cb.LOCK_NAME)))
        os.environ.pop("NETRADIO_CACHE_ROOT")
        with cb.locked():
            pass


class HeadroomAndOverflow(CacheBudgetBase):

    def test_a_planned_reserve_stops_at_cap_minus_headroom(self):
        rec = self.cache("c", cap=4 * KB, headroom=KB, pinned=lambda p: True)
        self.file(rec, "a", 2 * KB)
        self.assertTrue(cb.reserve("c", KB))             # 3 KB: exactly cap - headroom
        self.assertFalse(cb.reserve("c", KB + 1))        # past it, and nothing to evict

    def test_a_planned_reserve_evicts_down_to_cap_minus_headroom(self):
        rec = self.cache("c", cap=4 * KB, headroom=KB)
        self.file(rec, "a", age_s=300)
        self.file(rec, "b", age_s=200)
        self.file(rec, "c", age_s=100)
        self.assertTrue(cb.reserve("c", KB))
        self.assertEqual(self.names(rec), ["b", "c"])

    def test_an_unplanned_write_may_run_into_the_headroom_and_past_the_cap(self):
        rec = self.cache("c", cap=4 * KB, headroom=KB)
        self.file(rec, "a", age_s=300)
        self.file(rec, "b", age_s=200)
        self.file(rec, "c", KB // 2, age_s=100)          # 2.5 KB: inside the headroom's reach
        self.assertTrue(cb.reserve("c", None))           # under the cap: admitted, nothing evicted
        self.assertEqual(self.names(rec), ["a", "b", "c"])
        new = self.file(rec, "new", 3 * KB)              # ran long: 5.5 KB, past the cap
        self.assertTrue(os.path.exists(new))             # never stopped part-way
        cb.commit("c", new)
        self.assertEqual(self.names(rec), ["c", "new"])  # oldest others went, never the new file

    def test_an_unplanned_reserve_at_the_cap_evicts_below_it(self):
        rec = self.cache("c", cap=2 * KB)
        self.file(rec, "a", age_s=300)
        self.file(rec, "b", age_s=200)
        self.assertTrue(cb.reserve("c", None))
        self.assertEqual(self.names(rec), ["b"])

    def test_commit_never_evicts_the_file_just_written_even_when_it_is_the_oldest(self):
        rec = self.cache("c", cap=2 * KB)
        self.file(rec, "a", age_s=200)
        self.file(rec, "b", age_s=100)
        new = self.file(rec, "new", age_s=9999)          # a copy that kept its old mtime
        cb.commit("c", new)
        self.assertEqual(self.names(rec), ["b", "new"])

    def test_commit_on_a_breached_floor_runs_the_eviction_at_once(self):
        other = self.cache("other", rank=1)
        rec = self.cache("c", rank=2)
        self.file(other, "o1", 5 * KB)
        new = self.file(rec, "new", 5 * KB)
        self.base = 75 * KB                              # 85 %: past the floor
        cb.commit("c", new)
        self.assertEqual(self.names(other), [])
        self.assertEqual(self.names(rec), ["new"])

    def test_commit_off_the_floor_past_it_evicts_nothing_elsewhere(self):
        other = self.cache("other", rank=1)
        rec = self.cache("small", cap=10 * KB, floor=False)
        self.file(other, "o1", 5 * KB)
        new = self.file(rec, "new", 5 * KB)
        self.base = 75 * KB                              # 85 %: past the floor
        cb.commit("small", new)
        self.assertEqual(self.names(other), ["o1"])      # its landing runs no floor pass
        self.assertEqual(self.names(rec), ["new"])

    def test_commit_under_the_cap_and_the_floor_evicts_nothing(self):
        rec = self.cache("c", cap=4 * KB)
        self.file(rec, "a")
        new = self.file(rec, "new")
        cb.commit("c", new)
        self.assertEqual(self.names(rec), ["a", "new"])
        self.assertEqual([e["event"] for e in self.events()], ["admit"])

    def test_commit_refuses_a_path_outside_the_cache(self):
        self.cache("c")
        with self.assertRaises(ValueError):
            cb.commit("c", os.path.join(self.tmp, "elsewhere"))

    def test_an_unregistered_name_raises_and_changes_nothing(self):
        """Fail closed: a misspelt name never writes uncapped, and never removes silently."""
        stray = self.file(self.cache("c"), "x")
        for call in (lambda: cb.reserve("nobody", 10 ** 12),
                     lambda: cb.commit("nobody", stray),
                     lambda: cb.remove("nobody", stray, "heard")):
            with self.assertRaises(KeyError):
                call()
        self.assertTrue(os.path.isfile(stray))
        self.assertEqual(self.events(), [])
        self.assertFalse(cb.run_eviction("nobody")["ran"])


class EventLog(CacheBudgetBase):

    def test_every_admit_evict_and_remove_writes_one_record(self):
        rec = self.cache("c", cap=2 * KB)
        a = self.file(rec, "a", age_s=300)
        cb.commit("c", a)
        b = self.file(rec, "b", age_s=200)
        cb.commit("c", b)
        new = self.file(rec, "new")
        cb.commit("c", new)                              # over the cap: evicts a
        cb.remove("c", b, "heard")
        self.assertEqual([(e["event"], e["entry"]) for e in self.events()],
                         [("admit", "a"), ("admit", "b"), ("admit", "new"),
                          ("evict", "a"), ("remove", "b")])
        for e in self.events():
            self.assertEqual(e["cache"], "c")
            self.assertIn("at", e)

    def test_a_full_run_drops_records_older_than_the_retention(self):
        self.cache("c")
        os.makedirs(self.root, exist_ok=True)
        with open(cb.events_path(), "w") as fh:
            fh.write(json.dumps({"at": "2020-01-01T00:00:00+00:00", "event": "admit"}) + "\n")
            fh.write(json.dumps({"at": "2020-01-01T00:00:00", "event": "admit"}) + "\n")
            fh.write("torn\n")
            fh.write(json.dumps({"at": cb._now().isoformat(), "event": "admit"}) + "\n")
        cb.run_eviction()
        self.assertEqual(len(self.events()), 1)


class Status(CacheBudgetBase):

    def test_one_row_per_cache(self):
        rec = self.cache("clips", cap=250 * cb.MB, refill="re-decode", rank=11)
        self.file(rec, "a", 2 * KB)
        cb.run_eviction()
        st = cb.status()
        self.assertTrue(st["enabled"])
        self.assertEqual(st["floor_pct"], 82)
        [row] = st["caches"]
        for key, want in (("name", "clips"), ("cap", 250 * cb.MB), ("size", 2 * KB),
                          ("entries", 1), ("pinned", 0), ("refill", "re-decode"),
                          ("rank", 11), ("evicted_since_start", 0)):
            self.assertEqual(row[key], want, key)
        self.assertIsNotNone(row["last_run"])


class ReadApi(CacheBudgetBase):
    """The public reads: what a page or a guard asks of the policy without its private names."""

    def test_settings_reads_the_registry_row_without_a_scan(self):
        self.cache("c", cap=3 * KB, headroom=KB, max_age=2, rank=5, refill="re-decode")
        self.addCleanup(setattr, cb, "_scan", cb._scan)
        cb._scan = lambda rec: self.fail("settings() scanned the cache")
        self.assertEqual(cb.settings("c"), {
            "name": "c", "dir": os.path.join(self.tmp, "c"), "cap": 3 * KB, "headroom": KB,
            "max_age_days": 2, "order": "oldest-added", "refill": "re-decode", "rank": 5,
            "floor": True})
        self.assertIsNone(cb.settings("nobody"))
        self.assertEqual(cb.names(), ["c"])
        self.assertTrue(cb.volume()["enabled"])

    def test_usage_entries_and_status_row_agree_with_status(self):
        rec = self.cache("c", pinned=lambda p: p.endswith("keep"))
        self.file(rec, "a", 2 * KB)
        self.file(rec, "keep", KB)
        self.assertEqual(cb.usage("c"), {"size": 3 * KB, "entries": 2, "pinned": 1})
        listing = cb.entries("c")
        self.assertEqual([(os.path.basename(e.path), e.size, e.held) for e in listing],
                         [("a", 2 * KB, False), ("keep", KB, True)])
        self.assertEqual(cb.status()["caches"], [cb.status_row("c")])
        self.assertEqual(cb.status_row("c", listing), cb.status_row("c"))
        self.assertIsNone(cb.usage("nobody"))
        self.assertEqual(cb.entries("nobody"), [])

    def test_entries_carry_each_entry_s_companions(self):
        rec = self.cache("c", companions=lambda p: [p + ".json"] if not p.endswith(".json") else [])
        audio = self.file(rec, "k.mp3", 2 * KB)
        self.file(rec, "k.mp3.json", 10)
        [entry] = cb.entries("c")
        self.assertEqual((entry.path, entry.size, entry.companions),
                         (audio, 2 * KB + 10, [audio + ".json"]))

    def test_held_here_counts_the_depth_inside_the_machine_lock(self):
        self.assertEqual(cb.held_here(), 0)
        with cb.locked():
            self.assertEqual(cb.held_here(), 1)
            with cb.locked():
                self.assertEqual(cb.held_here(), 2)
        self.assertEqual(cb.held_here(), 0)

    def test_record_event_writes_one_record_in_the_policy_s_shape(self):
        cb.record_event("land", "c", "a.mp3", 5, "test", mover="bucket")
        [row] = self.events()
        self.assertEqual({k: row[k] for k in ("event", "cache", "entry", "bytes", "reason",
                                              "mover")},
                         {"event": "land", "cache": "c", "entry": "a.mp3", "bytes": 5,
                          "reason": "test", "mover": "bucket"})

    def test_read_settings_applies_the_environment_without_registering(self):
        os.environ["NETRADIO_W_CACHE_GB"] = "2"
        os.environ["NETRADIO_W_CACHE_MAX_AGE_DAYS"] = "none"
        got = cb.read_settings("w", max_age=14)
        self.assertEqual(got, {"dir": os.path.join(self.root, "w"), "cap": 2 * cb.GB,
                               "max_age_days": None})
        self.assertFalse(cb.registered("w"))
        self.assertEqual(cb.parse_number("1.5", 0, "X"), 1.5)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cb.parse_number("lots", 7, "X"), 7)


class RegistryFile(CacheBudgetBase):
    """Each process's registrations in `<root>/registry/<pid>.json`, so a cache
    another process registered is visible and its directory is refused to a second cache."""

    def setUp(self):
        super().setUp()
        saved = os.environ.pop("NETRADIO_READ_ONLY", None)

        def restore():                  # a test that sets it never leaks it into the next module
            os.environ.pop("NETRADIO_READ_ONLY", None)
            if saved is not None:
                os.environ["NETRADIO_READ_ONLY"] = saved
        self.addCleanup(restore)
        self.addCleanup(cb._drop_own_row)
        self.addCleanup(cb._REFUSED.clear)

    def own_row(self):
        with open(os.path.join(cb.registry_dir(), "%d.json" % os.getpid())) as fh:
            return json.load(fh)

    def plant(self, pid, caches, hold=True):
        """Another process's row; `hold` keeps its lock taken, as a live owner does."""
        where = cb.registry_dir()
        os.makedirs(where, exist_ok=True)
        with open(os.path.join(where, "%d.json" % pid), "w") as fh:
            json.dump({"pid": pid, "process": "other", "caches": caches}, fh)
        lock = os.path.join(where, "%d.lock" % pid)
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644)
        self.addCleanup(os.close, fd)
        if hold:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX)
        return where

    def test_the_published_row_says_whether_the_cache_is_off_the_floor(self):
        self.cache("on", cap=2 * KB)
        self.cache("off", cap=2 * KB, floor=False)
        rows = {c["name"]: c for c in self.own_row()["caches"]}
        self.assertEqual((rows["on"]["floor"], rows["off"]["floor"]), (True, False))

    def test_register_writes_this_process_s_rows_and_holds_its_lock(self):
        self.cache("a", cap=2 * KB)
        self.cache("b", cap=None)
        row = self.own_row()
        self.assertEqual(row["pid"], os.getpid())
        self.assertEqual([c["name"] for c in row["caches"]], ["a", "b"])
        self.assertEqual(row["caches"][0], cb.settings("a"))
        self.assertTrue(cb._alive(os.path.join(cb.registry_dir(), "%d.lock" % os.getpid())))
        self.assertEqual(cb.other_processes(), [])          # its own row is not "other"
        cb._drop_own_row()
        self.assertFalse(os.path.exists(cb.registry_dir()))

    def test_read_only_writes_no_row(self):
        os.environ["NETRADIO_READ_ONLY"] = "1"
        self.cache("a")
        self.assertFalse(os.path.exists(cb.registry_dir()))

    def test_a_live_process_s_cache_is_seen_and_its_directory_refused_to_another_name(self):
        theirs = os.path.join(self.tmp, "align", "streamalign")
        self.plant(999999, [{"name": "streamalign", "dir": theirs, "cap": KB}])
        [proc] = cb.other_processes()
        self.assertEqual(proc["caches"][0]["name"], "streamalign")
        for d in (theirs, os.path.join(theirs, "inner"), os.path.join(self.tmp, "align")):
            with self.assertRaises(cb.CacheRefused) as caught:
                cb.register("mine", dir=d)
            self.assertIn("process 999999", str(caught.exception))
        self.assertIsNotNone(cb.register("streamalign", dir=theirs))   # the same cache: allowed
        self.assertIsNotNone(self.cache("elsewhere"))

    def test_a_row_whose_lock_is_free_is_an_ended_process_and_is_deleted(self):
        theirs = os.path.join(self.tmp, "x")
        where = self.plant(999998, [{"name": "x", "dir": theirs}], hold=False)
        os.environ["NETRADIO_READ_ONLY"] = "1"
        self.assertEqual(cb.other_processes(), [])
        self.assertTrue(os.path.exists(os.path.join(where, "999998.json")))   # read-only: kept
        os.environ.pop("NETRADIO_READ_ONLY")
        self.assertIsNotNone(cb.register("y", dir=theirs))    # nothing live claims it
        self.assertFalse(os.path.exists(os.path.join(where, "999998.json")))
        self.assertFalse(os.path.exists(os.path.join(where, "999998.lock")))

    def test_an_unreadable_row_is_skipped(self):
        where = self.plant(999997, [])
        with open(os.path.join(where, "999997.json"), "w") as fh:
            fh.write("{torn")
        self.assertEqual(cb.other_processes(), [])

    def test_two_processes_registering_overlapping_directories_at_once_one_is_refused(self):
        """The overlap check and the row's publication run under one lock on the registry
        directory, so two starts at the same moment can never both accept one directory."""
        import fcntl
        where = cb.registry_dir()
        os.makedirs(where)
        held = os.open(where, os.O_RDONLY)
        fcntl.flock(held, fcntl.LOCK_EX)            # both children wait here, then race
        code = ("import sys; sys.path.insert(0, %r); import cache_budget as cb\n"
                "print('ready', flush=True)\n"
                "try:\n    cb.register(sys.argv[1], dir=%r); print('registered', flush=True)\n"
                "except cb.CacheRefused:\n    print('refused', flush=True)\n"
                "sys.stdin.read()\n"
                % (os.path.dirname(os.path.abspath(cb.__file__)), os.path.join(self.tmp, "same")))
        kids = []
        for name in ("one", "two"):
            kid = subprocess.Popen([sys.executable, "-c", code, name], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, text=True,
                                   env=dict(os.environ, NETRADIO_CACHE_ROOT=self.root))
            self.addCleanup(lambda k=kid: k.poll() is None and k.kill())
            kids.append(kid)
        for kid in kids:
            self.assertEqual(kid.stdout.readline().strip(), "ready")
        time.sleep(0.3)                             # both are at the lock
        os.close(held)
        outcomes = sorted(kid.stdout.readline().strip() for kid in kids)
        for kid in kids:
            kid.stdin.close()
            kid.wait(timeout=30)
            kid.stdout.close()
        self.assertEqual(outcomes, ["refused", "registered"])

    def test_a_real_second_process_is_seen_while_it_runs_and_gone_after(self):
        child = subprocess.Popen(
            [sys.executable, "-c",
             "import sys; sys.path.insert(0, %r); import cache_budget as cb; "
             "cb.register('far', dir=%r); print('up', flush=True); sys.stdin.read()"
             % (os.path.dirname(os.path.abspath(cb.__file__)), os.path.join(self.tmp, "far"))],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            env=dict(os.environ, NETRADIO_CACHE_ROOT=self.root))
        self.addCleanup(lambda: child.poll() is None and child.kill())
        self.assertEqual(child.stdout.readline().strip(), "up")
        self.assertEqual([c["name"] for p in cb.other_processes() for c in p["caches"]], ["far"])
        with self.assertRaises(cb.CacheRefused):
            cb.register("near", dir=os.path.join(self.tmp, "far"))
        child.stdin.close()
        child.wait(timeout=30)
        child.stdout.close()
        self.assertEqual(cb.other_processes(), [])
        self.assertIsNotNone(cb.register("near", dir=os.path.join(self.tmp, "far")))

    def test_the_same_cache_in_another_letter_case_is_the_same_cache(self):
        theirs = os.path.join(self.tmp, "Shared")
        os.makedirs(theirs)
        mine = os.path.join(self.tmp, "shared")
        if not os.path.exists(mine):
            self.skipTest("this volume tells letter case apart")
        self.plant(999996, [{"name": "streamalign", "dir": theirs}])
        self.assertIsNotNone(cb.register("streamalign", dir=mine))     # one directory: allowed

    def test_another_process_s_clash_is_a_cache_clash_kept_in_refusals(self):
        """A clash with another live process's cache is that process's configuration, not this
        one's: `register_unless_clash` carries on without the cache and keeps the reason."""
        theirs = os.path.join(self.tmp, "theirs")
        self.plant(999995, [{"name": "far", "dir": theirs}])
        with self.assertRaises(cb.CacheClash) as caught:
            cb.register("near", dir=theirs)
        self.assertEqual((caught.exception.other, caught.exception.pid), ("far", 999995))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertIsNone(cb.register_unless_clash("near", dir=theirs))
        self.assertIn("runs without the policy", out.getvalue())
        self.assertFalse(cb.registered("near"))
        why = cb.refusals()["near"]
        self.assertEqual((why["reason"], why["other"], why["pid"], why["process"]),
                         ("clash", "far", 999995, "other"))
        self.assertIsNotNone(cb.register("near", dir=os.path.join(self.tmp, "moved")))
        self.assertNotIn("near", cb.refusals(), "a registration clears its refusal")

    def test_this_process_s_own_clash_still_raises_from_register_unless_clash(self):
        self.cache("a")
        with self.assertRaises(cb.CacheRefused) as caught:
            cb.register_unless_clash("b", dir=os.path.join(self.tmp, "a", "inner"))
        self.assertNotIsInstance(caught.exception, cb.CacheClash)
        self.assertEqual(cb.refusals()["b"]["reason"], "refused")

    def test_a_root_reached_through_a_symlink_never_deadlocks(self):
        """Two spellings of one root: the second registration must never lock the registry
        directory this thread already holds."""
        self.cache("a")
        alias = os.path.join(self.tmp, "alias")
        os.symlink(self.root, alias)
        os.environ["NETRADIO_CACHE_ROOT"] = alias
        done = []
        worker = threading.Thread(target=lambda: done.append(
            cb.register("b", dir=os.path.join(self.tmp, "b"))), daemon=True)
        worker.start()
        worker.join(timeout=10)
        self.assertFalse(worker.is_alive(), "register hung on its own registry lock")
        self.assertIsNotNone(done[0])
        self.assertEqual([c["name"] for c in self.own_row()["caches"]], ["a", "b"])

    def test_only_a_missing_lock_file_or_a_free_lock_means_ended(self):
        where = self.plant(2, [{"name": "x", "dir": os.path.join(self.tmp, "x")}], hold=False)
        self.assertFalse(cb._alive(os.path.join(where, "1.lock")))       # no lock file
        lock = os.path.join(where, "2.lock")
        os.chmod(lock, 0)
        self.addCleanup(os.chmod, lock, 0o644)
        if os.access(lock, os.R_OK | os.W_OK):
            self.skipTest("running with permission to open any file")
        self.assertTrue(cb._alive(lock), "a lock file it may not open cannot tell")
        self.assertEqual([p["pid"] for p in cb.other_processes()], [2])
        self.assertTrue(os.path.exists(os.path.join(where, "2.json")), "its row is kept")

    def test_a_failed_row_write_leaves_neither_the_tmp_nor_a_stale_row(self):
        self.cache("a")
        path = os.path.join(cb.registry_dir(), "%d.json" % os.getpid())
        self.assertTrue(os.path.exists(path))
        real_dump = json.dump

        def full(row, fh, **kw):
            fh.write("{")
            raise OSError(28, "No space left on device")
        cb.json.dump = full
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertIsNotNone(self.cache("b"))
        finally:
            cb.json.dump = real_dump
        self.assertIn("registry file write failed", out.getvalue())
        self.assertFalse(os.path.exists(path + ".tmp"))
        self.assertFalse(os.path.exists(path), "the old row listed fewer caches than held")
        self.cache("c")
        self.assertEqual([c["name"] for c in self.own_row()["caches"]], ["a", "b", "c"])

    def test_a_registry_lock_held_too_long_skips_the_registration(self):
        import fcntl
        where = cb.registry_dir()
        os.makedirs(where)
        held = os.open(where, os.O_RDONLY)
        self.addCleanup(os.close, held)
        fcntl.flock(held, fcntl.LOCK_EX)
        self.addCleanup(setattr, cb, "REGISTRY_LOCK_S", cb.REGISTRY_LOCK_S)
        cb.REGISTRY_LOCK_S = 0.2
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertIsNone(cb.register("a", dir=os.path.join(self.tmp, "a")))
        self.assertIn("registry lock", out.getvalue())
        self.assertFalse(cb.registered("a"))
        self.assertEqual(cb.refusals()["a"]["reason"], "lock")

    def test_a_registry_lock_held_too_long_never_holds_the_exit(self):
        import fcntl
        self.cache("a")
        where = cb.registry_dir()
        held = os.open(where, os.O_RDONLY)
        self.addCleanup(os.close, held)
        fcntl.flock(held, fcntl.LOCK_EX)
        self.addCleanup(setattr, cb, "REGISTRY_LOCK_S", cb.REGISTRY_LOCK_S)
        cb.REGISTRY_LOCK_S = 0.2
        started = time.monotonic()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cb._drop_own_row()
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn("registry lock", out.getvalue())
        self.assertEqual(os.listdir(where), [], "the row and its lock file still go")
        self.assertTrue(os.path.isdir(where), "the directory stays while another holds it")

    def test_a_registry_lock_error_still_removes_the_empty_directory(self):
        self.cache("a")
        where = cb.registry_dir()

        def no_flock(fd):
            raise OSError(45, "Operation not supported")
        real = cb._try_lock
        cb._try_lock = no_flock
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                cb._drop_own_row()
        finally:
            cb._try_lock = real
        self.assertIn("registry lock not taken", out.getvalue())
        self.assertNotIn("within", out.getvalue())
        self.assertFalse(os.path.exists(where), "no lock to be had: cleaned up as before")

    # --- remove_held: one file from a cache another live process registered ---------------

    def held(self, cap=KB, hold=True):
        """Another process's `shared` cache with one file in it; returns the file's path."""
        theirs = os.path.join(self.tmp, "theirs")
        os.makedirs(theirs, exist_ok=True)
        self.plant(999990, [{"name": "shared", "dir": theirs, "cap": cap}], hold=hold)
        path = os.path.join(theirs, "a.bin")
        with open(path, "wb") as fh:
            fh.write(b"x" * 300)
        return path

    def test_remove_held_deletes_the_file_and_records_it_under_that_cache(self):
        path = self.held()
        self.assertFalse(cb.registered("shared"))
        self.assertTrue(cb.remove_held("shared", path, "verified-upload"))
        self.assertFalse(os.path.exists(path))
        [ev] = self.events()
        self.assertEqual((ev["event"], ev["cache"], ev["entry"], ev["bytes"], ev["reason"],
                          ev["held_by"]), ("remove", "shared", "a.bin", 300, "verified-upload",
                                           999990))
        self.assertFalse(cb.registered("shared"), "nothing is registered by the call")

    def test_remove_held_takes_the_machine_lock(self):
        path = self.held()
        depths = []
        real = os.unlink

        def unlink(p, *a, **kw):
            depths.append(cb.held_here())
            return real(p, *a, **kw)
        with unittest.mock.patch.object(cb.os, "unlink", unlink):
            self.assertTrue(cb.remove_held("shared", path, "r"))
        self.assertEqual(depths, [1])

    def test_remove_held_refuses_without_a_live_row(self):
        path = self.held(hold=False)            # its owner has ended
        self.assertFalse(cb.remove_held("shared", path, "r"))
        self.assertTrue(os.path.exists(path))
        [ev] = self.events()
        self.assertEqual((ev["event"], ev["why"]), ("refuse", "no live process has registered it"))
        self.assertFalse(cb.remove_held("other-name", path, "r"))

    def test_remove_held_refuses_a_path_outside_the_row_s_directory(self):
        self.held()
        elsewhere = os.path.join(self.tmp, "elsewhere.bin")
        with open(elsewhere, "wb") as fh:
            fh.write(b"y")
        for path in (elsewhere, os.path.join(self.tmp, "theirs")):
            self.assertFalse(cb.remove_held("shared", path, "r"))
        self.assertTrue(os.path.exists(elsewhere))
        self.assertEqual({e["why"] for e in self.events()}, {"outside the cache"})

    def test_remove_held_refuses_an_uncapped_row(self):
        path = self.held(cap=None)
        self.assertFalse(cb.remove_held("shared", path, "r"))
        self.assertTrue(os.path.exists(path))
        self.assertEqual(self.events()[0]["why"], "no cap")

    def test_remove_held_refuses_a_write_in_progress_and_a_link(self):
        path = self.held()
        part = path + ".part"
        os.rename(path, part)
        self.assertFalse(cb.remove_held("shared", part, "r"))
        self.assertTrue(os.path.exists(part))
        link = os.path.join(self.tmp, "theirs", "link.bin")
        os.symlink(part, link)
        self.assertFalse(cb.remove_held("shared", link, "r"))
        self.assertTrue(os.path.lexists(link))
        self.assertEqual([e["why"] for e in self.events()], ["in progress", "not a file"])

    def test_remove_held_of_a_file_already_gone_is_true_and_records_nothing(self):
        path = self.held()
        os.unlink(path)
        self.assertTrue(cb.remove_held("shared", path, "r"))
        self.assertEqual(self.events(), [])

    def test_remove_held_is_false_while_dark(self):
        path = self.held()
        os.environ.pop("NETRADIO_CACHE_ROOT")
        self.assertFalse(cb.remove_held("shared", path, "r"))
        self.assertTrue(os.path.exists(path))

    def test_remove_keeps_its_key_error_for_a_name_another_process_registered(self):
        path = self.held()
        with self.assertRaises(KeyError):
            cb.remove("shared", path, "r")




if __name__ == "__main__":
    unittest.main()
