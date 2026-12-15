import plistlib
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shortcuts"))
import build  # noqa: E402

OBJ = "￼"


def walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v)


def ident(a):
    return a["WFWorkflowActionIdentifier"].removeprefix("is.workflow.actions.")


def params(a):
    return a["WFWorkflowActionParameters"]


def cond_var(p):
    v = p.get("WFInput", {}).get("Variable", {}).get("Value", {})
    return v.get("VariableName") or v.get("OutputName") or v.get("Type")


def cond_text(p):
    return p.get("WFConditionalActionString", {}).get("Value", {}).get("string")


def open_blocks(acts, upto):
    """Blocks open at index `upto`: list of (params of the start action, in_else)."""
    stack = []
    for a in acts[:upto]:
        p = params(a)
        if ident(a) in ("conditional", "repeat.each"):
            mode = p["WFControlFlowMode"]
            if mode == 0:
                stack.append([p, False])
            elif mode == 1:
                stack[-1][1] = True
            elif mode == 2:
                stack.pop()
    return stack


class UnifiedShortcutTests(unittest.TestCase):
    def setUp(self):
        self.b = build.build_unified()
        self.acts = self.b.actions
        self.ids = [ident(a) for a in self.acts]

    def test_single_shortcut(self):
        self.assertEqual([f().name for f in build.BUILDERS], ["メタグラス"])

    def test_plist_round_trip_and_accepts_text_input(self):
        plist = self.b.plist()
        data = plistlib.dumps(plist, fmt=plistlib.FMT_BINARY)
        self.assertEqual(plistlib.loads(data)["WFWorkflowActions"], self.acts)
        self.assertEqual(plist["WFWorkflowInputContentItemClasses"], ["WFStringContentItem"])
        self.assertTrue(plist["WFWorkflowHasShortcutInputVariables"])
        # No-input behaviour stays the default "Continue": never ask, never read the clipboard.
        self.assertNotIn("WFWorkflowNoInputBehavior", plist)

    def test_control_flow_balanced(self):
        stack = []
        for a in self.acts:
            p = params(a)
            if ident(a) in ("conditional", "repeat.each"):
                if p["WFControlFlowMode"] == 0:
                    stack.append(p["GroupingIdentifier"])
                elif p["WFControlFlowMode"] == 1:
                    self.assertEqual(stack[-1], p["GroupingIdentifier"])
                else:
                    self.assertEqual(stack.pop(), p["GroupingIdentifier"])
        self.assertEqual(stack, [])

    def test_outputs_refer_to_earlier_actions(self):
        seen = set()
        for a in self.acts:
            for node in walk(params(a)):
                if node.get("Type") == "ActionOutput":
                    self.assertIn(node["OutputUUID"], seen, ident(a))
            seen.add(params(a)["UUID"])

    def test_text_attachments_sit_on_placeholders(self):
        for node in walk(self.acts):
            if node.get("WFSerializationType") == "WFTextTokenString":
                text = node["Value"]["string"]
                units = text.encode("utf-16-le")
                ranges = node["Value"].get("attachmentsByRange", {})
                self.assertEqual(len(ranges), text.count(OBJ))
                for r in ranges:
                    pos = int(r.strip("{}").split(",")[0])
                    self.assertEqual(units[pos * 2:pos * 2 + 2].decode("utf-16-le"), OBJ)

    def test_starts_with_home_wifi_check_and_ssid_question(self):
        self.assertEqual(self.ids[:4], ["gettext", "getwifi", "conditional", "exit"])
        (q,) = self.b.questions
        self.assertEqual(ident(self.acts[q["ActionIndex"]]), "gettext")

    def test_mode_comes_from_shortcut_input_as_text(self):
        # The If compares a Text action holding the input, never Shortcut Input directly.
        self.assertFalse(any(ident(a) == "conditional" and cond_var(params(a)) == "ExtensionInput"
                             for a in self.acts))
        p = next(params(a) for a in self.acts if ident(a) == "conditional"
                 and cond_var(params(a)) == "入力")
        self.assertEqual((p["WFCondition"], cond_text(p)), (99, "自動"))
        src = next(a for a in self.acts if params(a)["UUID"] == p["WFInput"]["Variable"]["Value"]["OutputUUID"])
        self.assertEqual(ident(src), "gettext")
        self.assertEqual(src["WFWorkflowActionParameters"]["WFTextActionText"]["Value"]
                         ["attachmentsByRange"]["{0, 1}"]["Type"], "ExtensionInput")

    def test_nas_marker_checked_before_photos_or_saves(self):
        first_find = self.ids.index("filter.photos")
        first_save = self.ids.index("documentpicker.save")
        opened = next(params(a) for a in self.acts if ident(a) == "documentpicker.open")
        self.assertEqual(opened["WFGetFilePath"]["Value"]["string"], "_status/deletable.txt")
        marker = next(i for i, a in enumerate(self.acts) if ident(a) == "conditional"
                      and params(a).get("WFCondition") == 101)
        self.assertLess(marker, min(first_find, first_save))
        self.assertIn("exit", self.ids[marker:marker + 8])

    def test_delete_only_in_manual_mode_with_usable_list_after_cancellable_alert(self):
        (i,) = [j for j, x in enumerate(self.ids) if x == "deletephotos"]
        blocks = open_blocks(self.acts, i)
        conds = [(cond_var(p), p.get("WFCondition"), cond_text(p), in_else)
                 for p, in_else in blocks if "WFCondition" in p]
        self.assertIn(("モード", 5, "自動", False), conds)      # not in automation
        self.assertIn(("一覧OK", 4, "ok", False), conds)        # list proven usable
        alert = params(self.acts[i - 1])
        self.assertEqual(ident(self.acts[i - 1]), "alert")
        self.assertTrue(alert["WFAlertActionCancelButtonShown"])
        self.assertEqual(params(self.acts[i])["photos"]["Value"]["VariableName"], "消す写真")

    def test_photos_to_delete_only_when_key_in_list(self):
        for j, a in enumerate(self.acts):
            p = params(a)
            if ident(a) == "appendvariable" and p["WFVariableName"] == "消す写真":
                inner = open_blocks(self.acts, j)[-1][0]
                self.assertEqual((cond_var(inner), inner["WFCondition"]), ("一覧", 99))
                self.assertTrue(cond_text(inner).startswith("|") and cond_text(inner).endswith("|"))

    def test_list_ok_set_only_under_positive_checks(self):
        sets = [j for j, a in enumerate(self.acts) if ident(a) == "setvariable"
                and params(a)["WFVariableName"] == "一覧OK"]
        oks = []
        for j in sets:
            src = params(self.acts[j])["WFInput"]["Value"]["OutputUUID"]
            txt = next(params(x) for x in self.acts if params(x)["UUID"] == src)
            if txt["WFTextActionText"]["Value"]["string"] == "ok":
                oks.append(j)
        (j,) = oks
        conds = [(p["WFCondition"], in_else) for p, in_else in open_blocks(self.acts, j)]
        # has value, not error=1, three stamp checks, now <= until, now >= start; no else branch
        self.assertEqual(conds, [(100, False), (999, False), (2, False), (2, False), (2, False),
                                 (1, False), (3, False)])

    def test_send_finds_again_after_delete_and_saves_original_before_manifest(self):
        finds = [j for j, x in enumerate(self.ids) if x == "filter.photos"]
        self.assertEqual(len(finds), 2)
        delete = self.ids.index("deletephotos")
        self.assertLess(finds[0], delete)
        self.assertLess(delete, finds[1])
        media_saves = [(j, params(a)["WFFileDestinationPath"]["Value"]["string"])
                       for j, a in enumerate(self.acts) if ident(a) == "documentpicker.save"
                       and params(a)["WFFileDestinationPath"]["Value"]["string"].startswith("media/")]
        self.assertEqual([p for _, p in media_saves], ["media/" + OBJ, "media/" + OBJ + ".manifest.txt"])
        self.assertTrue(all(j > finds[1] for j, _ in media_saves))

    def test_writes_only_media_and_deleted_receipts(self):
        for a in self.acts:
            if ident(a) == "documentpicker.save":
                path = params(a)["WFFileDestinationPath"]["Value"]["string"]
                self.assertTrue(path.startswith("media/") or path.startswith("_status/deleted/"), path)

    def test_numeric_conditions_compare_numbers(self):
        for a in self.acts:
            p = params(a)
            if ident(a) == "conditional" and p["WFControlFlowMode"] == 0 and "WFNumberValue" in p:
                aggs = p["WFInput"]["Variable"]["Value"].get("Aggrandizements", [])
                self.assertIn("WFNumberContentItem", [x.get("CoercionItemClass") for x in aggs])

    def test_summary_count_check_is_text_not_equal_zero(self):
        p = next(params(a) for a in self.acts if ident(a) == "conditional"
                 and cond_var(params(a)) == "消せる数")
        self.assertEqual((p["WFCondition"], cond_text(p)), (5, "0"))

    def test_keys_with_slash_stop(self):
        self.assertTrue(any(ident(a) == "conditional" and params(a).get("WFCondition") == 99
                            and cond_text(params(a)) == "/" for a in self.acts))

    def test_lists_are_compared_as_text(self):
        for name in ("一覧", "送り直し"):
            (s,) = [a for a in self.acts if ident(a) == "setvariable"
                    and params(a)["WFVariableName"] == name]
            src = params(s)["WFInput"]["Value"]["OutputUUID"]
            producer = next(a for a in self.acts if params(a)["UUID"] == src)
            self.assertEqual(ident(producer), "detect.text")


if __name__ == "__main__":
    unittest.main()
