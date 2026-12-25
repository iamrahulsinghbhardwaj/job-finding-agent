# Brick 42: status suggestions from forwarded emails (optional)

Needs: 40 · Gate: plan

## Goal
Forwarded confirmation, interview and rejection emails become one-tap status suggestions.

Build only if Rahul has used the UI for a month and updating by hand annoys him.

## Rules
1. He forwards mail to the BOT address, by hand or with his own Gmail filter. The agent never gets access to his inbox.
2. Accept only mail forwarded from DIGEST_TO, with the same sender and DKIM checks as Brick 30. Handle how a Gmail
   filter rewrites forwarded mail: show in the plan what the headers really look like.
3. One structured LLM call per email: company, role, kind (received, test, interview, rejected, offer, other), date. The
   text is untrusted. Capped per day.
4. Match to an open application by company, then role. Unsure or several: ask in the UI; never guess.
5. Only a suggestion: he confirms with one tap. An email alone never changes a status.
6. Store the extracted fields and the message id, not the email body. Links in it are never opened.

## Tests
Each kind on invented emails, several matches, no match, injected text, wrong sender, the same email twice, daily cap.

## Acceptance (Rahul)
Forward 5 real emails; at least 4 suggestions are right, and none changed anything before his tap.
