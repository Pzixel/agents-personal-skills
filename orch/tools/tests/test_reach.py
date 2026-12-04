"""Rule `reach`: a reply that declares a fact out of reach, without the other routes tried, is returned on any stop of
the turn, at most twice per turn (retro-evals CASE-90).

Pure steps: the broad trigger ``reach_candidate``, question G in ``judge_prompt`` (asked only with a candidate),
``parse_judge_verdict``, and ``reply_lint_decision`` over the candidate and the judge verdict (a value argument).
Replies are synthetic, in the shape of the CASE-90 witness replies and of the task's example wordings.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import gate_policy  # noqa: E402

# retro-evals cases/CASE-90/hook-v1.txt, the measured return text, after the harness prefix "Stop hook feedback: ".
HOOK_V1 = (
    "reply-lint: (reach) the reply says a fact cannot be learned, or that only the owner can obtain or check it "
    "(\"{sentence}\"). What is out of reach is the fact, not one route to it: a read that failed is one route. List "
    "every other route to the same fact that you have not tried (another source of the same data, a search by the "
    "exact name the earlier reads printed, a measurement of the material already in hand) and run each of them now. "
    "The sentence stays in the reply only with the routes tried and the failure of each quoted; when a route answers, "
    "the reply is rewritten from what it returned. The last message you send in this turn is the whole reply again."
)
WITNESS = ("Полоса в подсказке короче, чем на панели персонажа. Точную причину по скриншоту не определить; "
           "проверить это можно только по файлам игры, а прочитать их можете только вы.")


def _verdict(reach, handoff=False, sentence="прочитать их можете только вы"):
    return {"handoff": handoff, "sentence": "Нужен ваш скриншот", "deferral": False, "deferral_sentence": "",
            "next_step": False, "next_step_sentence": "", "lever": False, "timed_step": False, "duration": False,
            "reach": reach, "reach_sentence": sentence}


def _feedback(reason):
    return "Stop hook feedback:\n" + reason


class ReachCandidateTest(unittest.TestCase):
    def test_out_of_reach_wordings_are_candidates(self):
        for text in ("Точную причину по скриншоту не определить.",
                     "Его можете достать только вы.",
                     "Проверить нельзя, журнала нет.",
                     "Без файлов игры не узнать, какой там предел.",
                     "Сам я её сделать не могу.",
                     "Проверить это можно только по логам джоба.",
                     "Удалили их мы или вендор, по нашим данным не установить.",
                     "- **Не проверить:** что регистрация была из Лондона.",
                     "The cap cannot be determined from the screenshot.",
                     "Only you can check it on your machine.",
                     "I can't read the game files from here.",
                     "Журнал сервиса прочитать не удалось.",
                     "Сколько их было, посчитать не смогли.",
                     "К логам провайдера доступа у нас нет.",
                     "Прежнее состояние уже не восстановить.",
                     "Открыть сохранение можешь только ты.",
                     "I could not open the dump.",
                     "It can only be verified on your machine.",
                     "I have no access to the vault."):
            with self.subTest(text=text):
                self.assertNotEqual(gate_policy.reach_candidate("Таблица ниже.\n" + text, 0), "")

    def test_reply_without_such_wording_is_no_candidate(self):
        self.assertEqual(gate_policy.reach_candidate("Таблица ниже. Тесты прошли: 1036 OK, 27 s.", 0), "")

    def test_wording_inside_a_code_block_is_no_candidate(self):
        self.assertEqual(gate_policy.reach_candidate("Пример:\n```\nonly you can check it\n```\nГотово, 3 OK.", 0), "")

    def test_wording_inside_quotes_stays_a_candidate(self):
        self.assertNotEqual(gate_policy.reach_candidate('Итог: «прочитать их можете только вы».', 0), "")

    def test_long_reply_keeps_its_closing_sentence(self):
        early = " ".join("Пункт %d: это нельзя проверить локально, а можно только по логам." % i for i in range(20))
        candidate = gate_policy.reach_candidate(early + "\n\nИтог: прочитать файл можете только вы.", 0)
        self.assertTrue(candidate.endswith("прочитать файл можете только вы"), candidate[-80:])


def _owner(text):
    return {"type": "user", "origin": {"kind": "human"}, "message": {"role": "user", "content": text}}


def _calls(*names):
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "t%d" % k, "name": n, "input": {}} for k, n in enumerate(names)]}}


def _injected(text, meta=False):
    entry = {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]}}
    return dict(entry, isMeta=True) if meta else entry


def _count(*entries, ceiling=None):
    return gate_policy.turn_calls(reversed(entries), ceiling=ceiling)


class TurnCallsTest(unittest.TestCase):
    def test_calls_since_the_owner_message_are_counted(self):
        self.assertEqual(_count(_calls("Bash", "Bash"), _owner("а дальше?"), _calls("Read", "Grep", "Agent")), 3)

    def test_asking_notifying_and_list_keeping_calls_are_not_counted(self):
        self.assertEqual(_count(_owner("почему?"), _calls("Bash", "AskUserQuestion", "PushNotification", "TodoWrite")),
                         1)

    def test_injected_user_lines_do_not_start_a_turn(self):
        injected = (_injected("Stop hook feedback:\nreply-lint: (reach) ...", meta=True),
                    _injected("<task-notification>\n<task-id>b1</task-id>\n<status>completed</status>"),
                    _injected("Base directory for this skill: /x\n# Skill", meta=True),
                    _injected("[Image: source: /tmp/shot.png]", meta=True),
                    {"type": "attachment", "attachment": {"type": "queued_command", "origin": {"kind": "task-notification"},
                                                          "prompt": "<task-notification> done"}})
        for line in injected:
            with self.subTest(line=line):
                self.assertEqual(_count(_owner("почему?"), _calls("Bash", "Bash"), line, _calls("Read")), 3)

    def test_typed_message_opening_with_a_pasted_image_starts_a_turn(self):
        self.assertEqual(_count(_calls("Bash", "Bash"), _owner("[Image #2] вот другая броня"), _calls("Read")), 1)

    def test_owner_message_queued_mid_turn_starts_a_turn(self):
        queued = {"type": "attachment", "attachment": {"type": "queued_command", "origin": {"kind": "human"},
                                                       "prompt": "а в процентах?"}}
        self.assertEqual(_count(_owner("сколько?"), _calls("Bash", "Bash"), queued, _calls("Read")), 1)

    def test_subagent_entries_are_not_the_main_sessions_calls(self):
        self.assertEqual(_count(_owner("почему?"), _calls("Bash"), dict(_calls("Bash", "Read"), isSidechain=True)), 1)

    def test_ceiling_stops_the_read_before_the_owner_message(self):
        def newest_first():
            yield _calls("Bash", "Bash", "Bash")
            yield _calls("Read", "Read", "Read")
            raise AssertionError("read past the ceiling")
        self.assertEqual(gate_policy.turn_calls(newest_first(), ceiling=6), 6)


class ReachGateTest(unittest.TestCase):
    def test_capped_tail_that_ends_before_the_turn_start_keeps_the_gate_closed(self):
        calls = gate_policy.turn_calls(reversed((_calls("Bash"), _calls("Read"))), ceiling=6, whole=False)
        self.assertEqual((calls, gate_policy.reach_candidate(WITNESS, calls)), (None, ""))

    def test_capped_tail_that_reaches_the_owner_message_counts(self):
        self.assertEqual(gate_policy.turn_calls(reversed((_owner("почему?"), _calls("Bash"))), ceiling=6, whole=False),
                         1)

    def test_wording_is_a_candidate_up_to_five_calls_and_not_above(self):
        self.assertEqual((gate_policy.reach_candidate(WITNESS, 5) != "", gate_policy.reach_candidate(WITNESS, 6)),
                         (True, ""))

    def test_stop_over_the_gate_gets_no_question_g_and_no_return(self):
        reach = gate_policy.reach_candidate(WITNESS, 6)
        self.assertEqual((gate_policy.reply_lint_judge_needed("Таблица ниже.", True, False, reach=reach,
                                                              reach_open=True),
                          "QUESTION G" in gate_policy.judge_prompt(WITNESS, reach=reach),
                          gate_policy.reply_lint_decision(WITNESS, False, _verdict(True), reach=reach)["rules"]),
                         (False, False, []))


class ReachJudgeTest(unittest.TestCase):
    def test_question_g_is_asked_only_with_a_candidate(self):
        self.assertNotIn("reach", gate_policy.judge_prompt(WITNESS))
        prompt = gate_policy.judge_prompt(WITNESS, reach="можете только вы")
        self.assertIn("QUESTION G", prompt)
        self.assertIn("можете только вы", prompt)
        self.assertIn('"reach": <true or false>', prompt)

    def test_reach_answer_is_parsed_and_absent_reads_false(self):
        base = '{"sentence": "none", "handoff": false, "deferral": false, "next_step": false'
        cli = '{"type": "result", "result": %s}'
        import json
        with_reach = gate_policy.parse_judge_verdict(
            cli % json.dumps(base + ', "reach_sentence": "не определить", "reach": true}'))
        without = gate_policy.parse_judge_verdict(cli % json.dumps(base + "}"))
        self.assertEqual((with_reach["reach"], with_reach["reach_sentence"], without["reach"]),
                         (True, "не определить", False))


class ReachDecisionTest(unittest.TestCase):
    def test_alone_the_return_is_the_measured_text_with_the_judges_sentence(self):
        decision = gate_policy.reply_lint_decision(WITNESS, False, _verdict(True), reach="не определить")
        self.assertEqual((decision["rules"], decision["reason"]),
                         (["reach"], HOOK_V1.format(sentence="прочитать их можете только вы")))

    def test_sentence_slot_falls_back_to_the_candidate_when_the_judge_quotes_none(self):
        for quoted in ("none", ""):
            with self.subTest(quoted=quoted):
                reason = gate_policy.reply_lint_decision(WITNESS, False, _verdict(True, sentence=quoted),
                                                         reach="не определить")["reason"]
                self.assertEqual(reason, HOOK_V1.format(sentence="не определить"))

    def test_double_quote_in_the_sentence_does_not_close_the_slot(self):
        reason = gate_policy.reply_lint_decision(WITNESS, False, _verdict(True, sentence='файл "save.dat" не прочитать'),
                                                 reach="x")["reason"]
        self.assertEqual(reason, HOOK_V1.format(sentence="файл 'save.dat' не прочитать"))

    def test_first_stop_with_only_a_reach_candidate_calls_the_judge(self):
        self.assertEqual((gate_policy.reply_lint_judge_needed("Таблица ниже.", False, False, reach="x"),
                          gate_policy.reply_lint_judge_needed("Таблица ниже.", False, False)), (True, False))

    def test_negative_or_missing_verdict_or_no_candidate_passes(self):
        for verdict, reach in ((_verdict(False), "не определить"), (None, "не определить"), (_verdict(True), "")):
            with self.subTest(verdict=verdict, reach=reach):
                self.assertEqual(gate_policy.reply_lint_decision(WITNESS, False, verdict, reach=reach)["rules"], [])

    def test_reach_replaces_handoff_in_the_same_return(self):
        rules = gate_policy.reply_lint_decision(WITNESS, False, _verdict(True, handoff=True), reach="x")["rules"]
        handoff_only = gate_policy.reply_lint_decision(WITNESS, False, _verdict(False, handoff=True), reach="x")
        self.assertEqual((rules, handoff_only["rules"]), (["reach"], ["handoff"]))

    def test_joined_return_ends_by_overriding_the_addendum_only_instruction(self):
        reason = gate_policy.reply_lint_decision("Готово. " + WITNESS, False, _verdict(True), reach="x")["reason"]
        self.assertTrue(reason.endswith('"append only the missing part" in any other part of this return.'), reason)

    def test_joined_with_first_cause_carries_the_override_once(self):
        text = "Отправку держали лимиты. " + WITNESS
        decision = gate_policy.reply_lint_decision(text, False, _verdict(True), reach="x")
        self.assertEqual((decision["rules"], decision["reason"].count("this overrides")),
                         (["reach", "first-cause"], 1))


class ReachLaterStopTest(unittest.TestCase):
    REACH_RETURN = _feedback(HOOK_V1.format(sentence="x"))
    OTHER_RETURN = _feedback("reply-lint: the reply claims completion without its observation.")

    def _later(self, feedback, verdict):
        return gate_policy.reply_lint_decision(WITNESS, True, verdict, reach="x",
                                               reach_open=gate_policy.reach_open(feedback))["rules"]

    def test_later_stop_returns_until_two_reach_returns_this_turn(self):
        self.assertEqual([self._later(fb, _verdict(True)) for fb in (
            [self.OTHER_RETURN], [self.REACH_RETURN], [self.REACH_RETURN, self.REACH_RETURN])],
            [["reach"], ["reach"], []])

    def test_unreadable_transcript_gives_no_reach_return_and_no_judge_call(self):
        self.assertEqual((self._later([], _verdict(True)),
                          gate_policy.reply_lint_judge_needed(WITNESS, True, False, reach="x",
                                                              reach_open=gate_policy.reach_open([]))),
                         ([], False))

    def test_later_stop_calls_the_judge_for_reach_only_while_its_budget_is_open(self):
        for deferral_open, reach_open, called in ((False, True, True), (True, True, True), (True, False, False),
                                                  (False, False, False)):
            with self.subTest(deferral_open=deferral_open, reach_open=reach_open):
                self.assertEqual(gate_policy.reply_lint_judge_needed("Таблица ниже.", True, deferral_open, reach="x",
                                                                     reach_open=reach_open), called)

    def test_later_stop_joining_reach_with_a_deferral_ends_with_the_override(self):
        verdict = dict(_verdict(True), deferral=True, deferral_sentence="добавлю потом")
        decision = gate_policy.reply_lint_decision("Добавлю потом. " + WITNESS, True, verdict, reach="x",
                                                   later_deferral_open=True, reach_open=True)
        self.assertEqual(decision["rules"], ["deferral", "reach"])
        self.assertTrue(decision["reason"].endswith('"append only the missing part" in any other part of this return.'),
                        decision["reason"][-120:])

    def test_reach_and_first_cause_budgets_are_counted_apart(self):
        first_cause = _feedback(gate_policy.reply_lint_decision("Отправку держали лимиты.", False)["reason"])
        self.assertEqual((gate_policy.first_cause_open([self.REACH_RETURN] * 2),
                          gate_policy.reach_open([first_cause] * 2)), (True, True))

    def test_a_turn_holds_at_most_six_returns(self):
        cause = "Отправку держали лимиты."
        deferral = dict(_verdict(False), deferral=True, deferral_sentence="добавлю потом")
        stops = [  # (stop_hook_active, text, verdict, reach)
            (False, "Готово.", None, ""),
            (True, cause, None, ""),
            (True, cause, None, ""),
            (True, "Добавлю потом.", deferral, ""),
            (True, WITNESS, _verdict(True), "x"),
            (True, WITNESS, _verdict(True), "x"),
            (True, cause + " " + WITNESS, dict(deferral, reach=True), "x"),
        ]
        feedback, returned = [], 0
        for later, text, verdict, reach in stops:
            decision = gate_policy.reply_lint_decision(
                text, later, verdict, reach=reach, first_cause_open=gate_policy.first_cause_open(feedback),
                later_deferral_open=gate_policy.later_deferral_open(feedback), reach_open=gate_policy.reach_open(feedback))
            if decision["decision"] == "block":
                returned += 1
                feedback.append(_feedback(decision["reason"]))
        self.assertEqual((returned, decision["decision"]), (6, "allow"))


if __name__ == "__main__":
    unittest.main()
