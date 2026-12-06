Parser Manager design contract

> **Status: implemented 2026-11-30.** The plugin-owned rule system
> lives in ``libzentsuite/parsers/rules.py`` (``Rule`` / ``RuleMatch`` /
> ``ParseResult`` / ``ParserContext`` / ``evaluate_rules`` /
> ``RuleBasedParser`` — all-matches with rule-level exclusivity, the
> fused single-pass evaluate); ``ParserManager`` remains the
> rule-unaware registry from §1. Tests:
> ``tests/unit/test_parser_rules.py`` (the §2-§6 contract points plus
> the Mudae-style trio from §1).

## **1. Parser vs. parsing rules**

- **Parser:** The plugin-owned component responsible for interpreting an incoming Discord object.
- **Parsing Rule:** An individual recognition condition that determines whether the input represents an event the plugin understands.
- **ParserManager:** Middleware that manages parser registration and dispatch. It does not evaluate plugin rules.

For example, a Mudae plugin might have:

**MudaeParser**

Plugin-owned parser implementation

**Rule: Character claimed**

Message / Embed

Recognizes a successful character claim.

**Rule: Roll result**

Message / Embed

Recognizes a roll response.

**Rule: Cooldown notification**

Message / Embed

Recognizes cooldown-related responses.

**Structured ParseResult**

Matched rule → event type + extracted data

The same architecture works for another plugin with entirely different rules.

## **2. How a parsing rule should work**

I recommend that each rule have a consistent contract.

Conceptually:

```
class ParsingRule(Protocol):    rule_id: str    def matches(        self,        payload: discord.Message | discord.Embed,        context: ParserContext,    ) -> bool:        ...    def extract(        self,        payload: discord.Message | discord.Embed,        context: ParserContext,    ) -> Mapping[str, Any]:        ...
```

However, there is an important refinement: matching and extraction should ideally happen in one evaluation operation.

Otherwise, the parser might evaluate the same message twice or get inconsistent results if the input changes.

I'd prefer:

```
class ParsingRule(Protocol):    rule_id: str    def evaluate(        self,        payload: discord.Message | discord.Embed,        context: ParserContext,    ) -> RuleMatch | None:        ...
```

A `RuleMatch` contains the recognized event and extracted data. Returning `None` means no match.

## **3. Rule evaluation flow**

```
Discord Message / Embed
          |
          v
     ParserManager
          |
          v
      PluginParser
          |
          v
    Rule evaluation
          |
     +----+----+
     |         |
   Match     No match
     |         |
     v         v
 RuleMatch    Next rule
     |
     v
   ParseResult
     |
     v
 Plugin handler
```

The parser owns the evaluation order and determines whether to stop after the first match or collect multiple matches.

This introduces an important configuration decision:

| Strategy       | Behavior                                                                       |
| -------------- | ------------------------------------------------------------------------------ |
| First-match    | Stop after the first matching rule                                             |
| All-matches    | Evaluate every rule and return all matches                                     |
| Priority-based | Evaluate according to declared priority, with an explicit stop/continue policy |

**My recommendation:** support all-matches as the general capability, with an explicit rule-level stop/continue option when a plugin needs exclusive matching.

This avoids assuming that every Discord message represents exactly one event.

## **4. Rules should be plugin-owned**

I would not put parsing rules in a global Core registry.

Instead, a plugin should organize them internally:

```
plugins/
  some_plugin/
	parser/
      __init__.py
      parser.py
      rules/
        __init__.py
        rule-a.py
        rule-b.py
        rule-c.py
        rule-d.py
```

The exact file organization is up to the plugin. The important contract is that ParserManager sees a parser, not its internal rule collection.

This gives plugins freedom to use:

- Regex-based matching.
- Embed field inspection.
- Author and bot identity checks.
- Message content patterns.
- Component and attachment inspection.
- Compound conditions.
- Custom extraction logic.

The core doesn't need to know which technique a plugin uses.

## **5. A further distinction: rules vs. reactions**

Keep these separate:

| Layer          | Example                                               |
| -------------- | ----------------------------------------------------- |
| Rule           | Recognizes a successful character claim               |
| Parser         | Produces `character_claimed` with extracted data      |
| Plugin handler | Decides whether the claim should trigger an operation |
| Task Runtime   | Executes scheduled work if the plugin requests it     |

A parsing rule should never send a message, update a cooldown, or execute a task.

## **6. Architecture change I recommend**

Add a dedicated section to the design contract:

**Plugin-Owned Parsing Rule System**

Its contract should establish:

1. Each plugin parser can own multiple independent rules.
2. Rules are registered and managed within the plugin, not globally by ParserManager.
3. Each rule has a stable identity and a common evaluation contract.
4. Rules can inspect the original Discord object and parser context.
5. Rule evaluation returns structured matches or no match.
6. The parser controls evaluation order and match aggregation.
7. Parsing rules cannot directly trigger plugin actions.
8. ParserManager remains unaware of rule definitions and implementation details.

**One final architectural point:** I would avoid making every parsing rule a separately managed runtime object unless you genuinely need independent enablement, configuration, or lifecycle. Rules can simply be methods or lightweight objects owned by the plugin parser. The parser is the unit of registration with Core; rules are the unit of interpretation inside the plugin.

That distinction keeps the subsystem extensible without turning a relatively simple parser into an unnecessarily complicated rule-engine framework.
