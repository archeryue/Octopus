"""What an agent is told when nobody answers its question in time.

One constant, in a module of its own, because two places need it: the session
manager sends it, and the history reader recognises it, so a stored answer
nobody gave is shown as that (interaction-review.md §1.3) without a field of
its own in the history format.
"""

AUTO_ANSWER_TEXT = (
        "No human is available to answer this question right now. "
        "Proceed with the task autonomously and try hard to finish it without "
        "asking again. Make the most reasonable choice and continue.\n\n"
        "Only stop and leave a clear note describing what you would have done "
        "if the next action is genuinely risky or irreversible — for example: "
        "destroying data, force-pushing or rewriting shared git history, "
        "deploying to production, modifying billing/payments, sending "
        "messages or emails to external recipients, or running commands that "
        "affect shared infrastructure. For everything else (ambiguous design "
        "choices, formatting, library picks, small refactors), pick the most "
        "reasonable option and keep going."
)


def is_auto_answer(type_: str, content: object) -> bool:
    """Whether a stored message is the answer Octopus gave for nobody."""
    return type_ == "question_answer" and content == AUTO_ANSWER_TEXT
