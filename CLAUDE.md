# autoapply: notes for Claude sessions

## Writing in Brian's voice

Anything this bot writes as Brian must follow the `brian-writing-voice` skill. That covers application answers, cover
letters, interview emails, withdrawals, follow-ups and any new feature that drafts text he sends.

- The bot's copy of that voice is `autoapply/voice_default.md`. `Writer` always loads it, and a private `voice.md` adds
  notes on top. When the skill changes, update this file to match. Keep it to style rules only, with no personal facts,
  because the repo is public.
- Fixed templates (for example `interviews.reply_text`) are written in the same voice. A new template follows the skill
  and is reviewed against it.
- Length: never give the model a word or sentence count. Ask for substance: concise, but not oversimplified. The only
  hard limit is a character cap that the form itself sets.
- Write the time zone as "MST", never "Mountain".
- Show Brian new email wording before it goes out.
