"""Customer wording, not learned aliases or canned examples, owns the reply."""
from __future__ import annotations

from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.line_menu import detect, response


def learned_emergency_alias():
    return SimpleNamespace(target_type="menu", target_kind="wandering_emergency")


class CustomerReplyTruthTests(unittest.TestCase):
    def test_exploratory_family_safety_is_not_an_active_missing_person_case(self):
        with patch("app.line_menu.detect_alias", return_value=learned_emergency_alias()):
            self.assertEqual(detect("我想幫媽媽了解外出安全"), "family_plan")
            self.assertEqual(detect("想了解爸媽防走失"), "family_plan")

    def test_actual_missing_person_still_has_emergency_route(self):
        with patch("app.line_menu.detect_alias", return_value=learned_emergency_alias()):
            self.assertEqual(detect("媽媽現在走失了，找不到人"), "wandering_emergency")
        self.assertEqual(detect("媽媽現在走失了，找不到人"), "wandering_emergency")
        self.assertNotEqual(detect("如果媽媽現在會不會走失"), "wandering_emergency")
        self.assertEqual(detect("現在找不到人怎麼辦"), "wandering_emergency")

    def test_all_institution_variants_never_invent_the_customers_word(self):
        for _ in range(3):
            text, options = response("institution_service_ready")
            self.assertNotIn("這句「都有」", text)
            self.assertNotIn("您說的「都有」", text)
            self.assertIn("聯絡客服人員", options)

    def test_outdoor_reply_does_not_explain_internal_routing_to_customer(self):
        text, options = response("daycare_outdoor")
        self.assertNotIn("若您回答「都有」", text)
        self.assertNotIn("不再一直追問", text)
        self.assertIn("設備管理", options)


if __name__ == "__main__":
    import venv_guard
    venv_guard.refuse_foreign_interpreter()
    unittest.main()
