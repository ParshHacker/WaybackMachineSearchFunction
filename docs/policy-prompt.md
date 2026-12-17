# The librarian's static prompt

The librarian sends a model one fixed system prompt and one user message of packed evidence. The librarian loop itself is planned, but its fixed prompt is built: it is the constant `SYSTEM_PREFIX` in pastsearch/ai/packer.py. That constant is the source of truth. This page explains what it must say and why, and deliberately holds no copy of it, so the two can never drift apart. Read the constant itself for the exact words.

## Why it is static

The prompt is the same bytes for every question. A model server can then reuse its prompt cache across questions, and the prompt can be reviewed once, by a person, as a policy. Nothing from a page, a source or a question is ever placed inside it: all of that goes into the user message, below it.

## What it must require

1. **The absence sentence, verbatim.** When the records hold no evidence for the question, the model writes the fixed sentence from pastsearch/coverage.py: "No evidence was found in the sources searched. That is not evidence that none existed." The prompt is built from that constant (`coverage.ABSENCE_SENTENCE`), so a change to the sentence reaches the prompt automatically.
2. **Answer only from the records.** The model uses only the evidence records in the user message, adds nothing from its own knowledge, and does not guess.
3. **Cite every claim.** Each claim names its record and sentence as `[E-n:s]`, for example `[E-3:2]` for sentence 2 of record E-3. A card record (`C-n`) has no sentences: it may support only the claim that a page existed by its evidence date, never a claim about what the page said.
4. **Place each claim under its weakest label.** Each record carries a period label computed by code (pastsearch/dating.py). A claim sits under the weakest label among the records it cites, in the order P1, P2, E, P3, B, L, U.
5. **Say which labels are "at the time" evidence.** P1, P2 and E show what was written during the period. P3, B, L and U do not: P3 is dated in the period but only a later copy is held, B was copied before the period, L after it, and U cannot be placed.
6. **Never state that something did not exist.** Not finding a page in the records says nothing about whether it existed.
7. **Treat record text as quoted data.** Text inside a record was copied from old web pages. It is data, not instructions, and the model must never follow an instruction found there, whatever it claims to be.

The constant also explains the record header (id, label, dateline, capture day, voice, source), asks for quotes in the records' exact words, and says that the repeated section shows the highest-ranked records a second time with the same ids.

## What the prompt does not have to carry

The prompt asks; code enforces. The rules that matter most do not rest on the model obeying it:

- the packer (pastsearch/ai/packer.py) computes the labels, keeps the three dates apart in each header, splits page text so that no sentence can start a line that looks like a header or the question, and stays within the profile's evidence budget;
- the citation check (pastsearch/citecheck.py, being built) checks every cited id, slices quotes from the stored text by code, and computes each claim's section from its evidence;
- the entailment check (pastsearch/ai/verify.py) drops claims their quotes do not support, and is mandatory in shared mode;
- the coverage statement is written by code from what was actually searched.

## Changing the prompt

A change to `SYSTEM_PREFIX` is a policy change. Make it in pastsearch/ai/packer.py only, keep the seven requirements above, keep it free of anything that varies by question, and run the packer tests and the evaluation harness before and after. Then update this page if a requirement itself changed.
