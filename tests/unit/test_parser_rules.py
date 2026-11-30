"""Plugin-owned parsing rule system tests — the design contract's §2-§6.

Covers: the fused single evaluation (match + extract in one pass),
all-matches aggregation in declaration order, rule-level exclusivity
(stop/continue), stable identity, the ParserContext, RuleBasedParser's
backend contract, and the bridge through the ParserManager registry.
The Mudae-style trio (claim / roll / cooldown) models the contract's
own worked example.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from typing import Any

from libzentsuite.adapters.model import DiscordEmbed, DiscordMessage
from libzentsuite.parsers import (
    ParseResult,
    ParserContext,
    ParserManager,
    Rule,
    RuleBasedParser,
    RuleMatch,
    evaluate_rules,
)


def game_message(
    content: str = "",
    *,
    embed_title: str = "",
    embed_description: str = "",
) -> DiscordMessage:
    """A rich DTO shaped like a game bot's message (content and/or embed)."""
    embeds: tuple[DiscordEmbed, ...] = ()
    if embed_title or embed_description:
        embeds = (DiscordEmbed(title=embed_title, description=embed_description),)
    return DiscordMessage(
        id=9001,
        channel_id=500,
        author_id=999999,
        content=content,
        embeds=embeds,
    )


class _KeywordRule(Rule):
    """A counting rule: records every evaluation (the fusion proof)."""

    def __init__(
        self, rule_id: str, event: str, keyword: str, *, exclusive: bool = False
    ) -> None:
        self.rule_id = rule_id
        self.exclusive = exclusive
        self._event = event
        self._keyword = keyword
        self.evaluations = 0

    def evaluate(
        self, payload: DiscordMessage, context: ParserContext
    ) -> RuleMatch | None:
        self.evaluations += 1
        if self._keyword not in (payload.content or ""):
            return None
        return self.match(self._event, keyword=self._keyword)


class _ContextCaptureRule(Rule):
    """Captures the context it was evaluated with."""

    rule_id = "context-capture"
    seen: ParserContext | None = None

    def evaluate(
        self, payload: DiscordMessage, context: ParserContext
    ) -> RuleMatch | None:
        _ContextCaptureRule.seen = context
        return None


class _ClaimRule(Rule):
    """Recognizes a successful character claim (embed-shaped)."""

    rule_id = "character-claim"
    exclusive = True  # a claim absorbs the whole message

    def evaluate(
        self, payload: DiscordMessage, context: ParserContext
    ) -> RuleMatch | None:
        for embed in payload.embeds:
            if embed.title == "Character":
                return self.match("character_claimed", rarity=embed.description or "")
        return None


class _RollRule(Rule):
    """Recognizes a roll response (content-shaped)."""

    rule_id = "roll-result"

    def evaluate(
        self, payload: DiscordMessage, context: ParserContext
    ) -> RuleMatch | None:
        if "**CHARACTER(S)**" in (payload.content or ""):
            return self.match("roll_result", page_count=1)
        return None


class _CooldownRule(Rule):
    """Recognizes a cooldown notification (content-shaped)."""

    rule_id = "cooldown"

    def evaluate(
        self, payload: DiscordMessage, context: ParserContext
    ) -> RuleMatch | None:
        if "cooldown" in (payload.content or "").lower():
            return self.match("cooldown_notice")
        return None


class _MudaeParser(RuleBasedParser):
    """The parser unit the manager registers — rules stay inside."""

    parser_id = "mudae"
    rules = (_ClaimRule(), _RollRule(), _CooldownRule())


class FusionTests(unittest.TestCase):
    """§2: matching and extraction happen in ONE evaluation."""

    def test_each_rule_evaluates_exactly_once_per_parse(self) -> None:
        rules = [
            _KeywordRule("claim", "character_claimed", "claimed"),
            _KeywordRule("roll", "roll_result", "rolled"),
            _KeywordRule("cooldown", "cooldown", "cooldown"),
        ]
        matches = evaluate_rules(
            rules, game_message("claimed and rolled"), ParserContext(parser="mudae")
        )
        self.assertEqual([r.evaluations for r in rules], [1, 1, 1])
        self.assertEqual([m.event for m in matches], ["character_claimed", "roll_result"])

    def test_match_carries_identity_event_and_data(self) -> None:
        rule = _KeywordRule("claim", "character_claimed", "claimed")
        match = rule.evaluate(game_message("claimed!"), ParserContext(parser="mudae"))
        assert match is not None
        self.assertEqual(
            (match.rule_id, match.event, dict(match.data)),
            ("claim", "character_claimed", {"keyword": "claimed"}),
        )


class AggregationTests(unittest.TestCase):
    """§3: all-matches by default, exclusivity as the explicit stop."""

    def test_all_matches_collected_in_declaration_order(self) -> None:
        rules = [
            _KeywordRule("a", "event_a", "hit"),
            _KeywordRule("b", "event_b", "hit"),
            _KeywordRule("c", "event_c", "hit"),
        ]
        matches = evaluate_rules(rules, game_message("hit"), ParserContext())
        self.assertEqual([m.rule_id for m in matches], ["a", "b", "c"])

    def test_exclusive_match_stops_the_walk(self) -> None:
        later = _KeywordRule("later", "event_later", "hit")
        rules = [
            _KeywordRule("first", "event_first", "hit", exclusive=True),
            later,
        ]
        matches = evaluate_rules(rules, game_message("hit"), ParserContext())
        self.assertEqual([m.rule_id for m in matches], ["first"])
        self.assertEqual(later.evaluations, 0)  # never evaluated

    def test_exclusive_non_match_walks_on(self) -> None:
        later = _KeywordRule("later", "event_later", "hit")
        rules = [
            _KeywordRule("picky", "event_picky", "absent", exclusive=True),
            later,
        ]
        matches = evaluate_rules(rules, game_message("hit"), ParserContext())
        self.assertEqual([m.rule_id for m in matches], ["later"])

    def test_no_match_is_empty_not_a_guess(self) -> None:
        rules = [_KeywordRule("a", "event_a", "claim")]
        matches = evaluate_rules(rules, game_message("small talk"), ParserContext())
        self.assertEqual(matches, ())

    def test_rule_without_identity_is_rejected(self) -> None:
        anonymous = _KeywordRule("", "event", "hit")
        with self.assertRaises(ValueError) as ctx:
            evaluate_rules([anonymous], game_message("hit"), ParserContext())
        self.assertIn("rule_id", str(ctx.exception))


class DuckTypeTests(unittest.TestCase):
    """§6 final point: rules are lightweight — the base class is optional."""

    def test_duck_typed_rule_without_the_base_class(self) -> None:
        class Bare:
            rule_id = "bare"
            exclusive = False

            def evaluate(
                self, payload: DiscordMessage, context: ParserContext
            ) -> RuleMatch | None:
                if "claim" not in payload.content:
                    return None
                return RuleMatch(rule_id=self.rule_id, event="claimed", data={})

        matches = evaluate_rules([Bare()], game_message("claim!"), ParserContext())
        self.assertEqual([m.event for m in matches], ["claimed"])


class ContextTests(unittest.TestCase):
    """§6.4: rules see the payload and the parser context."""

    def test_context_carries_parser_and_account(self) -> None:
        capture = _ContextCaptureRule()
        evaluate_rules(
            [capture],
            game_message("hi"),
            ParserContext(parser="mudae", account_username="alpha"),
        )
        seen = _ContextCaptureRule.seen
        assert seen is not None
        self.assertEqual((seen.parser, seen.account_username), ("mudae", "alpha"))


class MudaeTrioTests(unittest.TestCase):
    """The contract's worked example: claim / roll / cooldown rules."""

    def test_claim_message_yields_the_claim_event(self) -> None:
        result = _MudaeParser().parse(
            game_message(embed_title="Character", embed_description="Rarity: S")
        )
        first = result.first
        assert first is not None
        self.assertEqual(first.event, "character_claimed")
        self.assertEqual(dict(first.data), {"rarity": "Rarity: S"})

    def test_roll_and_cooldown_coexist(self) -> None:
        message = game_message("**CHARACTER(S)** rolled - cooldown 3s")
        result = _MudaeParser().parse(message)
        self.assertEqual(
            [m.event for m in result.matches], ["roll_result", "cooldown_notice"]
        )

    def test_foreign_message_matches_nothing(self) -> None:
        result = _MudaeParser().parse(game_message("just chatting"))
        self.assertEqual(result.matches, ())
        self.assertIsNone(result.first)


class ManagerBridgeTests(unittest.TestCase):
    """§1/§6.8: the manager dispatches; it never sees the rules."""

    def test_rule_based_parser_registers_and_dispatches(self) -> None:
        class _Parser(RuleBasedParser):
            parser_id = "demo"
            rules = (_KeywordRule("a", "event_a", "claim"),)

        manager = ParserManager()
        try:
            manager.register_parser(
                "demo",
                _Parser,
                description="the demo parser",
                families=("event_a",),
            )
            event = SimpleNamespace(message=game_message("claim!"))
            result = manager.parse_event(event, parser="demo")
            self.assertIsInstance(result, ParseResult)
            first = result.first
            assert first is not None
            self.assertEqual(first.event, "event_a")
            self.assertEqual(result.parser, "demo")
        finally:
            manager.reset()

    def test_parse_is_sync_and_pure_from_any_handler(self) -> None:
        """The whole flow runs on a plain sync test path — no awaits, no
        client access anywhere in the rule system."""
        result = RuleBasedParser().parse(game_message("claim"))
        self.assertEqual(result.matches, ())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
