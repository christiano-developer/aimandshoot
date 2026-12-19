"""
context.py — Keeps one builder turn's tool-use conversation lean.

Between turns there is no history to manage: every prompt is assembled fresh
from the plan store (prompts/assembler.py). *Within* a turn there is. The
builder's ModelConversation resends the whole conversation on every tool
iteration, so each file read, test run and written file is paid for again
on every later call of the turn — growth is quadratic in the number of
tool steps.

`TurnContext` watches the tool results the orchestrator hands back and
cuts the waste it can see:

  1. **Repeat reads.** A read_file of a file whose content the model already
     has this turn — from an earlier read, or from its own write_file — gets
     a one-line pointer instead of the file again. Works on every provider,
     because the orchestrator controls what a tool result says.
  2. **Superseded results.** An earlier read of a file that has since been
     read again, or rewritten with write_file, is out of date; so is an
     earlier run of a command that has since been run again. They are
     elided in batches (ELIDE_BATCH_CHARS), because every history rewrite
     invalidates a provider prompt cache from that point on. A read followed
     by a str_replace is kept: it is still the model's map of the rest of
     the file, and eliding it would force a re-read before the next edit.
  3. **Budget.** When the estimated size of what the turn resends passes
     `budget_tokens`, the oldest large results outside the last
     KEEP_RECENT_STEPS steps are elided, oldest first, until it fits.

(2) and (3) rewrite results that are already in the conversation, and that
history belongs to the provider layer. The engine therefore only *decides*
what to elide and hands the decision to the conversation through one
optional method:

    convo.compact_tool_results({tool_call_id: replacement_text, ...})

If the conversation does not offer it (providers/router.py does not yet),
nothing is elided and (1) still applies. `apply()` feature-detects it.

Every elision leaves a pointer that says what was there and how to get it
back, so the model never silently loses information; a file whose read was
elided is forgotten by the repeat-read check, so a later read returns the
full content again.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Optional

#: Results this small are never worth eliding — the pointer is about as long.
MIN_ELIDE_CHARS = 600
#: Tool steps (model calls) whose results are never elided for budget.
KEEP_RECENT_STEPS = 2
#: Default per-turn resend budget, in estimated tokens (1 token ≈ 4 chars).
DEFAULT_BUDGET_TOKENS = 16_000
#: Superseded results are elided once they add up to this many chars (or
#: when the budget is passed) — batched, because each history rewrite
#: invalidates a provider prompt cache from that point on.
ELIDE_BATCH_CHARS = 6_000
#: Hard cap on a list_files tree returned to the model (chars).
LIST_FILES_CAP = 8_000


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def estimate_tokens(chars: int) -> int:
    return max(0, chars) // 4


@dataclass
class _Result:
    call_id: str
    name: str
    step: int
    chars: int
    key: str = ""  # resolved path for file tools, command for run_bash
    label: str = ""  # how the model named it (for pointer text)
    state: str = "live"  # live → marked (decided) → elided (applied)
    replacement: str = ""


@dataclass
class ContextUsage:
    """What one turn sent and saved — written to audit.jsonl as `context_usage`."""

    model_calls: int = 0
    prompt_chars: int = 0
    resent_chars: int = 0  # total chars of history sent across all calls
    # Chars that would have been resent without dedupe/elision, summed over
    # every call they would have ridden in — the input actually avoided.
    resent_chars_avoided: int = 0
    deduped_reads: int = 0
    dedupe_chars_saved: int = 0
    elided_results: int = 0
    elide_chars_saved: int = 0
    compaction_supported: Optional[bool] = None
    notes_saved: int = 0
    notes_fetched: int = 0

    def as_dict(self) -> dict:
        d = dict(self.__dict__)
        d["est_tokens_resent"] = estimate_tokens(self.resent_chars)
        d["est_tokens_avoided"] = estimate_tokens(self.resent_chars_avoided)
        return d


class TurnContext:
    """Per-turn bookkeeping of what the builder's conversation holds."""

    def __init__(self, budget_tokens: int = DEFAULT_BUDGET_TOKENS) -> None:
        self.budget_tokens = budget_tokens
        self.step = 0
        self.usage = ContextUsage()
        self._results: list[_Result] = []
        # path -> (sha of content the model holds, call_id that delivered it)
        self._known: dict[str, tuple[str, str]] = {}
        # Chars in the conversation right now (prompt + assistant inputs +
        # live tool results). Each model call resends all of it.
        self._live_chars = 0
        # Chars currently kept out of the conversation by dedupe/elision.
        self._saved_live = 0

    # -- feeding -----------------------------------------------------------

    def on_prompt(self, chars: int) -> None:
        self.usage.prompt_chars = chars
        self._live_chars += chars
        self._model_call()

    def on_model_output(self, chars: int) -> None:
        """Assistant text + tool-call inputs, which also stay in the history."""
        self._live_chars += max(0, chars)

    def on_results_sent(self) -> None:
        """Results for this step went back; the model is being called again."""
        self.step += 1
        self._model_call()

    def _model_call(self) -> None:
        self.usage.model_calls += 1
        self.usage.resent_chars += self._live_chars
        self.usage.resent_chars_avoided += self._saved_live

    # -- tool results ------------------------------------------------------

    def read_result(self, call_id: str, path: str, content: str,
                    display: Optional[str] = None) -> str:
        """Return what a successful read_file should tell the model.

        `path` is the resolved path (the dedupe key); `display` is how the
        model named it, used in the pointer text."""
        sha = _sha(content)
        known = self._known.get(path)
        shown = display or path
        if known and known[0] == sha:
            pointer = (
                f"[{shown} is unchanged since you last received its full "
                f"content this turn — use that copy. No need to read it again.]"
            )
            self.usage.deduped_reads += 1
            self.usage.dedupe_chars_saved += max(0, len(content) - len(pointer))
            self._saved_live += max(0, len(content) - len(pointer))
            self._track(call_id, "read_file", len(pointer), path, shown)
            return pointer
        self._supersede(lambda r: r.name == "read_file" and r.key == path,
                        f"you read {shown} again later")
        self._known[path] = (sha, call_id)
        self._track(call_id, "read_file", len(content), path, shown)
        return content

    def write_result(self, call_id: str, name: str, path: str, output: str,
                     content_after: Optional[str]) -> None:
        """A successful write_file / str_replace.

        write_file replaces the whole file and the model holds the new
        content in its own tool call, so earlier reads are fully superseded.
        str_replace changes one region: the earlier read is still the model's
        best map of the rest of the file, and eliding it would force a full
        re-read before the next edit — so it is kept until a fresh read
        supersedes it, or the budget needs the room. Either way the repeat-
        read check forgets the file unless the model wrote it in full."""
        if name == "write_file" and content_after is not None:
            self._supersede(
                lambda r: r.name == "read_file" and r.key == path,
                "the file was rewritten with write_file after this read",
            )
            self._known[path] = (_sha(content_after), call_id)
        else:
            self._known.pop(path, None)
        self._track(call_id, name, len(output), path)

    def bash_result(self, call_id: str, command: str, output: str) -> None:
        self._supersede(lambda r: r.name == "run_bash" and r.key == command,
                        f"`{command}` was run again later")
        self._track(call_id, "run_bash", len(output), command)

    def other_result(self, call_id: str, name: str, output: str, key: str = "") -> None:
        self._track(call_id, name, len(output), key)

    @staticmethod
    def cap_listing(output: str) -> str:
        if len(output) <= LIST_FILES_CAP:
            return output
        return output[:LIST_FILES_CAP] + (
            "\n[... tree truncated — call list_files on a subdirectory for more ...]"
        )

    # -- elision -------------------------------------------------------------

    def apply(self, convo) -> int:
        """Decide what to elide now and hand it to the conversation.

        Returns the number of results elided. Two triggers:
          - **budget**: the conversation is over `budget_tokens` — the oldest
            large results outside the last KEEP_RECENT_STEPS steps go, oldest
            first, together with everything already marked superseded;
          - **batch**: superseded results add up to ELIDE_BATCH_CHARS.
        Below both, superseded results stay marked but untouched. Rewriting
        history invalidates any provider prompt cache from the first edited
        message onward, so edits are batched rather than made every step.

        Feature-detected: without `compact_tool_results` nothing is touched
        and the marks are cleared, so the repeat-read check never points the
        model at content it no longer holds."""
        compact = getattr(convo, "compact_tool_results", None)
        if not callable(compact):
            self.usage.compaction_supported = False
            for r in self._results:
                if r.state == "marked":
                    r.state, r.replacement = "live", ""
            return 0
        self.usage.compaction_supported = True

        budget_chars = self.budget_tokens * 4
        over_budget = self._live_chars > budget_chars
        if over_budget:
            projected = self._live_chars - self._marked_savings()
            for r in self._results:
                if projected <= budget_chars:
                    break
                if (
                    r.state != "live"
                    or not r.call_id  # no id → the conversation cannot address it
                    or r.chars < MIN_ELIDE_CHARS
                    or r.step > self.step - KEEP_RECENT_STEPS
                ):
                    continue
                self._mark(r, "context budget for this turn")
                projected -= r.chars - len(r.replacement)
        if not over_budget and self._marked_savings() < ELIDE_BATCH_CHARS:
            return 0

        batch = {r.call_id: r.replacement for r in self._results if r.state == "marked"}
        if not batch:
            return 0
        compact(dict(batch))
        for r in self._results:
            if r.state != "marked":
                continue
            r.state = "elided"
            saved = max(0, r.chars - len(r.replacement))
            self._live_chars -= saved
            self._saved_live += saved
            self.usage.elided_results += 1
            self.usage.elide_chars_saved += saved
            # The model no longer holds this content in full.
            known = self._known.get(r.key)
            if known and known[1] == r.call_id:
                self._known.pop(r.key, None)
        return len(batch)

    def marked(self) -> dict[str, str]:
        """Replacement text for results marked for elision but not yet elided."""
        return {r.call_id: r.replacement for r in self._results if r.state == "marked"}

    # -- internals -----------------------------------------------------------

    def _track(self, call_id: str, name: str, chars: int, key: str, label: str = "") -> None:
        self._results.append(_Result(call_id, name, self.step, chars, key, label or key))
        self._live_chars += chars

    def _marked_savings(self) -> int:
        return sum(r.chars - len(r.replacement) for r in self._results if r.state == "marked")

    def _supersede(self, match, what: str) -> None:
        for r in self._results:
            if r.state == "live" and match(r) and r.chars >= MIN_ELIDE_CHARS and r.call_id:
                self._mark(r, f"superseded — {what}")

    def _mark(self, r: _Result, why: str) -> None:
        superseded = why.startswith("superseded")
        how = {
            "read_file": f"call read_file('{r.label}') again if you still need it",
            "run_bash": "the newer output is further down" if superseded
            else f"re-run `{r.label}` if you still need it",
        }.get(r.name, "repeat the call if you still need it")
        r.replacement = (
            f"[elided to save context ({why}): {r.name} result, {r.chars} chars — {how}.]"
        )
        r.state = "marked"
