#!/usr/bin/env python3
"""fast-handoff：把長對話交接寫短、原話留住，/clear 之後自動接上。只用 Python 標準函式庫。

給 Claude 用：  words [對話編號]｜save [對話編號] < 交接｜check [對話編號]｜take
給人用：        install｜uninstall｜status
給 hook 用：    hook（從 stdin 收事件，出任何錯都不擋使用者）
"""
import datetime as D
import glob
import json
import os
import re
import shutil
import sys
import tempfile
import time

LIMIT = 5000        # 交接檔字數上限
SINCE_LIMIT = 3000  # 交接寫好之後補上的原話，最多幾個字
RULES_LIMIT = 1000  # 交接漏寫、但聽起來像規矩的原話，最多補幾個字
WORDS_LIMIT = 12000  # words 一次印幾個字，全部的另存 words.md
REMIND_AT = 150_000  # 對話到幾個 token 提醒一次，環境變數 FAST_HANDOFF_AT 可改，0＝不提醒

CONFIG = os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")
STORE = os.path.expanduser(os.environ.get("FAST_HANDOFF_DIR") or "~/.fast-handoff")
HERE = os.path.abspath(__file__)
RULE = re.compile(r"以後|一律|不准|不要|不可以|不能|禁止|每次|都要|記得|\b(?:always|never|don't|do not|must)\b", re.I)
SKIP = re.compile(r"<system-reminder>.*?</system-reminder>|<task-notification>.*?</task-notification>"
                  r"|<local-command-\w+>.*?</local-command-\w+>", re.S)


def die(msg):
    print("❌ " + msg)
    sys.exit(1)


def read(path, default=""):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return default


def write(path, text):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # 交接有原話，只給自己讀
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def session_id(args):
    s = args[0] if args else os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if not re.fullmatch(r"[0-9A-Za-z_-]{8,}", s):
        die("不知道是哪個對話，請把對話編號放在指令後面")
    return s


def box(sid, name):
    return os.path.join(STORE, sid, name)


def transcript(sid):
    found = glob.glob(os.path.join(glob.escape(CONFIG), "projects", "*", sid + ".jsonl"))
    return found[0] if found else ""


def stamp(text):
    try:
        return D.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return 0.0


def plain(content):
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return ""
        content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    if not isinstance(content, str):
        return ""
    text = SKIP.sub("", content).strip()
    if "<command-name>" in text:  # 斜線指令只留後面自己打的字
        m = re.search(r"<command-args>(.*?)</command-args>", text, re.S)
        text = m[1].strip() if m else ""
    return "" if text.startswith("[Request interrupted") else text


def his_words(path):
    """使用者本人打的字：[(時間, 原文)]。工具結果、系統通知、別的程式送進來的都不算。"""
    out = []
    try:
        lines = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return out
    with lines:
        for line in lines:
            if '"user"' not in line and '"queued_command"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            origin, body = d.get("origin"), None
            if d.get("type") == "user" and not (d.get("isMeta") or d.get("isSidechain") or d.get("isCompactSummary")):
                body = (d.get("message") or {}).get("content")
            elif d.get("type") == "attachment":  # Claude 還在忙時插進來的話
                a = d.get("attachment") or {}
                if a.get("type") == "queued_command" and a.get("commandMode", "prompt") == "prompt" and not a.get("isMeta"):
                    body, origin = a.get("prompt"), a.get("origin") or origin
            if body is None or (isinstance(origin, dict) and origin.get("kind") not in (None, "human")):
                continue
            text = plain(body)
            if text and not (out and out[-1][1] == text):
                out.append((stamp(d.get("timestamp")), text))
    return out


def all_words(sid, path):
    """連續換手時，前幾段的原話也算：接手時存在 past.json"""
    try:
        past = [tuple(w) for w in json.loads(read(box(sid, "past.json"), "[]"))]
    except ValueError:
        past = []
    return past + his_words(path)


def show(words, budget, each):
    """新的優先，印到字數用完；回傳（印出來的字, 省略幾句）"""
    keep, used = [], 0
    for at, text in reversed(words):
        text = " ".join(text.split())
        if len(text) > each:
            text = text[:each] + "…（後面省略）"
        used += len(text) + 15
        if used > budget:
            break
        keep.append(time.strftime("- %m-%d %H:%M ", time.localtime(at)) + text)
    return "\n".join(reversed(keep)), len(words) - len(keep)


def section(note, key):
    m = re.search(r"^##[^\n]*" + key + r"[^\n]*\n(.*?)(?=^## |\Z)", note, re.S | re.M)
    return m[1].strip() if m else None


def problems(note, words):
    bad = []
    if len(note) > LIMIT:
        bad.append(f"太長：{len(note)} 字，上限 {LIMIT}。做完的拿掉、同類併一條，安全限制不准刪")
    for key in ("現況", "待辦", "原話", "不要再做", "還沒查證"):
        if not section(note, key):
            bad.append(f"少了「{key}」這一節，或裡面是空的。真的沒有就寫「沒有」")
    if re.search(r"<填[^>\n]*>", note):
        bad.append("範本的 <填…> 還沒換掉")
    todo = section(note, "待辦")
    if todo and todo != "沒有" and len([x for x in todo.splitlines() if x.startswith("|")]) < 3:
        bad.append("待辦要用一張表格寫")
    said = "".join("".join(t.split()) + "\n" for _, t in words)
    quotes = section(note, "原話")
    if quotes and not (quotes == "沒有" and not words):
        for line in quotes.splitlines():
            if not line.strip():
                continue
            m = re.match(r"\s*-\s*「(.+?)」\s*→\s*\S", line)
            if not m:
                bad.append(f"原話這行格式不對，要寫成 - 「原話」→ 以後怎麼做：{line.strip()[:40]}")
            elif "".join(m[1].split()) not in said:
                bad.append(f"對不到這句原話，引號裡要一字不改、不接兩段：「{m[1][:40]}」")
    return bad


def cmd_words(args):
    sid = session_id(args)
    path = transcript(sid)
    if not path:
        die("找不到這個對話的紀錄檔")
    words = all_words(sid, path)
    write(box(sid, "words.md"), "".join(
        time.strftime("## %m-%d %H:%M\n", time.localtime(at)) + t + "\n\n" for at, t in words))
    text, left = show(words, WORDS_LIMIT, 600)
    print(f"使用者講了 {len(words)} 則（含前幾次換手前的）" + (f"，先列最新的，前面 {left} 則" if left else "，") + f"全文在 {box(sid, 'words.md')}")
    print(text)


def cmd_check(args):
    sid = session_id(args)
    path = transcript(sid)
    if not path:
        die("找不到這個對話的紀錄檔")
    note = read(box(sid, "note.md"))
    meta = box(sid, "meta.json")
    bad = problems(note, all_words(sid, path)) if note.strip() else ["還沒有交接檔"]
    if bad:
        if os.path.exists(meta):
            os.remove(meta)  # 沒過就不能被接走
        print("\n".join("❌ " + b for b in bad))
        print("還沒存成，先不要清空。改好後用同一個 save 指令整份重存")
        sys.exit(1)
    write(meta, json.dumps({"cwd": os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd(), "ready": time.time(),
                            "transcript": path, "taken": False}, ensure_ascii=False))
    print(f"✅ 備好了，{len(note)} 字。請使用者打 /clear，清空後直接問就好")


def cmd_save(args):
    sid = session_id(args)
    path = transcript(sid)
    write(box(sid, "note.md"), sys.stdin.buffer.read().decode("utf-8", "replace").strip() + "\n")
    if path and not os.path.exists(box(sid, "words.md")):
        write(box(sid, "words.md"), "".join(t + "\n\n" for _, t in all_words(sid, path)))
    cmd_check([sid])


def meta_of(sid):
    try:
        return json.loads(read(box(sid, "meta.json"), "{}"))
    except ValueError:
        return {}


def deliver(sid, new=""):
    """交接＋寫好之後他又講的話。拿走一次就標記，不會在下次清空又跑出來。"""
    meta, note = meta_of(sid), read(box(sid, "note.md"))
    if not meta or meta.get("taken") or not note.strip():
        return ""
    words = all_words(sid, meta.get("transcript", ""))
    if new and new != sid:
        write(box(new, "past.json"), json.dumps(words, ensure_ascii=False))
    later = [w for w in words if w[0] > meta["ready"]]
    quoted = ["".join(q.split()) for q in re.findall(r"「(.+?)」\s*→", section(note, "原話") or "")]
    missed = [w for w in words if w[0] <= meta["ready"] and RULE.search(w[1])
              and not any(q in "".join(w[1].split()) for q in quoted)]
    text, left = show(later, SINCE_LIMIT, 600)
    out = ["【交接】你接手上一段對話，使用者沒有換人，也不想重講一次。",
           "交接寫得到的，第一句直接回答，不要先報進度、不要重讀舊紀錄。要動手改東西才先看一次現況。",
           "他問「為什麼」「怎麼會」「某件事怎麼了」而交接沒寫答案時，先說還沒查到，查了再答，不准先給猜的。",
           time.strftime("交接寫於 %m-%d %H:%M，", time.localtime(meta["ready"])) + "別處送來的回報如果比這個早，以交接為準。",
           "交接沒寫到的就說不確定，再去查他的原話全文：" + box(sid, "words.md"), "", note.strip()]
    if missed:
        text2, left2 = show(missed, RULES_LIMIT, 200)
        out += ["", "## 交接沒寫到、但聽起來像規矩的原話（程式挑的，可能只講那一次；改口過的以最新為準"
                + (f"；放不下，還有 {left2} 則在原話全文" if left2 else "") + "）", text2]
    if later:
        out += ["", f"## 交接寫好之後他又講的（{len(later)} 則" + (f"，太長，較早的 {left} 則沒列" if left else "")
                + "；這段時間 Claude 做了什麼沒有記到，要先查）", text]
        write(box(sid, "words.md"), read(box(sid, "words.md")) + "".join(t + "\n\n" for _, t in later))
    meta["taken"] = True
    write(box(sid, "meta.json"), json.dumps(meta, ensure_ascii=False))
    return "\n".join(out)


def cmd_take(args):
    cwd = os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    ready = []
    for path in glob.glob(os.path.join(glob.escape(STORE), "*", "meta.json")):
        sid = os.path.basename(os.path.dirname(path))
        m = meta_of(sid)
        if m and not m.get("taken") and m.get("cwd") == cwd:
            ready.append((m["ready"], sid))
    print(deliver(max(ready)[1], os.environ.get("CLAUDE_CODE_SESSION_ID", "")) if ready else "這個資料夾沒有等著接的交接")


def tokens(path):
    """最近一次回覆送了多少 token 進模型＝對話現在多長"""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 500_000))
            tail = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return 0
    for line in reversed(tail):
        if '"usage"' not in line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("type") == "assistant" and not d.get("isSidechain"):
            u = (d.get("message") or {}).get("usage") or {}
            n = sum(u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            if n:
                return n
    return 0


def cmd_hook(args):
    try:
        e = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))
        event, sid = e.get("hook_event_name"), e.get("session_id", "")
        # 清空時對話編號會換：先記舊的是誰，新的只接它自己那份，不會接到同資料夾別的對話
        last = os.path.join(STORE, "cleared-" + re.sub(r"\W", "_", e.get("cwd", ""))[-120:])
        if event == "SessionEnd" and e.get("reason") == "clear" and meta_of(sid):
            write(last, f"{sid} {time.time()}")
        elif event == "SessionStart" and e.get("source") == "clear":
            old = read(last).split()
            if len(old) == 2:
                os.remove(last)
                if time.time() - float(old[1]) < 30:
                    text = deliver(old[0], sid)
                    if text:
                        print(json.dumps({"systemMessage": "交接接上了，直接問。", "hookSpecificOutput": {
                            "hookEventName": "SessionStart", "additionalContext": text}}, ensure_ascii=False))
        elif event == "UserPromptSubmit":
            limit = int(os.environ.get("FAST_HANDOFF_AT", REMIND_AT))
            flag = os.path.join(tempfile.gettempdir(), "fast-handoff-" + re.sub(r"\W", "_", sid))
            if limit > 0 and not os.path.exists(flag) and not meta_of(sid):
                n = tokens(e.get("transcript_path", ""))
                if n >= limit:
                    open(flag, "w").close()
                    print(f"【fast-handoff】這個對話已經約 {n:,} token。先把使用者這句答完，最後加一句："
                          "對話變長了，要換手就打 /fast-handoff。不要自己開始寫交接。")
    except Exception as err:  # hook 壞掉不能害使用者沒辦法講話
        print(f"fast-handoff：{err!r}", file=sys.stderr)


EVENTS = {"SessionEnd": "clear", "SessionStart": "clear", "UserPromptSubmit": None}


def settings_path():
    root = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))  # …/.claude/skills/fast-handoff/handoff.py
    if os.path.basename(os.path.dirname(os.path.dirname(HERE))) != "skills":
        die("請先把整個 fast-handoff 資料夾放進 ~/.claude/skills/ 再安裝")
    personal = os.path.realpath(root) == os.path.realpath(CONFIG)
    return os.path.join(root, "settings.json" if personal else "settings.local.json")


def edit_settings(add):
    path = settings_path()
    old = read(path)
    try:
        s = json.loads(old) if old.strip() else {}
    except ValueError:
        die(f"{path} 不是正確的 JSON，沒有動它")
    hooks = s.setdefault("hooks", {})
    for event, matcher in EVENTS.items():
        groups = []
        for g in hooks.get(event, []):  # 先拿掉自己舊的，別人的原樣留著
            rest = [h for h in g.get("hooks", []) if "fast-handoff" not in h.get("command", "")]
            if rest or not g.get("hooks"):
                groups.append({**g, "hooks": rest})
        if add:
            python = "python3" if os.name == "posix" else f'"{sys.executable}"'
            g = {"hooks": [{"type": "command", "command": f'{python} "{HERE}" hook', "timeout": 10}]}
            groups.append({"matcher": matcher, **g} if matcher else g)
        if groups:
            hooks[event] = groups
        else:
            hooks.pop(event, None)
    if not hooks:
        s.pop("hooks")
    if old:
        shutil.copy2(path, path + time.strftime(".bak-%Y%m%d-%H%M%S"))
    with open(path, "w", encoding="utf-8") as f:
        f.write(json.dumps(s, ensure_ascii=False, indent=2) + "\n")
    print(f"✅ {'裝好了' if add else '拿掉了'}：{path}" + ("（原本的有備份在旁邊）" if old else ""))
    print("開著的對話要重開，新設定才保證有效" if add else f"交接檔還在 {STORE}，不要了可以自己刪；skill 資料夾也可以刪了")


def cmd_status(args):
    s = read(settings_path())
    print("hook：" + ("✅ 三個都在" if s.count("fast-handoff/handoff.py") >= 3 else "❌ 沒裝好，跑一次 install"))
    print("交接存在：" + STORE)


COMMANDS = {"words": cmd_words, "save": cmd_save, "check": cmd_check, "take": cmd_take, "hook": cmd_hook,
            "status": cmd_status, "install": lambda a: edit_settings(True), "uninstall": lambda a: edit_settings(False)}

if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        print(__doc__)
        sys.exit(2)
    COMMANDS[sys.argv[1]](sys.argv[2:])
