"""Build the iPhone shortcut "メタグラス" as an unsigned .shortcut file (binary plist).

    python3 shortcuts/build.py            -> shortcuts/dist/*.shortcut

iOS only imports signed shortcuts; sign them on a Mac with shortcuts/sign-on-mac.sh.

Things a file cannot carry and the owner sets once after importing (docs/setup-iphone.md):
- the NAS folder (a Files bookmark made on the device) in the first action "MetaGlasses"
- the album filter of "Find Photos", if the prefilled one did not survive the import
The home Wi-Fi name is asked by an import question.

Action identifiers and parameter keys follow the open-source Cherri compiler's action
definitions (v2.4.0). The album filter template is a best effort; a guard stops both
shortcuts when "Find Photos" returns implausibly many items (filter missing).
"""

from __future__ import annotations

import plistlib
import uuid
from pathlib import Path

OBJ = "￼"
FIND_GUARD = 3000        # more than this from the "Meta AI" album means the filter is missing
SEND_CONFIRM = 200       # more than this to send asks first (a lost album filter on a small library)
MIN_STAMP = 200000000000 # a yyyyMMddHHmm number below this means the number conversion failed
MIN_KEY_CHARS = 20       # yyyyMMdd_HHmmss_ + name + ext


def uid() -> str:
    return str(uuid.uuid4()).upper()


# ---------- values ----------

def out(action: dict, name: str | None = None) -> dict:
    p = action["WFWorkflowActionParameters"]
    return {"Type": "ActionOutput", "OutputUUID": p["UUID"],
            "OutputName": name or p.get("CustomOutputName", "Output")}


def as_number(value: dict) -> dict:
    """Coerce a value to a number. Without this, an If comparing text (e.g. a regex
    group) with a number drops the number on import (seen on iOS 26: empty field)."""
    v = dict(value)
    aggs = [a for a in v.get("Aggrandizements", [])
            if a.get("CoercionItemClass") != "WFNumberContentItem"]
    aggs.append({"Type": "WFCoercionVariableAggrandizement",
                 "CoercionItemClass": "WFNumberContentItem"})
    v["Aggrandizements"] = aggs
    return v


def var(name: str, prop: str | None = None, number: bool = False) -> dict:
    v: dict = {"Type": "Variable", "VariableName": name}
    aggs = []
    if prop:
        aggs.append({"Type": "WFPropertyVariableAggrandizement", "PropertyName": prop,
                     "PropertyUserInfo": 0})
    if number:
        aggs.append({"Type": "WFCoercionVariableAggrandizement",
                     "CoercionItemClass": "WFNumberContentItem"})
    if aggs:
        v["Aggrandizements"] = aggs
    return v


def item(prop: str | None = None) -> dict:
    return var("Repeat Item", prop)


CURRENT_DATE = {"Type": "CurrentDate"}


def attach(v: dict) -> dict:
    return {"Value": v, "WFSerializationType": "WFTextTokenAttachment"}


def as_text(value) -> dict:
    """A plain string, a variable/output value, or an already-built text token string."""
    if isinstance(value, dict) and value.get("WFSerializationType") == "WFTextTokenString":
        return value
    return tstr(value)


def tstr(*parts) -> dict:
    """Text with inline variables. Ranges count UTF-16 code units."""
    text, ranges, pos = "", {}, 0
    for part in parts:
        if isinstance(part, str):
            text += part
            pos += len(part.encode("utf-16-le")) // 2
        else:
            ranges[f"{{{pos}, 1}}"] = part
            text += OBJ
            pos += 1
    value: dict = {"string": text}
    if ranges:
        value["attachmentsByRange"] = ranges
    return {"Value": value, "WFSerializationType": "WFTextTokenString"}


# ---------- actions ----------

class Builder:
    def __init__(self, name: str) -> None:
        self.name = name
        self.actions: list[dict] = []
        self.questions: list[dict] = []
        self.stack: list[tuple[str, str]] = []

    def add(self, ident: str, params: dict | None = None, name: str | None = None) -> dict:
        params = dict(params or {})
        params.setdefault("UUID", uid())
        if name:
            params["CustomOutputName"] = name
        action = {"WFWorkflowActionIdentifier": "is.workflow.actions." + ident,
                  "WFWorkflowActionParameters": params}
        self.actions.append(action)
        return action

    # control flow
    def if_(self, value: dict, condition: int, text=None, number=None) -> None:
        gid = uid()
        if number is not None:            # numeric comparison: the input must be a number too
            value = as_number(value)
        params = {"GroupingIdentifier": gid, "WFControlFlowMode": 0, "WFCondition": condition,
                  "WFInput": {"Type": "Variable", "Variable": attach(value)}}
        if text is not None:
            params["WFConditionalActionString"] = as_text(text)
        if number is not None:
            params["WFNumberValue"] = attach(number) if isinstance(number, dict) else number
        self.add("conditional", params)
        self.stack.append(("conditional", gid))

    def else_(self) -> None:
        kind, gid = self.stack[-1]
        assert kind == "conditional"
        self.add("conditional", {"GroupingIdentifier": gid, "WFControlFlowMode": 1})

    def end(self) -> None:
        kind, gid = self.stack.pop()
        self.add(kind, {"GroupingIdentifier": gid, "WFControlFlowMode": 2})

    def repeat_each(self, value: dict) -> None:
        gid = uid()
        self.add("repeat.each", {"GroupingIdentifier": gid, "WFControlFlowMode": 0,
                                 "WFInput": attach(value)})
        self.stack.append(("repeat.each", gid))

    # common actions
    def text(self, *parts, name: str | None = None) -> dict:
        return self.add("gettext", {"WFTextActionText": tstr(*parts)}, name)

    def set_var(self, name: str, value: dict) -> None:
        self.add("setvariable", {"WFVariableName": name, "WFInput": attach(value)})

    def append_var(self, name: str, value: dict) -> None:
        self.add("appendvariable", {"WFVariableName": name, "WFInput": attach(value)})

    def alert(self, message, title=None, cancel: bool = False) -> None:
        params = {"WFAlertActionMessage": as_text(message),
                  "WFAlertActionCancelButtonShown": cancel}
        if title is not None:
            params["WFAlertActionTitle"] = as_text(title)
        self.add("alert", params)

    def notify(self, title, body) -> None:
        self.add("notification", {
            "WFNotificationActionTitle": as_text(title),
            "WFNotificationActionBody": as_text(body)})

    def stop(self) -> None:
        self.add("exit")

    def stop_with_alert(self, message) -> None:
        self.alert(message)
        self.stop()

    def stop_with_notification(self, title, body) -> None:
        self.notify(title, body)
        self.stop()

    def stop_with_message(self, message) -> None:
        """Automation runs show a notification; a manual run shows an alert. Then stop."""
        self.if_(var("モード"), 4, text="自動")
        self.notify("メタグラス: 止まりました", message)
        self.else_()
        self.alert(message)
        self.end()
        self.stop()

    def format_date(self, date: dict, fmt: str, name: str | None = None) -> dict:
        return self.add("format.date", {"WFDate": tstr(date), "WFDateFormatStyle": "Custom",
                                        "WFDateFormat": fmt, "WFTimeFormatStyle": "None"}, name)

    def as_text_var(self, name: str, value: dict) -> None:
        """Get File returns a file; compare its text, not the file object."""
        txt = self.add("detect.text", {"WFInput": attach(value)}, name + "（テキスト）")
        self.set_var(name, out(txt))

    def match(self, text_value: dict, pattern: str) -> dict:
        return self.add("text.match", {"WFMatchTextPattern": pattern, "text": tstr(text_value),
                                       "WFMatchTextCaseSensitive": True})

    def group(self, matches: dict, index: int, name: str) -> dict:
        return self.add("text.match.getgroup", {"matches": attach(out(matches, "Matches")),
                                                "WFGetGroupType": "Group At Index",
                                                "WFGroupIndex": index}, name)

    def count(self, value: dict, what: str = "Items", name: str | None = None) -> dict:
        return self.add("count", {"Input": attach(value), "WFCountType": what}, name)

    def get_file(self, folder: dict, *path, name: str | None = None) -> dict:
        return self.add("documentpicker.open", {
            "WFFile": attach(out(folder)), "WFGetFilePath": tstr(*path),
            "WFFileErrorIfNotFound": False, "WFShowFilePicker": False}, name)

    def save_file(self, folder: dict, content: dict, *path) -> dict:
        return self.add("documentpicker.save", {
            "WFInput": attach(content), "WFAskWhereToSave": False, "WFSaveFileOverwrite": True,
            "WFFolder": attach(out(folder)), "WFFileDestinationPath": tstr(*path)})

    # building blocks shared by the three shortcuts
    def home_wifi_only(self) -> None:
        ssid = self.text("", name="家のWi-Fi名")
        self.questions.append({"ActionIndex": len(self.actions) - 1, "Category": "Parameter",
                               "DefaultValue": "", "ParameterKey": "WFTextActionText",
                               "Text": "家の Wi-Fi の名前（SSID）を入力してください"})
        wifi = self.add("getwifi", {"WFNetworkDetailsNetwork": "Wi-Fi",
                                    "WFWiFiDetail": "Network Name"}, "Wi-Fi名")
        self.if_(out(wifi), 5, text=tstr(out(ssid)))     # is not
        self.stop()
        self.end()

    def folder(self) -> dict:
        # Empty file reference: the owner picks MetaGlasses on the NAS once after import.
        return self.add("file", {}, "MetaGlasses")

    def find_meta_ai(self, guard_message: str) -> dict:
        find = self.add("filter.photos", {
            "WFContentItemFilter": {
                "Value": {
                    "WFActionParameterFilterPrefix": 1,
                    "WFContentPredicateBoundedDate": False,
                    "WFActionParameterFilterTemplates": [{
                        "Operator": 4, "Property": "Album", "Removable": True,
                        "Values": {"Unit": 4, "Enumeration": {
                            "Value": "Meta AI", "WFSerializationType": "WFStringSubstitutableState"}},
                    }],
                },
                "WFSerializationType": "WFContentPredicateTableTemplate",
            },
            "WFContentItemSortProperty": "Creation Date",
            "WFContentItemSortOrder": "Oldest First",
        }, "Meta AI の写真")
        found = self.count(out(find), name="見つかった数")
        self.if_(out(found), 2, number=FIND_GUARD)       # greater than
        self.stop_with_message(guard_message)
        self.end()
        return find

    def make_key(self) -> dict:
        """key = yyyyMMdd_HHmmss of Creation Date + _ + Name + . + File Extension."""
        stamp = self.format_date(item("Creation Date"), "yyyyMMdd_HHmmss", "作成日時")
        key = self.text(out(stamp), "_", item("Name"), ".", item("File Extension"), name="key")
        chars = self.count(out(key), "Characters", "keyの長さ")
        self.if_(out(chars), 0, number=MIN_KEY_CHARS)    # less than
        self.stop_with_message(tstr("写真の名前を作れませんでした（", out(key),
                                    "）。手順書の確認ポイントを見てください。"))
        self.end()
        self.if_(out(key), 99, text="/")                 # a path separator could escape media/
        self.stop_with_message(tstr("名前に / を含む写真があります（", out(key), "）。止めます。"))
        self.end()
        return key

    def check_list(self, list_text_var: str = "一覧") -> None:
        """Decide whether the list may be used for deleting. Positive logic: 一覧OK becomes
        "ok" only inside every passing check (present, not error=1, all stamps readable,
        now inside [valid_from, valid_until]). Otherwise 理由 says why. Never stops: in a
        manual run a bad list only skips deletion, sending still happens."""
        ng = self.text("ng", name="一覧判定の初期値")
        self.set_var("一覧OK", out(ng))
        why = self.text("一覧が有効期間の外です（古いか、確認役（Raspberry Pi）・iPhone の時計がずれているか、"
                        "iPhone の暦が和暦）", name="理由_期間外")
        self.set_var("理由", out(why))
        self.if_(var(list_text_var), 100)                                # has any value
        self.if_(var(list_text_var), 999, text="error=1")                # does not contain
        window = self.match(var(list_text_var), r"valid_from=(\d{12}) valid_until=(\d{12})")
        start = self.group(window, 1, "有効開始")
        self.set_var("有効開始", out(start))
        until = self.group(window, 2, "有効期限")
        self.set_var("有効期限", out(until))
        now = self.format_date(CURRENT_DATE, "yyyyMMddHHmm", "現在")
        self.set_var("現在", out(now))
        self.if_(var("現在", number=True), 2, number=MIN_STAMP)
        self.if_(var("有効期限", number=True), 2, number=MIN_STAMP)
        self.if_(var("有効開始", number=True), 2, number=MIN_STAMP)
        self.if_(var("現在", number=True), 1, number=var("有効期限", number=True))   # <=
        self.if_(var("現在", number=True), 3, number=var("有効開始", number=True))   # >=
        yes = self.text("ok", name="一覧OK")
        self.set_var("一覧OK", out(yes))
        for _ in range(5):
            self.end()
        self.else_()                                                      # error=1
        failed = self.text("確認に失敗しています（Raspberry Pi の run.log を見てください）", name="理由_失敗")
        self.set_var("理由", out(failed))
        self.end()
        self.else_()                                                      # no list text
        missing = self.text("一覧が読めません（Raspberry Pi の確認が動いていない可能性）", name="理由_なし")
        self.set_var("理由", out(missing))
        self.end()
        summary = self.match(var(list_text_var), r"# 消せる: (.*)")
        text = self.group(summary, 1, "要約")
        self.set_var("要約", out(text))

    def send_new(self, folder: dict, retry_var: str = "送り直し") -> None:
        """Find the album again (after any deletion) and send what the NAS does not have."""
        find = self.find_meta_ai(GUARD)
        many = self.count(out(find), name="送る候補の数")
        self.if_(out(many), 2, number=SEND_CONFIRM)
        self.if_(var("モード"), 4, text="自動")
        self.stop_with_notification("メタグラス: 送りませんでした",
                                    tstr(out(many), " 件見つかりました。アルバムの絞り込みを確かめてから、"
                                         "手でショートカットを実行してください。"))
        self.else_()
        self.alert(tstr("「Meta AI」アルバムから ", out(many), " 件が見つかりました。アルバムの絞り込みが"
                        "正しければ続けてください（写真アプリのアルバムの件数と同じか確認）。"),
                   title="たくさん送ります", cancel=True)
        self.end()
        self.end()
        self.repeat_each(out(find))
        key = self.make_key()
        manifest = self.get_file(folder, "media/", out(key), ".manifest.txt", name="既存のmanifest")
        send = self.text("送る", name="送る")
        self.set_var("判定", out(send))
        self.if_(out(manifest), 100)                                      # has any value
        self.if_(var(retry_var), 999, text=tstr("|", out(key), "|"))      # does not contain
        skip = self.text("送らない", name="送らない")
        self.set_var("判定", out(skip))
        self.end()
        self.end()
        self.if_(var("判定"), 4, text="送る")
        # Order matters: the original first, the manifest last (= "upload finished").
        self.save_file(folder, item(), "media/", out(key))
        digest = self.add("hash", {"WFInput": attach(item()), "WFHashType": "SHA256"}, "SHA256")
        size = self.add("format.filesize", {"WFFileSize": tstr(item("File Size")),
                                            "WFFileSizeFormat": "Bytes",
                                            "WFFileSizeIncludeUnits": False}, "サイズ")
        body = self.text("size=", out(size), "\nsha256=", out(digest), "\ncreated=",
                         item("Creation Date"), "\n", name="manifest")
        self.save_file(folder, out(body), "media/", out(key), ".manifest.txt")
        self.append_var("送った", out(key))
        self.end()
        self.end()

    def plist(self) -> dict:
        assert not self.stack, f"{self.name}: unclosed block"
        return {
            "WFWorkflowClientVersion": "2302.0.4",
            "WFWorkflowMinimumClientVersion": 900,
            "WFWorkflowMinimumClientVersionString": "900",
            "WFWorkflowIcon": {"WFWorkflowIconStartColor": 463140863,
                               "WFWorkflowIconGlyphNumber": 59511},
            "WFWorkflowActions": self.actions,
            "WFWorkflowImportQuestions": self.questions,
            "WFWorkflowTypes": [],
            # The automation passes the text 自動; a manual run passes nothing.
            # WFWorkflowNoInputBehavior is deliberately absent: absent = "Continue" (the
            # alternatives AskForInput / GetClipboard could prompt, or pick up a copied 自動).
            "WFWorkflowInputContentItemClasses": ["WFStringContentItem"],
            "WFQuickActionSurfaces": [],
            "WFWorkflowHasShortcutInputVariables": True,
        }


GUARD = ("「Meta AI」アルバムの絞り込みが設定されていないようです（3000 件を超えました）。"
         "ショートカットを開き、「写真を検索」に「アルバム が Meta AI」を設定してください。")


SHORTCUT_INPUT = {"Type": "ExtensionInput"}


def build_unified() -> Builder:
    """One shortcut. Manual run: delete what the Raspberry Pi verified (after confirmation),
    then send new items. Automation (input 自動): send only, then notify the summary."""
    b = Builder("メタグラス")
    b.home_wifi_only()
    manual = b.text("手動", name="手動")
    b.set_var("モード", out(manual))
    # Turn the input into text first: on iOS 26 a text condition directly on "Shortcut Input"
    # is marked invalid and its value dropped on import (2026-12-15).
    given = b.text(SHORTCUT_INPUT, name="入力")
    b.if_(out(given), 99, text="自動")                             # contains
    auto = b.text("自動", name="自動")
    b.set_var("モード", out(auto))
    b.end()
    folder = b.folder()
    # Without the NAS folder, Save File would fall back to iCloud Drive. deletable.txt exists
    # only on the NAS (the Raspberry Pi writes it), so its absence means "wrong or unset folder": stop.
    lst = b.get_file(folder, "_status/deletable.txt", name="一覧ファイル")
    b.if_(out(lst), 101)                                              # does not have any value
    b.stop_with_message("NAS の MetaGlasses フォルダが設定されていないか、NAS につながっていません。"
                        "ショートカットの「ファイル」アクションで NAS のフォルダを選んでください。")
    b.end()
    b.as_text_var("一覧", out(lst))
    b.check_list("一覧")
    retry = b.get_file(folder, "_status/retry.txt", name="送り直し一覧")
    b.as_text_var("送り直し", out(retry))
    empty = b.text("", name="空")
    b.set_var("見たkey", out(empty))
    b.set_var("消すkey", out(empty))

    # ---- manual run: delete first (sending can take long; do not make the owner wait) ----
    b.if_(var("モード"), 5, text="自動")                              # is not 自動
    b.if_(var("一覧OK"), 4, text="ok")
    find = b.find_meta_ai(GUARD)
    b.repeat_each(out(find))
    key = b.make_key()
    b.if_(var("見たkey"), 99, text=tstr("|", out(key), "|"))
    # The same key twice: only one copy can be on the NAS, so deleting both is unsafe.
    b.append_var("重複", out(key))
    b.end()
    seen = b.text(var("見たkey"), "|", out(key), "|\n", name="見たkey更新")
    b.set_var("見たkey", out(seen))
    b.if_(var("一覧"), 99, text=tstr("|", out(key), "|"))
    b.append_var("消す写真", item())
    keys = b.text(var("消すkey"), "|", out(key), "|\n", name="消すkey更新")
    b.set_var("消すkey", out(keys))
    b.end()
    b.end()
    b.if_(var("重複"), 100)
    b.stop_with_message(tstr("同じ名前の写真が複数あります（", var("重複"),
                             "）。削除も送信もしません。写真アプリで確認してください。"))
    b.end()
    n = b.count(var("消す写真"), name="消す数")
    b.if_(out(n), 2, number=0)                                        # count is a number
    b.alert(tstr("NAS で中身を確かめ終えたものだけです。\n", var("要約"),
                 "\nキャンセルすると、削除も送信もしません。"),
            title=tstr(out(n), " 件を iPhone から削除"), cancel=True)
    # iOS asks once more before deleting; deleted items stay in "Recently Deleted" for 30 days.
    b.add("deletephotos", {"photos": attach(var("消す写真"))})
    stamp = b.format_date(CURRENT_DATE, "yyyyMMdd-HHmmss", "記録時刻")
    b.save_file(folder, var("消すkey"), "_status/deleted/deleted-", out(stamp), ".txt")
    b.notify("メタグラス: 削除しました", tstr(out(n), " 件。NAS の原本はそのまま残っています。"))
    b.end()
    b.else_()                                                         # list not usable
    b.alert(tstr("今回は削除しません。", var("理由"), "\n新しい写真・動画の送信は続けます。"))
    b.end()
    b.end()

    # ---- both modes: send new items ----
    b.send_new(folder)
    sent = b.count(var("送った"), name="送った数")

    # ---- report ----
    counts = b.match(var("一覧"), r"summary count=(\d+)")
    c = b.group(counts, 1, "消せる数")
    b.if_(var("モード"), 4, text="自動")
    b.if_(var("一覧OK"), 4, text="ok")
    # Text comparison ("is not 0"): iOS marks "greater than" on a regex group (text) invalid.
    b.if_(out(c, "消せる数"), 5, text="0")
    b.notify("メタグラス: 消せます", tstr(var("要約"), "\nショートカット「メタグラス」を押すと削除できます。"))
    b.end()
    b.else_()
    b.notify("メタグラス: 確認が止まっています", var("理由"))
    b.end()
    b.if_(var("一覧"), 999, text="attention=0")
    b.notify("メタグラス: 確認が必要なファイルがあります", "NAS の _status/report.txt を見てください。")
    b.end()
    b.end()
    b.if_(out(sent), 2, number=0)
    b.notify("メタグラス: NAS へ送りました", tstr(out(sent), " 件。15 分ほどで確認が終わり、次から消せます。"))
    b.else_()
    b.if_(var("モード"), 5, text="自動")
    b.notify("メタグラス: 新しく送るものはありません", var("要約"))
    b.end()
    b.end()
    return b


BUILDERS = (build_unified,)


def main() -> None:
    dist = Path(__file__).resolve().parent / "dist"
    dist.mkdir(exist_ok=True)
    for build in BUILDERS:
        b = build()
        path = dist / f"{b.name}.shortcut"
        with open(path, "wb") as fh:
            plistlib.dump(b.plist(), fh, fmt=plistlib.FMT_BINARY)
        print(f"{path.name}: {len(b.actions)} actions")


if __name__ == "__main__":
    main()
