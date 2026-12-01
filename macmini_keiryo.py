#!/usr/bin/env python3
"""使い終わって長く待っている Codex の木だけを片付けます。"""

import argparse
import datetime as dt
import fcntl
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass


LOG_DIR = Path.home() / "Library/Logs/macmini-keiryo"
SENDER = "/Users/masashi/クロードコード/chatwork-send/cw.py"
AGE_SECONDS = 6 * 3600
LOG_LIMIT = 1024 * 1024


def seconds(value):
    """ps の経過時間と CPU 時間を秒に直します。小数秒も読めます。"""
    days = 0
    if "-" in value:
        day, value = value.split("-", 1)
        days = int(day)
    parts = value.split(":")
    if len(parts) not in (2, 3):
        raise ValueError("時間の形が違います")
    values = [float(part) for part in parts]
    if any(v < 0 for v in values) or any(v >= 60 for v in values[1:]):
        raise ValueError("時間の値が違います")
    return days * 86400 + (values[0] * 60 + values[1] if len(values) == 2
                           else values[0] * 3600 + values[1] * 60 + values[2])


@dataclass(frozen=True)
class Process:
    pid: int
    ppid: int
    age: float
    cpu: float
    rss: int
    args: str
    started: str = ""

    @property
    def identity(self):
        return self.pid, self.started, self.args

    @property
    def broker(self):
        return "app-server-broker.mjs serve" in self.args


def parse_ps(output, starts):
    # 起動時刻は別の ps で読みます。両方の args が一致しない番号は信用しません。
    identities = {}
    for line in starts.splitlines():
        fields = line.split(None, 6)
        if len(fields) == 7:
            identities[int(fields[0])] = (" ".join(fields[1:6]), fields[6])
    result = {}
    for line in output.splitlines():
        fields = line.split(None, 5)
        if len(fields) != 6:
            if line.strip():
                raise ValueError("処理一覧を読めません")
            continue
        pid, ppid, age, cpu, rss, args = fields
        started, other_args = identities.get(int(pid), ("", ""))
        result[int(pid)] = Process(int(pid), int(ppid), seconds(age), seconds(cpu),
                                   int(rss), args, started if args == other_args else "")
    return result


def read_snapshot():
    def ps(columns):
        return subprocess.run(["ps", "-Ao", columns], check=True, capture_output=True,
                              text=True, env={**os.environ, "LC_ALL": "C"}, timeout=30).stdout
    output = ps("pid=,ppid=,etime=,time=,rss=,args=")
    starts = ps("pid=,lstart=,args=")
    return parse_ps(output, starts)


def tree(snapshot, root):
    found = {root}
    while True:
        more = {p.pid for p in snapshot.values() if p.ppid in found} - found
        if not more:
            return {pid: snapshot[pid] for pid in found}
        found.update(more)


def protected(process):
    # .claude という設定フォルダだけでは CLI と見なしません。
    # 大文字の Claude（Claude.app を含む）と Chrome は引数のどこでも守ります。
    if "Claude" in process.args or re.search("chrome", process.args, re.I):
        return True
    try:
        return any(Path(token).name == "claude" for token in shlex.split(process.args))
    except ValueError:
        return True  # 引数が読み取れないときも、止めない側に倒します。


def safe_tree(members, own_pid):
    return all(p.pid not in (1, own_pid) and p.started and not protected(p)
               and (p.ppid != 1 or p.broker) for p in members.values())


def candidates(first, second, threshold, own_pid):
    result = {}
    for root, p in first.items():
        q = second.get(root)
        if not p.broker or not q or not q.broker or min(p.age, q.age) <= AGE_SECONDS:
            continue
        before, after = tree(first, root), tree(second, root)
        # 子の出入りや CPU 時間の減少は、活動や番号の使い回しの可能性があります。
        # 合計だけを見ると、消えた子の CPU 時間が活動を打ち消すため、各番号も確かめます。
        if before.keys() != after.keys() or not safe_tree(before, own_pid) or not safe_tree(after, own_pid):
            continue
        if any(before[pid].identity != after[pid].identity or after[pid].cpu < before[pid].cpu
               for pid in before):
            continue
        if sum(after[pid].cpu - before[pid].cpu for pid in before) < threshold:
            result[root] = after
    return result


def select_twice(read, sleep, interval, threshold, own_pid):
    first = read()
    sleep(interval)
    second = read()
    initial = candidates(first, second, threshold, own_pid)
    # 止める直前にも、一覧の読み取りと CPU の測定を丸ごと繰り返します。
    third = read()
    sleep(interval)
    fourth = read()
    final = candidates(third, fourth, threshold, own_pid)
    selected = {}
    for root in initial.keys() & final.keys():
        a, b = initial[root], final[root]
        if a.keys() == b.keys() and all(a[pid].identity == b[pid].identity for pid in a):
            selected[root] = b
    return sum(p.broker for p in fourth.values()), selected


def stop_selected(selected, read, sleep, grace, kill, own_pid):
    # ps から送信までの小さな時間差は完全にはなくせないため、送信前にも確認します。
    current = read()
    targets = {}
    roots = 0
    for root, members in selected.items():
        if root not in current:
            continue
        now = tree(current, root)
        if (now.keys() != members.keys() or not safe_tree(now, own_pid)
                or any(now[pid].identity != members[pid].identity for pid in members)):
            continue
        roots += 1
        targets.update(now)
    sent = {}
    for pid, p in targets.items():
        try:
            kill(pid, signal.SIGTERM)
            sent[pid] = p
        except ProcessLookupError:
            pass
    if sent:
        sleep(grace)
        remaining = read()
        guarded = set()
        for members in selected.values():
            visible = {}
            for pid, original in members.items():
                q = remaining.get(pid)
                if q and q.identity == original.identity:
                    visible.update(tree(remaining, pid))
            # 待っている間に守るべき処理が増えた木にも KILL を送りません。
            if any(protected(p) or p.pid in (1, own_pid) for p in visible.values()):
                guarded.update(members)
        for pid, p in sent.items():
            q = remaining.get(pid)
            if (pid not in guarded and q and q.started and q.identity == p.identity
                    and safe_tree({pid: q}, own_pid)):
                try:
                    kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
    return roots, len(sent), sum(p.rss for p in sent.values()) / 1024


def notify_failure(error, directory=LOG_DIR, now=None, run=subprocess.run):
    """知らせに失敗しても、係の後片付けを続けます。失敗した送信も一日一回です。"""
    try:
        now = now or dt.datetime.now().astimezone()
        directory.mkdir(parents=True, exist_ok=True)
        mark = directory / "error-notice-day"
        with mark.open("a+", encoding="utf-8") as stamp:
            fcntl.flock(stamp, fcntl.LOCK_EX)
            stamp.seek(0)
            today = now.date().isoformat()
            if stamp.read().strip() == today:
                return
            stamp.seek(0)
            stamp.truncate()
            stamp.write(today)
            stamp.flush()
        body = f"【Mac mini を軽くする係】失敗しました：{type(error).__name__}・{now.isoformat(timespec='seconds')}"
        with tempfile.TemporaryDirectory(prefix="macmini-keiryo-") as temp:
            path = Path(temp) / "notice.txt"
            path.write_text(body, encoding="utf-8")
            run([sys.executable, SENDER, "send", os.environ.get("CHATWORK_ERROR_ROOM_ID", "450349792"),
                 str(path)], check=True, capture_output=True, timeout=60)
    except Exception:
        pass


def swap_usage():
    output = subprocess.run(["sysctl", "vm.swapusage"], check=True, capture_output=True,
                            text=True, timeout=15).stdout
    match = re.search(r"used\s*=\s*([0-9.]+[KMGTP]?)", output)
    return match.group(1) if match else "不明"


def write_log(directory, total, groups, count, mb, swap, dry_run):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "run.log"
    with path.open("a+", encoding="utf-8") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        now = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        log.write(f"{now} 全部={total}組 停止={groups}組/{count}個 約MB={mb:.1f} スワップ={swap} 試すだけ={'はい' if dry_run else 'いいえ'}\n")
        log.flush()
        if os.fstat(log.fileno()).st_size > LOG_LIMIT:
            log.seek(0)
            data = log.read().encode("utf-8")
            tail = data[len(data) // 2:].split(b"\n", 1)[-1].decode("utf-8")
            log.seek(0)
            log.truncate()
            log.write(tail)


def run_once(options, read=read_snapshot, sleep=time.sleep, kill=os.kill):
    total, selected = select_twice(read, sleep, options.interval, options.cpu_threshold, os.getpid())
    if options.dry_run:
        unique = {pid: p for members in selected.values() for pid, p in members.items()}
        groups, count, mb = len(selected), len(unique), sum(p.rss for p in unique.values()) / 1024
        print(f"止める候補：{groups}組・{count}個・約{mb:.1f}MB（試すだけ）")
        return total, 0, 0, 0.0
    groups, count, mb = stop_selected(selected, read, sleep, options.term_wait, kill, os.getpid())
    print(f"停止を求めました：{groups}組・{count}個・約{mb:.1f}MB")
    return total, groups, count, mb


def positive(value):
    number = float(value)
    if not 0 < number < float("inf"):
        raise argparse.ArgumentTypeError("0 より大きい数を指定してください")
    return number


class JapaneseParser(argparse.ArgumentParser):
    def format_usage(self):
        return super().format_usage().replace("usage: ", "使い方: ", 1)

    def format_help(self):
        return super().format_help().replace("usage: ", "使い方: ", 1)

    def error(self, message):
        self.print_usage()
        self.exit(2, "引数を確かめてください。説明は --help で読めます。\n")


def main():
    parser = JapaneseParser(description=__doc__, add_help=False,
                            usage="%(prog)s [--dry-run] [--interval 秒] [--cpu-threshold 秒] [--term-wait 秒]")
    parser._optionals.title = "選べる設定"
    parser.add_argument("-h", "--help", action="help", help="使い方を表示します")
    parser.add_argument("--dry-run", action="store_true", help="候補を表示するだけにします")
    parser.add_argument("--interval", type=positive, default=20, metavar="秒", help="CPU を測る間隔（秒、既定20）")
    parser.add_argument("--cpu-threshold", type=positive, default=0.05, metavar="秒", help="CPU 時間の増え方の上限（秒、既定0.05未満）")
    parser.add_argument("--term-wait", type=positive, default=30, metavar="秒", help="TERM のあとに待つ秒数（既定30）")
    options = parser.parse_args()
    result = (0, 0, 0, 0.0)
    swap = "不明"
    status = 0
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        # 手動実行と自動実行が重なっても、同じ木を同時に片付けません。
        with (LOG_DIR / "run.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("別の係が作業中です。今回は見送ります。")
                write_log(LOG_DIR, *result, swap, options.dry_run)
                return 0
            try:
                swap = swap_usage()
                result = run_once(options)
            except Exception as error:
                status = 1
                print(f"係の作業に失敗しました：{type(error).__name__}")
                notify_failure(error)
            write_log(LOG_DIR, *result, swap, options.dry_run)
    except Exception as error:
        status = 1
        print(f"係の記録に失敗しました：{type(error).__name__}")
        notify_failure(error)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
