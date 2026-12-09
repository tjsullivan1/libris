# A refresh retry is not a theft: the token before the newest stays good until the newest is used

Amends ADR 0035. Settles #275, on the evidence gathered in #274.

ADR 0035 deletes a grant the moment a spent refresh token comes back, and the moment two requests
present one token together (RFC 9700 §4.14.2). It accepted a cost: "a client that retries a
refresh whose answer it never received … is signed out, not attacked." Because the app scales to
zero (ADR 0037), that cost turned out to be paid most days.

## What the sign-outs were

#274 put a reason on every `/token` refusal. Every Gemini sign-out it found has the same shape: a
refresh woke the app, and the client never used the token Libris issued in its place.

| When (UTC) | Wake | What came back | Seconds after rotation |
|---|---|---|---|
| 11-26 → 11-27 | yes | the old token, once more | about 25 h |
| 12-08 22:53 | 29 s | the old token, once more | 33 |
| 12-09 05:33 | 35 s | a second request at the same instant, which lost the conditional write | 0 |
| 12-09 22:59 | 25 s | a second copy, delivered with the first once the replica was up | 0 |

The last row was recorded with #278 in place: `refreshed`, then `refresh_replayed` with
`replayed_after_s=0`, then `401` on every call. The winning request has no span in Application
Insights, only its console log line, which fits a client that had already hung up on it. Gemini
waits less than a cold start lasts, then sends the same refresh again. Nothing was stolen in any
of the four.

## The decision

**A refresh token stays good while it is the grant's newest, or while it is the one before the
newest and the newest has never been presented.** Presenting the one before is a retry, not a
theft. It gets a new successor, and the successor it never received stops working. Any older token
ends the grant, as before.

The grant, not each token, decides. It already has to be read on every refresh and extended with a
conditional write (ADR 0035), so it now also records two token hashes:

- `current`: the hash of the newest refresh token.
- `previous`: the hash of the token `current` replaced.

A refresh with token *T* reads the grant and makes one conditional write to it:

| *T* is | Then |
|---|---|
| `current` | Rotate: `previous = T`, `current` = the new token. Outcome `refreshed`. |
| `previous` | Retry: `current` = a new token, and `previous` stays *T*. The successor that was never presented is now neither, so it is dead. Outcome `refresh_retried`. |
| anything else | Reuse: the grant is deleted. Outcome `refresh_replayed`. |

**A lost conditional write is no longer a theft.** The loser reads the grant again and decides
again. Two copies of one refresh arriving together become a rotation and a retry, and both are
answered. ADR 0035 counted a lost write as a replay because it could not tell two clients from one
client sending twice. With `previous` kept, it doesn't need to tell: the rule is the same either
way, and it still holds when one of the two is a thief (below).

`refresh_race` goes away as an outcome. A request that loses the write repeatedly is answered
`temporarily_unavailable`, a refusal a client may retry, and the grant is left alone.

## What a thief gains

The rule is safe if two holders of one chain still end up colliding. They do:

- **A thief who redeems first.** The thief presents `current` *T* and gets *U*. *T* becomes
  `previous`. When the real client presents *T*, that counts as a retry: the client gets *V*, and
  the thief's *U* dies. The thief's next refresh presents *U*, which is neither `current` nor
  `previous`, and the grant ends. ADR 0035 ended the grant one step earlier, on the client's *T*.
  Here it ends on the thief's next refresh instead. In both cases the thief holds an access token
  for at most an hour first.
- **A thief who stays in step.** Holders alternate, and each retry kills the other's newest token.
  Nobody can present a dead token without ending the grant, so two holders cannot share a chain for
  long.
- **A thief who holds a spent token from long ago.** Only `previous` is honoured, and only until
  `current` is first presented. A token two or more rotations old ends the grant, as before.

The cost is that what can be stolen grows from one live token to at most two per grant, `current`
and `previous`, and the second lasts only until `current` is first used. Detection still comes at
the next collision, as before.

## What was not chosen

- **A reuse window** (Auth0's reuse interval, Okta's grace period). A fixed number of seconds after
  rotation in which the old token still works. It covers 33 s and 0 s, but not the 25 h case, and
  it needs a number that has to outlast a cold start plus whatever retry delay a client picks. The
  rule above needs no number. It asks whether the client ever used what it was sent.
- **Answering a retry with the same successor.** This is idempotent, and safe even if a client
  receives both answers. But refresh tokens are stored only as hashes, so the successor would have
  to be kept sealed, as client secrets are (ADR 0035). And unless it also had a window, two holders
  could share one chain forever, each retry handing the other the same next token. A client that
  keeps a stale answer when it got both is the remaining risk, and nothing in #274 shows one.
- **Race only.** Treating only simultaneous requests as one client covers two of the four rows. The
  33 s and 25 h rows are sequential.
- **Ingress settings.** Everything recorded for 12-09 22:59 fits the client's own retry, held by
  the platform during the wake-up: the client timed out, and the winner's span is missing. Libris
  configures no retry policy, so it has nothing to switch off. If ingress retries ever turn out to
  be the cause, the rule above still answers them, because a duplicate is a retry.

## Consequences

- Refresh records stay as they are: hashed, kept until they expire, and pointing at their grant.
  The `spent` flag stops deciding anything. A refresh that finds a grant without `current` (one
  issued before this change) falls back to the old flag for that one rotation and writes `current`
  from then on, so nobody is signed out by the upgrade.
- Revocation is unchanged: deleting the grant ends every token under it.
- #276 (longer access tokens) and #277 (shorter cold starts) are no longer needed to keep anyone
  signed in. They remain ways to make a wake-up less frequent or shorter.
- Telemetry (#274's table in infra/README.md) gains `refresh_retried` and loses `refresh_race`.
  `refresh_replayed` keeps `replayed_after_s`, and now means a token at least two rotations old, or
  one whose successor was used.
