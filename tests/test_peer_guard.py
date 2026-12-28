from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from uuid import uuid4

import libtorrent as lt
from shabi_download_bittorrent.peers import PeerGuard, PeerPolicy
from shabi_download_bittorrent.rules import parse_rules
from shabi_storage_filesystem import FilesystemStorage


class PeerTests(TestCase):
    def setUp(self):
        self.policy = PeerPolicy()
        self.release = uuid4()
        tmp = self.enterContext(TemporaryDirectory())
        self.storage = FilesystemStorage(root=Path(tmp))
        self.guard = PeerGuard(self.policy, self.storage)
        self.rules = parse_rules("198.51.100.0/24")

    def sample(self, now, sent, progress, addr="192.0.2.1", torrent="a", size=100_000_000):
        self.guard.begin(now)
        info = SimpleNamespace(
            connection_type=lt.peer_info.standard_bittorrent,
            flags=0,
            ip=(addr, 10000 + now % 100),
            progress=progress,
            total_upload=sent,
            total_download=200,
            client=b"Example\xff",
            payload_up_speed=42,
            payload_down_speed=12,
        )
        self.guard.observe(self.release, torrent, size, info, now)

    def test_lag_can_recover_and_rewind_requires_grace(self):
        self.sample(1, 20_000_000, 0)
        self.assertEqual(self.guard.live[0].warning, "Progress gap")
        self.sample(30, 20_000_000, 0.60)
        self.sample(31, 21_000_000, 0.52)
        self.sample(60, 21_000_000, 0.52)
        self.assertFalse(self.guard.active)
        self.sample(61, 21_000_000, 0.52)
        self.assertEqual(self.guard.ledger.bans[0].reason, "Progress rewind")

    def test_gap_and_small_torrents(self):
        self.sample(1, 10_000_000, 0, size=15_000_000)
        self.sample(61, 12_000_000, 0, size=15_000_000)
        self.assertFalse(self.guard.active)
        self.sample(62, 15_000_000, 0, torrent="b")
        self.sample(92, 15_000_000, 0, torrent="b")
        self.assertEqual(self.guard.ledger.bans[0].reason, "Progress gap")

    def test_disconnect_resets_grace_but_keeps_traffic(self):
        self.sample(1, 20_000_000, 0)
        self.guard.begin(2)
        self.sample(100, 21_000_000, 0)
        self.assertFalse(self.guard.active)
        self.assertEqual(self.guard.live[0].uploaded, 21_000_000)
        self.sample(130, 21_000_000, 0)
        self.assertEqual(self.guard.ledger.bans[0].reason, "Progress gap")

    def test_reconnect_and_restart(self):
        self.sample(1, 80_000_001, 0.95)
        self.sample(2, 80_000_001 // 1024 * 1024, 0.95)
        self.sample(3, 80_000_001, 0.95)
        self.assertEqual(self.guard.live[0].uploaded, 80_000_001)
        self.sample(4, 40_000_000, 0.95)
        self.assertEqual(self.guard.live[0].uploaded, 120_000_001)
        self.sample(5, 80_000_000, 0.95, torrent="b")
        self.assertEqual(self.guard.live[0].uploaded, 80_000_000)
        self.guard.save()
        self.guard = PeerGuard(self.policy, self.storage)
        self.sample(6, 30_000_000, 1)
        self.assertEqual(self.guard.ledger.bans[0].reason, "Excessive download")
        self.guard.save()
        self.guard = PeerGuard(self.policy, self.storage)
        self.guard.begin(7)
        self.assertTrue(self.guard.combined_filter(self.rules).access("192.0.2.1"))
        self.guard.begin(6 + self.policy.ban_seconds)
        rules = self.guard.combined_filter(self.rules)
        self.assertFalse(rules.access("192.0.2.1"))
        self.assertTrue(rules.access("198.51.100.1"))
        self.assertEqual(len(self.guard.ledger.bans), 1)
        self.guard.begin(7 + self.policy.ban_seconds + self.policy.retention_seconds)
        self.assertFalse(self.guard.ledger.bans)

    def test_ipv6_rotation_and_manual_scope(self):
        self.sample(1, 80_000_000, 0.9, "2001:db8::1")
        self.sample(2, 80_000_000, 0.9, "2001:db8::2")
        rules = self.guard.combined_filter(self.rules)
        self.assertTrue(rules.access("2001:db8::ffff"))
        self.assertFalse(self.rules.access("2001:db8::ffff"))
        self.assertFalse(rules.access("2001:db8:0:1::1"))
        self.sample(3, 0, 0, "2001:db8:0:1::1")
        self.guard.ban(self.guard.live[0], 3)
        rules = self.guard.combined_filter(self.rules)
        self.assertTrue(rules.access("2001:db8:0:1::1"))
        self.assertFalse(rules.access("2001:db8:0:1::2"))
        self.assertEqual(self.guard.ledger.bans[-1].reason, "Manual")
