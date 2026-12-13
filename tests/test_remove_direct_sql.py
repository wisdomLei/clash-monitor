import os
import sqlite3
import sys
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

from proxy_filter import is_proxied  # noqa: E402

SQL_PATH = os.path.join(ROOT, "docs", "remove-direct-samples.sql")

SCHEMA = """
CREATE TABLE samples (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts INTEGER NOT NULL,
  client_ip TEXT,
  host TEXT,
  rule TEXT,
  chain TEXT,
  up INTEGER NOT NULL DEFAULT 0,
  down INTEGER NOT NULL DEFAULT 0,
  network TEXT
);
CREATE TABLE daily (
  client_ip TEXT NOT NULL,
  host TEXT NOT NULL,
  day TEXT NOT NULL,
  up INTEGER NOT NULL DEFAULT 0,
  down INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (client_ip, host, day)
);
"""


class RemoveDirectSamplesSqlTest(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.con.row_factory = sqlite3.Row
        self.con.executescript(SCHEMA)
        with open(SQL_PATH, encoding="utf-8") as f:
            self.sql = f.read()
        self.now = int(time.time())

    def tearDown(self):
        self.con.close()

    def add_sample(self, ts, ip, host, chain, up=1, down=1):
        self.con.execute(
            "INSERT INTO samples (ts, client_ip, host, chain, up, down)"
            " VALUES (?,?,?,?,?,?)",
            (ts, ip, host, chain, up, down),
        )

    def day_of(self, ts):
        return self.con.execute(
            "SELECT date(?, 'unixepoch', '+8 hours')", (ts,)
        ).fetchone()[0]

    def run_sql(self):
        self.con.executescript(self.sql)

    def test_removes_direct_and_reaggregates_affected_days(self):
        day2 = self.now - 2 * 86400
        day40 = self.now - 40 * 86400
        d2 = self.day_of(day2)
        d40 = self.day_of(day40)

        # 今天：直连与代理样本混在一起
        self.add_sample(self.now, "1.1.1.1", "direct.example", "DIRECT", 10, 20)
        self.add_sample(self.now, "1.1.1.1", "mixed.example", "DIRECT > 自动选择", 1, 2)
        self.add_sample(self.now, "1.1.1.1", "lower.example", "direct", 3, 4)
        self.add_sample(self.now, "1.1.1.1", "empty.example", "", 5, 6)
        self.add_sample(self.now, "1.1.1.1", "null.example", None, 7, 8)
        self.add_sample(self.now, "1.1.1.1", "proxy.example", "HK 01 > 自动选择", 100, 200)
        # 两天前：有 daily 聚合，含直连
        self.add_sample(day2, "2.2.2.2", "proxy2.example", "HK 02", 1000, 2000)
        self.add_sample(day2, "2.2.2.2", "direct2.example", "DIRECT ", 300, 400)
        self.add_sample(day2, "2.2.2.2", "only-direct.example", "DIRECT > 自动选择", 5, 5)
        # 40 天前：原始样本已过保留期，daily 保留不重建
        self.add_sample(day40, "3.3.3.3", "old-direct.example", "DIRECT", 11, 22)

        self.con.executemany(
            "INSERT INTO daily (client_ip, host, day, up, down) VALUES (?,?,?,?,?)",
            [
                ("2.2.2.2", "proxy2.example", d2, 1000, 2000),
                ("2.2.2.2", "direct2.example", d2, 300, 400),
                ("2.2.2.2", "only-direct.example", d2, 5, 5),
                ("3.3.3.3", "old-direct.example", d40, 11, 22),
            ],
        )
        self.con.commit()

        self.run_sql()

        hosts = {
            r["host"]
            for r in self.con.execute("SELECT host FROM samples")
        }
        self.assertEqual(hosts, {"proxy.example", "proxy2.example"})

        daily = {
            (r["client_ip"], r["host"], r["day"]): (r["up"], r["down"])
            for r in self.con.execute("SELECT * FROM daily")
        }
        self.assertEqual(daily, {
            ("2.2.2.2", "proxy2.example", d2): (1000, 2000),
            ("3.3.3.3", "old-direct.example", d40): (11, 22),
        })

    def test_sql_predicate_matches_helper(self):
        chains = [
            "DIRECT",
            "DIRECT > 自动选择",
            "direct",
            " Direct > 组 ",
            "",
            None,
            "   ",
            "  HK 01  ",
            "HK 01 > DIRECT",
            "DIRECT-HK",
            "DIRECTLY",
            " > 组",
        ]
        for i, chain in enumerate(chains):
            self.add_sample(self.now, "9.9.9.9", f"case-{i}", chain)
        self.con.commit()

        self.run_sql()

        remaining = {
            r["host"]
            for r in self.con.execute("SELECT host FROM samples")
        }
        expected = {f"case-{i}" for i, c in enumerate(chains) if is_proxied(c)}
        self.assertEqual(remaining, expected)

    def test_idempotent(self):
        self.add_sample(self.now, "1.1.1.1", "direct.example", "DIRECT", 1, 1)
        self.add_sample(self.now, "1.1.1.1", "proxy.example", "HK 01", 2, 2)
        self.con.commit()

        self.run_sql()
        self.run_sql()

        rows = list(self.con.execute("SELECT host, up, down FROM samples ORDER BY host"))
        self.assertEqual([(r["host"], r["up"], r["down"]) for r in rows],
                         [("proxy.example", 2, 2)])


if __name__ == "__main__":
    unittest.main()
