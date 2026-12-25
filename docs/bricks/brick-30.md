# Brick 30: reply-command parser

Needs: 29 · Gate: none · HLD: §6 (learning loop), §8 (reply commands)

## Goal
Rahul replies to a digest with one command per line, and the next run applies them.

| Command | Effect |
| --- | --- |
| `draft N` | Store the request as pending. Bricks 31 and 32 do the work; until then the reply block says "queued" |
| `skip N [reason]` | Close, 60-day cool-off. Reason: stack, domain, stage or location; stored for the v2 learned weights, no weight change now |
| `snooze N` | Close, 30-day cool-off |
| `sent N` | He sent the draft for N |
| `replied N` | The founder replied |
| `confirm N tier` | Only if Brick 29 built the Unreviewed section |

Job commands (`applied J482`, `save J482`, `skip J482`) belong to Brick 39. Build the parser so a new command, and a
`J` code as the target, can be added without changing it.

## Rules
1. At the start of each timer run, read new replies to digest threads in the BOT inbox. Accept only an exact From match
   with DIGEST_TO plus Gmail's DKIM pass, as Brick 21 does for alerts. Count the rejects.
2. N maps through digest_item of the digest being replied to, not the latest one.
3. Only new lines count: quoted text and signatures are ignored. Case and extra spaces do not matter. Phone replies
   (Gmail iOS and Android, HTML only) must work.
4. One message can hold several commands. A bad line gets its own error; the other lines still apply.
5. Each Gmail message is applied once. A crash halfway must not lose or repeat a command.
6. A Hot signals company with no outreach row: `draft` opens one, `skip` and `snooze` only start the cool-off.
   An invalid move (such as `sent` before a draft) is an error in plain words, not a crash.
7. The next digest opens with a short "Commands applied / errors" block. If there is no digest that run, the block
   waits for the next one. Commands alone do not send an email.
8. Turn on COMMANDS_ENABLED. If reading replies fails, the run continues and the summary says so; 3 runs in a row
   put a warning in the digest.
9. raw_text is private: never logged.

## Tests
Every command; quoted text from Gmail web, iOS and Android; another sender; DKIM fail; old digest's numbers; unknown N;
several lines with one bad; the same message twice; a crash between apply and mark; invalid moves; the waiting block.

## Acceptance (Rahul)
Reply `snooze 2` from his phone. The next digest shows it applied, and the company does not come back.
