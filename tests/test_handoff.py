"""python3 tests/test_handoff.py　全部在暫存資料夾跑，不碰 ~/.claude"""
import json, os, shutil, subprocess, sys, tempfile, time, unittest

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "skills", "fast-handoff")
SID, OTHER = "aaaaaaaa-1111", "bbbbbbbb-2222"
NOTE = """# 交接
## 現況
做到一半
## 待辦
| 事 | 檔案位置 | 做到哪 | 下一步 | 卡在誰 |
|---|---|---|---|---|
| 改標題 | a.md | 一半 | 收尾 | 我 |
## 原話
- 「標題不要用紅色」→ 用藍色
## 不要再做
沒有
## 還沒查證
沒有
"""


def entry(text, at=None, **more):
    ts = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(at or time.time() - 60))
    return {"type": "user", "timestamp": ts, "message": {"role": "user", "content": text}, "origin": {"kind": "human"}, **more}


class T(unittest.TestCase):
    def setUp(self):
        self.d = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d)
        self.cfg = self.d + "/cfg"
        self.skill = self.cfg + "/skills/fast-handoff"
        shutil.copytree(SRC, self.skill)
        os.makedirs(self.cfg + "/projects/p")
        self.log = f"{self.cfg}/projects/p/{SID}.jsonl"
        self.add(entry("標題不要用紅色，太刺眼"))

    def add(self, *entries):
        with open(self.log, "a") as f:
            f.writelines(json.dumps(e, ensure_ascii=False) + "\n" for e in entries)

    def put(self, path, data):
        with open(path, "w") as f:
            json.dump(data, f)

    def get(self, path):
        with open(path) as f:
            return json.load(f)

    def run_(self, *args, stdin="", **env):
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "FAST_"))}
        r = subprocess.run([sys.executable, self.skill + "/handoff.py", *args], input=stdin, capture_output=True, text=True,
                           cwd=self.d, env={**clean, "CLAUDE_CONFIG_DIR": self.cfg, "FAST_HANDOFF_DIR": self.d + "/s", "TMPDIR": self.d, **env})
        return r.returncode, r.stdout + r.stderr

    def hook(self, event, sid, **more):
        env = more.pop("env", {})
        return self.run_("hook", stdin=json.dumps({"hook_event_name": event, "session_id": sid, "cwd": self.d, **more}), **env)

    def clear(self, old, new="cccccccc-3333"):
        self.hook("SessionEnd", old, reason="clear")
        out = self.hook("SessionStart", new, source="clear")[1]
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out.strip() else ""

    def test_whole_trip(self):
        self.assertEqual(self.run_("save", SID, stdin=NOTE)[0], 0)
        self.add(entry("還有，字要大一點", time.time() + 5))
        out = self.clear(SID)
        self.assertIn("改標題", out)
        self.assertIn("字要大一點", out)
        self.assertEqual(self.clear(SID).strip(), "", "同一份不能送第二次")

    def test_other_session_gets_nothing(self):
        self.run_("save", SID, stdin=NOTE)
        self.assertEqual(self.clear(OTHER).strip(), "")
        self.assertIn("改標題", self.clear(SID))

    def test_changed_quote_is_refused(self):
        code, out = self.run_("save", SID, stdin=NOTE.replace("不要用紅色」", "不可用紅色」"))
        self.assertEqual(code, 1)
        self.assertIn("對不到這句原話", out)
        self.assertEqual(self.clear(SID).strip(), "", "沒過的不能被接走")

    def test_too_long_and_missing(self):
        self.assertIn("太長", self.run_("save", SID, stdin=NOTE + "字" * 5000)[1])
        self.assertIn("待辦", self.run_("save", SID, stdin=NOTE.replace("## 待辦", "## 其他"))[1])

    def test_only_human_words(self):
        self.add(entry("系統塞的", isMeta=True), entry("別的程式", origin={"kind": "peer"}),
                 entry([{"type": "tool_result", "content": "工具結果"}]),
                 entry("<command-name>/x</command-name><command-args>斜線後面的字</command-args>"),
                 entry("<system-reminder>提醒</system-reminder>真的話"),
                 {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "prompt", "prompt": "插進來的話"}},
                 {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "task-notification", "prompt": "通知"}})
        out = self.run_("words", SID)[1]
        for yes in ("太刺眼", "斜線後面的字", "真的話", "插進來的話"):
            self.assertIn(yes, out)
        for no in ("系統塞的", "別的程式", "工具結果", "提醒", "通知"):
            self.assertNotIn(no, out)

    def test_fits_hook_cap(self):
        big = NOTE + "字" * (4990 - len(NOTE))
        self.assertEqual(self.run_("save", SID, stdin=big)[0], 0)
        self.add(*[entry(f"第{i}句" + "話" * 700, time.time() + 5) for i in range(30)])
        out = self.clear(SID)
        self.assertLess(len(out), 10000)  # 官方上限，超過會被截成檔案
        self.assertIn("第29句", out)

    def test_second_handoff_keeps_first_words(self):
        self.run_("save", SID, stdin=NOTE)
        self.clear(SID, OTHER)
        self.log = f"{self.cfg}/projects/p/{OTHER}.jsonl"
        self.add(entry("字要大一點"))
        self.assertIn("太刺眼", self.run_("words", OTHER)[1])
        self.assertEqual(self.run_("save", OTHER, stdin=NOTE)[0], 0, "前一段的原話要能繼續帶")
        self.assertIn("標題不要用紅色", self.clear(OTHER))

    def test_missed_rule_is_added(self):
        self.add(entry("以後都不准放花生"), entry("今天天氣不錯"))
        self.run_("save", SID, stdin=NOTE)
        out = self.clear(SID)
        self.assertIn("以後都不准放花生", out)
        self.assertNotIn("天氣", out)
        self.assertNotIn("太刺眼", out, "交接已經引用的不重複")

    def test_missed_rules_say_what_is_left_out(self):
        self.add(*[entry(f"以後第{i}條" + "規" * 190) for i in range(20)])
        big = NOTE + "字" * (4990 - len(NOTE))
        self.run_("save", SID, stdin=big)
        self.add(*[entry(f"第{i}句" + "話" * 700, time.time() + 5) for i in range(30)])
        out = self.clear(SID)
        self.assertIn("放不下，還有", out)
        self.assertLess(len(out), 10000)

    def test_take(self):
        self.run_("save", SID, stdin=NOTE)
        self.assertIn("改標題", self.run_("take")[1])
        self.assertIn("沒有等著接", self.run_("take")[1])

    def test_remind_once(self):
        self.add({"type": "assistant", "message": {"usage": {"input_tokens": 1, "cache_read_input_tokens": 160000}}})
        go = lambda **env: self.hook("UserPromptSubmit", SID, transcript_path=self.log, env=env)[1]
        self.assertEqual(go(FAST_HANDOFF_AT="0").strip(), "")
        self.assertIn("160,001", go())
        self.assertEqual(go().strip(), "")

    def test_bad_input_never_blocks(self):
        self.assertEqual(self.run_("hook", stdin="不是 JSON")[0], 0)

    def test_install_keeps_others(self):
        p = self.cfg + "/settings.json"
        mine = {"model": "x", "hooks": {"SessionStart": [{"matcher": "clear", "hooks": [{"type": "command", "command": "別人的"}]}]}}
        self.put(p, mine)
        self.run_("install"); self.run_("install")
        s = self.get(p)
        self.assertEqual(len(s["hooks"]["SessionStart"]), 2)
        self.assertIn("✅", self.run_("status")[1])
        self.run_("uninstall")
        self.assertEqual(self.get(p), mine)


unittest.main()
