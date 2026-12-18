"""控制台版本分布：按版本号收敛统计，并附带精确 ver 明细。"""
import sqlite3
import unittest

from app import stats


class VersionBreakdownTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.conn.execute(
            """CREATE TABLE devices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                status TEXT NOT NULL DEFAULT 'active',
                app_version TEXT,
                platform TEXT
            )"""
        )

    def add(self, version, count=1, platform="android", status="active"):
        for _ in range(count):
            self.conn.execute(
                "INSERT INTO devices (status, app_version, platform) VALUES (?, ?, ?)",
                (status, version, platform),
            )

    def test_versions_grouped_by_version_number_with_exact_details(self):
        self.add("1.2.0+88", 2)
        self.add("1.2.0+87", 1)
        self.add("1.1.0+74", 1, platform="web")
        self.add("1.1.0+20", 1)
        self.add("1.3.0-beta.1+5", 1)
        self.add("1.2.0+88", 9, status="removed")  # 归档设备不进统计
        self.add("", 1)
        self.add(None, 1)
        self.add("0.9.0+1", 1, status="banned")

        versions = stats.breakdown(self.conn, "app_version")

        self.assertEqual([g["name"] for g in versions], ["1.2.0", "1.1.0", "未知", "0.9.0", "1.3.0-beta.1"])
        self.assertEqual([g["value"] for g in versions], [3, 2, 2, 1, 1])
        self.assertEqual(
            versions[0]["details"],
            [
                {"name": "1.2.0+88", "value": 2},
                {"name": "1.2.0+87", "value": 1},
            ],
        )
        self.assertEqual(
            versions[1]["details"],
            [
                {"name": "1.1.0+20", "value": 1},
                {"name": "1.1.0+74", "value": 1},
            ],
        )
        self.assertEqual(versions[2]["details"], [{"name": "未知", "value": 2}])
        self.assertEqual(versions[3]["details"], [{"name": "0.9.0+1", "value": 1}])
        self.assertEqual(versions[4]["details"], [{"name": "1.3.0-beta.1+5", "value": 1}])

    def test_limit_applies_after_grouping(self):
        self.add("1.0.0+10", 5)
        self.add("1.0.0+9", 4)
        self.add("2.0.0+1", 1)
        self.add("2.0.0+2", 1)
        self.add("3.0.0+1", 3)

        versions = stats.breakdown(self.conn, "app_version", limit=2)

        self.assertEqual([g["name"] for g in versions], ["1.0.0", "3.0.0"])
        self.assertEqual(versions[0]["value"], 9)
        self.assertEqual(
            versions[0]["details"],
            [
                {"name": "1.0.0+10", "value": 5},
                {"name": "1.0.0+9", "value": 4},
            ],
        )

    def test_platform_breakdown_stays_flat(self):
        self.add("1.2.0+88", 3, platform="android")
        self.add("1.2.0+88", 1, platform="web")
        self.add("1.2.0+88", 1, platform="")
        self.add("1.2.0+88", 9, platform="android", status="removed")

        platforms = stats.breakdown(self.conn, "platform")

        self.assertEqual(platforms, [
            {"name": "android", "value": 3},
            {"name": "web", "value": 1},
            {"name": "未知", "value": 1},
        ])
        self.assertTrue(all("details" not in item for item in platforms))

    def test_invalid_column_rejected(self):
        with self.assertRaises(ValueError):
            stats.breakdown(self.conn, "status")


if __name__ == "__main__":
    unittest.main()
