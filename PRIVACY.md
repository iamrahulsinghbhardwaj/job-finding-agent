# Privacy policy: job digest

*Last updated: 12 December 2026*

**Job digest** is a personal, non-commercial tool. It runs this repository's code on a schedule and
emails its owner a digest of job postings. It is not offered to anyone else, and it has one user:
its owner.

## What the app accesses
The app signs in to **one Gmail account**: a dedicated account the owner created only for sending
the digest. It asks Google for two permissions on that account and uses them only as follows:

- **Send email** (`gmail.send`): to send the digest, from that account to the owner's own address.
- **Read email** (`gmail.readonly`), for two purposes only:
  - to search that account's **Sent** folder for a digest the app sent earlier, so that an
    interrupted run never sends the same digest twice. Here it reads only the message ID and
    subject of its own digests.
  - to read **job-alert emails** that companies send to that account because the owner subscribed
    it to their job alerts (for example Microsoft Careers). It reads only messages from the sender
    addresses listed in this repository's `companies.yaml`, and from them only the sender, the
    authentication result and the listed jobs' titles, locations and links.

  It never reads anything else in the mailbox.

## What it stores
After a send, it keeps Gmail's message ID for that digest in its own database, so it can
recognise the digest later. From job-alert emails it keeps the listed jobs (title, location and
link, without tracking parameters) and the Gmail message IDs it has already processed, so it does
not read the same alert twice. It never keeps email content, contacts or anything else from Gmail.

## What it shares
No Gmail data is sold, used for advertising, or used to train AI models. One transfer happens, only
to provide the digest itself: the **job title and location** of each job listed in a job-alert email
are sent, like jobs from public job boards, to the OpenAI API, which scores them against the owner's
CV. Nothing else from Gmail (no addresses, no other email content) is sent. OpenAI does not use API
data to train its models by default. Job postings come from public job boards and from the job-alert
emails described above.

## Security
The access token is kept as an encrypted secret: in GitHub Actions secrets, and in a local `.env`
file that is never committed. Logs record counts only, never email content or addresses.

## Removing access
The owner can revoke access at any time at
[myaccount.google.com/permissions](https://myaccount.google.com/permissions) (signed in as the bot
account). After that the app can no longer send or read anything.

## Contact
Open an issue on this repository.

The app's use of information received from Google APIs follows the
[Google API Services User Data Policy](https://developers.google.com/terms/api-services-user-data-policy),
including the Limited Use requirements.
