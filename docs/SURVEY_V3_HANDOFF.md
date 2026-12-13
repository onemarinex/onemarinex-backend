# Survey version 3

The primary question offers five separate outcomes. All answers remain optional and require an owned eligible call with a recorded experience time. A HeyPorts cab booking is unnecessary.

| Primary outcome | Available follow-up |
| --- | --- |
| Successfully went ashore | Difficulty, access to desired welfare facilities, overall shore-leave satisfaction. Barriers and severity apply when delayed. |
| Wanted to go ashore but could not | Nonparticipation reason, actual barriers and severity. |
| Attempted shore leave but was denied | Nonparticipation reason, actual denial or obstacle categories and severity. Denial can involve immigration, port authority, shipping agent or another reported barrier. |
| Did not attempt shore leave | Nonparticipation reason. |
| Personally chose not to go ashore | Optional personal reason. |

Every primary outcome can report an extra-money demand. The respondent may select requested/unpaid, requested/paid, no request or prefer not to say. When requested, the form offers demanding-party category, amount demanded, amount paid and optional three-letter currency. Unpaid permits an explicit zero and rejects a positive amount paid. Overall satisfaction and facility-access questions appear only after actual shore leave. The questionnaire has no immigration-service rating or transport-service satisfaction question.

Changing the primary outcome clears difficulty, access, satisfaction, impact, reasons, severity and barriers. Changing payment classification clears obsolete party/amount/currency answers. Backend version-3 validation independently rejects incompatible answers.

## Example journeys

1. A shipping agent demands INR 1,000 and the crew member refuses. The crew member selects attempted and denied, agent payment barrier, requested but unpaid, amount demanded 1,000, amount paid 0, INR and shipping agent. The record contains no completed shore-leave satisfaction or facility experience.
2. A crew member stays aboard voluntarily. Personal choice has its own outcome and can include rest as the reason. It adds no denial or obstruction count.
3. Work duties prevent an attempt. Did not attempt records work duties separately from a voluntary decision.
4. Shore leave succeeds without a HeyPorts booking. The owned call and experience timestamp provide attribution. The crew member can answer the actual experience questions.
5. A saved earlier response combined did-not-attempt and personal choice. Editing preserves its original version until the respondent explicitly selects a version-3 outcome.

## Persistence, compatibility and rollback

Answers remain in the existing versioned JSON column. Version 3 adds two primary codes and a demanding-party field. No destructive SQL migration or guessed backfill is needed. Existing payloads, call attribution, source IDs, timestamps and frozen publications are retained. Legacy combined answers are reported under explicit legacy categories. Older NO answers cannot distinguish inability from denial, and older DID_NOT_ATTEMPT answers cannot distinguish non-attempt from personal choice. Each ambiguous category is excluded from both the numerator and denominator of the outcome-specific rates it cannot classify. The latest ambiguous answer never causes an older answer to be substituted.

New frozen publications retain version 3 for correct interpretation of the non-attempt category. Previously frozen publication payloads remain unchanged. Aggregate questions and rates continue to use the existing distinct-person, latest-answer and complementary-suppression rules. Requested and paid money use independent rates. Precise amounts, currency and demanding-party evidence stay outside company publication and ordinary cohort explorer answers.

Rollback requires an application version that understands these versioned JSON codes. Preserve recorded version-3 responses instead of replacing them with an older combined answer. An older deployment must fail safely or hide unsupported new outcomes. Do not reinterpret denied or personal-choice rows as another category.

These are implemented questionnaire specifications. Screenshots are supplied only through actual browser verification.
