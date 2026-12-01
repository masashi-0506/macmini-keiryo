"""作り物の処理一覧だけで試します。本物の処理には合図を送りません。"""

import argparse
import contextlib
import datetime as dt
import io
from pathlib import Path
import signal
import tempfile
import unittest
from unittest.mock import Mock, patch

import macmini_keiryo as m


def snapshot(age="07:00:00", cpu="0:00.00", child="codex app-server", start="10:00:00", extra=""):
    output = (f"100 1 {age} 0:00.00 1024 node /fake/app-server-broker.mjs serve\n"
              f"101 100 {age} {cpu} 2048 {child}\n" + extra)
    starts = (f"100 Tue Dec 1 {start} 2026 node /fake/app-server-broker.mjs serve\n"
              f"101 Tue Dec 1 {start} 2026 {child}\n")
    if extra:
        fields = extra.split(None, 5)
        starts += f"{fields[0]} Tue Dec 1 {start} 2026 {fields[5]}"
    return m.parse_ps(output, starts)


class SafetyTests(unittest.TestCase):
    def choose(self, *snapshots):
        read = Mock(side_effect=snapshots)
        return m.select_twice(read, Mock(), 20, 0.05, 999)[1]

    def test_old_quiet_tree_is_selected(self):
        s = snapshot()
        self.assertEqual(set(self.choose(s, s, s, s)[100]), {100, 101})

    def test_new_and_exactly_six_hours_are_left(self):
        for age in ("05:59:59", "06:00:00"):
            with self.subTest(age=age):
                s = snapshot(age=age)
                self.assertEqual(self.choose(s, s, s, s), {})

    def test_active_child_is_left(self):
        self.assertEqual(self.choose(snapshot(), snapshot(cpu="0:01.00"), snapshot(), snapshot()), {})

    def test_threshold_is_strict(self):
        self.assertEqual(self.choose(snapshot(), snapshot(cpu="0:00.05"), snapshot(), snapshot()), {})

    def test_protected_names_are_left(self):
        for child in ("Google Chrome --fake", "/fake/Chrome --fake", "/fake/Claude.app/Contents/fake",
                      "/fake/claude --fake", "node fake Claude"):
            with self.subTest(child=child):
                s = snapshot(child=child)
                self.assertEqual(self.choose(s, s, s, s), {})

    def test_settings_folder_is_not_cli(self):
        s = snapshot(child="node /fake/.claude/plugins/fake")
        self.assertIn(100, self.choose(s, s, s, s))

    def test_only_one_round_is_insufficient(self):
        s = snapshot()
        busy = snapshot(cpu="0:01.00")
        self.assertEqual(self.choose(s, s, s, busy), {})
        self.assertEqual(self.choose(s, busy, s, s), {})

    def test_changed_members_and_reused_pid_are_left(self):
        s = snapshot()
        for changed in (snapshot(start="11:00:00"), snapshot(child="codex different"),
                        snapshot(extra="102 101 07:00:00 0:00.00 1024 fake-host\n")):
            with self.subTest(changed=changed):
                self.assertEqual(self.choose(s, s, changed, changed), {})

    def test_cpu_decrease_is_uncertain(self):
        a = snapshot(cpu="0:01.00")
        b = snapshot()
        self.assertEqual(self.choose(a, b, b, b), {})

    def test_missing_start_is_uncertain(self):
        s = m.parse_ps("100 1 07:00:00 0:00 1024 node app-server-broker.mjs serve", "")
        self.assertEqual(self.choose(s, s, s, s), {})

    def test_self_and_launchd_are_left(self):
        s = snapshot()
        self.assertEqual(m.candidates(s, s, .05, 101), {})
        self.assertFalse(m.safe_tree({1: m.Process(1, 0, 30000, 0, 1, "fake", "start")}, 999))
        self.assertFalse(m.safe_tree({3: m.Process(3, 1, 30000, 0, 1, "fake", "start")}, 999))

    def test_kill_only_same_process(self):
        s = snapshot()
        selected = self.choose(s, s, s, s)
        after = snapshot(start="11:00:00")
        after[100] = s[100]
        kill = Mock()
        result = m.stop_selected(selected, Mock(side_effect=[s, after]), Mock(), 30, kill, 999)
        self.assertEqual(result, (1, 2, 3.0))
        self.assertEqual(kill.call_args_list, [((100, signal.SIGTERM),), ((101, signal.SIGTERM),),
                                              ((100, signal.SIGKILL),)])

    def test_last_check_refuses_changed_tree(self):
        s = snapshot()
        kill = Mock()
        result = m.stop_selected(self.choose(s, s, s, s), Mock(return_value=snapshot(child="claude")),
                                 Mock(), 30, kill, 999)
        self.assertEqual(result, (0, 0, 0.0))
        kill.assert_not_called()

    def test_unrelated_orphan_is_never_signaled(self):
        s = snapshot(extra="102 1 09:00:00 0:00 1024 fake-host\n")
        selected = self.choose(s, s, s, s)
        kill = Mock()
        m.stop_selected(selected, Mock(side_effect=[s, {}]), Mock(), 30, kill, 999)
        self.assertEqual([call.args[0] for call in kill.call_args_list], [100, 101])

    def test_changed_args_prevent_kill_even_with_same_start(self):
        s = snapshot()
        after = snapshot(child="codex different")
        kill = Mock()
        m.stop_selected(self.choose(s, s, s, s), Mock(side_effect=[s, after]), Mock(), 30, kill, 999)
        self.assertNotIn(((101, signal.SIGKILL),), kill.call_args_list)

    def test_new_chrome_during_wait_blocks_kill(self):
        s = snapshot()
        kill = Mock()
        after = snapshot(extra="102 100 00:00 0:00 1024 Google Chrome\n")
        m.stop_selected(self.choose(s, s, s, s), Mock(side_effect=[s, after]), Mock(), 30, kill, 999)
        self.assertTrue(all(call.args[1] == signal.SIGTERM for call in kill.call_args_list))

    def test_dry_run_never_calls_kill(self):
        s = snapshot()
        kill = Mock()
        options = argparse.Namespace(interval=20, cpu_threshold=.05, term_wait=30, dry_run=True)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(m.run_once(options, Mock(return_value=s), Mock(), kill), (1, 0, 0, 0.0))
        self.assertIn("1組・2個・約3.0MB", output.getvalue())
        kill.assert_not_called()


class FormatAndNoticeTests(unittest.TestCase):
    def test_time_formats(self):
        for text, expected in (("12:34", 754), ("07:12:34", 25954),
                               ("2-07:12:34", 198754), ("0:00.05", .05),
                               ("123:45.67", 7425.67), ("1-02:03:04.50", 93784.5)):
            with self.subTest(text=text):
                self.assertAlmostEqual(m.seconds(text), expected)

    def test_ps_keeps_spaces_in_args(self):
        s = snapshot(child="fake-host --title two words")
        self.assertEqual(s[101].args, "fake-host --title two words")
        self.assertEqual(s[101].rss, 2048)
        self.assertTrue(s[101].started)

    def test_notification_once_daily_and_private(self):
        with tempfile.TemporaryDirectory() as temp:
            contents = []
            def send(command, **kwargs):
                self.assertEqual(command[:3], [m.sys.executable, m.SENDER, "send"])
                self.assertEqual(command[3], "12345")
                contents.append(Path(command[4]).read_text(encoding="utf-8"))
            run = Mock(side_effect=send)
            day = dt.datetime(2026, 12, 1, 12)
            with patch.dict(m.os.environ, {"CHATWORK_ERROR_ROOM_ID": "12345"}):
                m.notify_failure(ValueError("秘密の作り物 /fake/path"), Path(temp), day, run)
                m.notify_failure(ValueError(), Path(temp), day, run)
                m.notify_failure(ValueError(), Path(temp), day + dt.timedelta(days=1), run)
            self.assertEqual(run.call_count, 2)
            self.assertIn("ValueError", contents[0])
            self.assertNotIn("秘密", contents[0])
            self.assertNotIn("/fake", contents[0])

    def test_failed_notice_is_not_retried_same_day(self):
        with tempfile.TemporaryDirectory() as temp:
            run = Mock(side_effect=OSError("作り物"))
            day = dt.datetime(2026, 12, 1)
            m.notify_failure(RuntimeError(), Path(temp), day, run)
            m.notify_failure(RuntimeError(), Path(temp), day, run)
            self.assertEqual(run.call_count, 1)

    def test_log_rotation_and_privacy(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            path = directory / "run.log"
            path.write_text("古い記録\n" * 100, encoding="utf-8")
            with patch.object(m, "LOG_LIMIT", 500):
                m.write_log(directory, 5, 1, 2, 3, "12.5M", False)
            output = path.read_text(encoding="utf-8")
            self.assertLess(path.stat().st_size, 800)
            self.assertIn("全部=5組 停止=1組/2個", output)
            self.assertIn("スワップ=12.5M", output)
            self.assertNotIn("/fake", output)


if __name__ == "__main__":
    unittest.main()
