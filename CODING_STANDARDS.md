# Coding standards

What a review checks a diff against. `scripts/check` already enforces lint, format, types, one-line template comments and runtime imports, so a review skips those.

## Sources

- **`CONTEXT.md`**: code, docstrings, test names and UI copy use its terms, capitalised as it writes them, and none of its _Avoid_ terms.
- **`DESIGN.md` › Do's and Don'ts** and **`docs/design/<surface>.md`** for each surface the diff touches. `docs/agents/design-docs.md` says how to read them by section.
- **`docs/adr/`**: an ADR the diff contradicts is a finding.

## Rules

Each is a judgement call: report it with the hunk and the reason.

- **Spec in step:** a change to how a surface looks or behaves updates its `docs/design/<surface>.md` in the same diff, and the spec describes what was built.
- **One home for shared logic:** when the diff adds logic that already exists elsewhere (a JS handler, a template block, a fallback such as a Member's name-or-username), list the existing copies and say where the shared version should live: a model property, an included template, a script loaded in `base.html`.
- **A class belongs to its surface:** a class a template uses is defined in that surface's section of `static/pursegraph.css` or is a shared component. Reusing another surface's class carries its styles along. The period stepper reused `.step`, the Get started card's class, and its padding pushed the arrow out of place (#177).
- **Test names say what the test checks:** a name that claims more than the assertions check (e.g. "is saved" when it checks an attribute) is a finding.
- **Comments read without the diff:** a comment says what the code is or why it is that way. It doesn't say what changed or what the code used to be.
- **Docstrings are reST:** parameters, returns and raises use field lists (`:param name:`, `:returns:`, `:raises Type:`), not Google or NumPy sections.
- **A data class's docstring describes the class:** it opens with what the class is and lists its fields, such as "One results page, as read by a page reader: its Items, reported count and blocked flag." An opener like "What a page reader makes of one page" is a finding.
- **Type hints are as specific as the code allows:** a parameter or return type names what the code accepts or returns, not a wider supertype. Prefer `list[Item]` to `list` or `Sequence[Item]` when only lists arrive, a dataclass to `dict[str, Any]` (see "A record is a dataclass"), a `Literal` or enum to `str` for a fixed set of values, and a concrete class to `object` or `Any`. A hint wider than the code needs is a finding.
- **A record is a dataclass:** a value with named parts is a dataclass (a pydantic model where it validates input), not a tuple read by index or a dict with fixed keys. A hint that nests containers more than one level deep (`dict[K, dict[str, tuple[str, set[str]]]]`) or returns a tuple of unlike things is a finding: name the parts as a dataclass, so the code reads `item.evidence`, not `item[1]`. A short-lived local tuple, such as a `for key, value in ...` pair, stays a tuple.
- **Optional parameters are keyword-only:** a parameter with a default, and any flag or `None`-able option, comes after a bare `*`: `def _trim(text, *, start_at=None, end_after=None)`, called as `_trim(text, start_at=a)`. The leading parameters the function can't do without stay positional. A call that passes an option by position (`_trim(text, a, b)`) is a finding.
- **A docstring opens with the result:** its first line says what the function returns (or does) in plain words, such as "Returns the time as "14:05", or "Tue 9 Dec 14:05" for another day." A line that only gestures at the shape (`repo -> app`, `HH:MM today, else ...`) or names an implementation detail instead of the result is a finding. Say what `None` or an empty value means when the function can return one.
- **Clear function names:** a function is named for what it does or returns, in full words, private functions (`_name`) too: `format_time_of_day`, not `clock`; `build_run_entry`, not `_run`. A short or cryptic name (`when`, `_kind_of`) that the reader must look up is a finding. Where the name cannot carry the whole intent, a docstring says the rest.
- **Compare shoots its own servers:** `scripts/compare` serves each side on a free port: it probes upward from its default port and stops with the server's log if the server exits, so another server already listening is never shot in its place.
- **Private functions, not inline ones:** a helper is a module-level `_name` function that takes what it needs as arguments, not a function defined inside another function. A nested `def` holding more than a line or two is a finding. A decorator's `wrapper` and a closure that must capture state may stay nested.
- **A docstring when the name can't say it all:** a function whose name does not fully state its intent has a docstring, private ones too, since Ruff's docstring rules skip them. A function with several steps, a loop, a retry or process handling, and no docstring, is a finding.
- **Tests conform to the code:** never add complexity to code just so a test can reach it: no constructor parameter, protocol or indirection that only a test uses (dependency injection for testing). The test patches the real dependency with `monkeypatch` (`monkeypatch.setattr(module, "HttpSource", FakeSource)`). An injection point that production code also uses stays. A parameter or abstraction whose only caller outside the definition is a test is a finding.
- **Every Python file, scripts included:** every Python rule here binds every Python file, including extension-less scripts (`bin/`, `scripts/`, `host/`); a finding in a script is a finding like any other. Ruff's `D1` rules enforce the missing docstrings in the check command.
- **A CLI explains itself in `--help`:** every `ArgumentParser` (and every Django `BaseCommand`, through `help` and `add_arguments`) has a `description`; every subparser has `help=` and `description=`; every `add_argument` has `help=` (say what the value is, its unit or choices, and its default). An argument or subcommand without help text is a finding. Run `--help` for the command and each subcommand, and read the output.
