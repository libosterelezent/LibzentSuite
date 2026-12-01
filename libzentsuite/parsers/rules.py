"""Plugin-owned parsing rules — the shared vocabulary of the contract.

The design contract (docs/plans/parser-manager-design-contract.md) puts
RULES inside each plugin parser and keeps :class:`~parsers.manager.
ParserManager` a rule-unaware registry. This module is the language both
sides speak:

* :class:`Rule` — the lightweight base: a stable identity plus ONE fused
  match-and-extract evaluation (never two passes over the payload);
* :class:`RuleMatch` / :class:`ParseResult` — the structured outcomes:
  a match carries the recognized event and its extracted data, the
  parser aggregates matches into one result;
* :func:`evaluate_rules` — the evaluation walk: ALL matches by default,
  a rule-level ``exclusive`` flag for exclusive recognition (the
  contract's explicit stop/continue policy);
* :class:`RuleBasedParser` — the recommended backend shape: subclasses
  declare their rules, ``parse`` implements the ParserManager backend
  contract for free.

Purity (mirroring the plugin contract, core/plugin_base.py): a rule
recognizes; it never sends, cools down, or executes a task. The plugin
handler decides what a match MEANS; the task runtime does the work.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from libzentsuite.adapters.model import DiscordMessage

__all__ = [
    "ParseResult",
    "ParserContext",
    "Rule",
    "RuleBasedParser",
    "RuleMatch",
    "evaluate_rules",
]


@dataclass(frozen=True)
class ParserContext:
    """Ambient parsing context — what rules may read beyond the payload.

    Attributes:
        parser: the parser's registered name (self-declared; register
            the backend under the same name).
        account_username: the account whose session produced the
            message, when known (None for account-agnostic callers).
    """

    parser: str = ""
    account_username: str | None = None


@dataclass(frozen=True)
class RuleMatch:
    """One recognized event: the matching rule, the event, the data.

    Match and extraction happen in ONE rule evaluation — a match is
    never re-derived from the payload (the contract's fused
    ``evaluate`` refinement).

    Attributes:
        rule_id: the rule that matched (its stable identity).
        event: the recognized event type — the parser's own vocabulary
            (``"character_claimed"``, ``"cooldown"``...).
        data: the extracted data, plain mapping (the rule's own keys).
    """

    rule_id: str
    event: str
    data: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ParseResult:
    """A parser's aggregate output: every match it recognized.

    ``matches`` is empty when nothing matched — a parser never guesses
    on foreign messages. ``first`` is the single-match ergonomic
    (None when nothing matched).
    """

    parser: str
    matches: tuple[RuleMatch, ...] = ()

    @property
    def first(self) -> RuleMatch | None:
        """The first match (None when nothing matched)."""
        return self.matches[0] if self.matches else None


class Rule:
    """Base class for plugin parsing rules — lightweight, never managed.

    Subclasses set ``rule_id`` and implement :meth:`evaluate`; the
    optional ``exclusive`` flag stops the rule walk on a match. Rules
    are plain objects owned by the parser: the framework does not
    register, enable, configure, or lifecycle them (the parser is the
    unit of registration; the rule is the unit of interpretation).
    """

    #: stable identity, unique within its parser (required by the walk)
    rule_id: str = ""
    #: True = a match stops evaluation of the remaining rules
    exclusive: bool = False

    def evaluate(self, payload: DiscordMessage, context: ParserContext) -> RuleMatch | None:
        """Recognize and extract in one pass; None = not a match."""
        raise NotImplementedError

    def match(self, event: str, **data: Any) -> RuleMatch:
        """Build this rule's match — the identity rides along."""
        return RuleMatch(rule_id=self.rule_id, event=event, data=data)


def evaluate_rules(
    rules: Iterable[Any], payload: DiscordMessage, context: ParserContext
) -> tuple[RuleMatch, ...]:
    """Walk rules in declaration order and collect EVERY match.

    All-matches is the general capability (one message may carry
    several events); a matching rule with ``exclusive`` stops the walk.
    First-match and priority strategies are degenerate cases of this
    walk — mark the one rule exclusive, or pre-sort ``rules`` — because
    the parser owns evaluation order and match aggregation.
    """
    matches: list[RuleMatch] = []
    for index, rule in enumerate(rules):
        rule_id = str(getattr(rule, "rule_id", "") or "")
        if not rule_id:
            raise ValueError(
                f"rule at position {index} has no rule_id (a rule needs a stable identity)"
            )
        found = rule.evaluate(payload, context)
        if found is None:
            continue
        matches.append(found)
        if getattr(rule, "exclusive", False):
            break
    return tuple(matches)


class RuleBasedParser:
    """The recommended parser backend: rules in, ParseResult out.

    Subclasses declare ``parser_id`` and ``rules`` (declaration order
    is evaluation order); ``parse`` then implements the ParserManager
    backend contract — :meth:`ParserManager.parse` dispatches into it.
    Register the factory under the SAME name as ``parser_id`` so
    results carry the name plugins asked for.
    """

    parser_id: str = ""
    rules: tuple[Any, ...] = ()

    def parse(self, message: DiscordMessage, *, account_username: str | None = None) -> ParseResult:
        """One message -> this parser's aggregate result (all matches)."""
        context = ParserContext(parser=self.parser_id, account_username=account_username)
        return ParseResult(
            parser=self.parser_id,
            matches=evaluate_rules(self.rules, message, context),
        )
