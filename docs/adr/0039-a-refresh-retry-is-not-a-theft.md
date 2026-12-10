# A refresh retry is not a theft: a retry gets the answer it missed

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

**The token before the newest is a retry, not a theft, as long as the newest has never been
presented.** A retry that comes soon after the rotation gets the same answer again. A late one
gets a new successor, and the successor it never received stops working. Any older token ends the
grant, as before.

The grant, not each token, decides. It already has to be read on every refresh and extended with a
conditional write (ADR 0035). It now also records:

- `current`: the hash of the newest refresh token, and the token itself, sealed the way a client
  secret is (ADR 0035): AES-GCM under a key derived from the signing key, with the grant id bound
  in. A copy of the store still holds no live credential.
- `previous`: the hash of the token `current` replaced.
- `rotated_at`: when `current` was issued.

A refresh with token *T* reads the grant and decides:

| *T* is | Then |
|---|---|
| `current` | Rotate: `previous = T`, `current` = a new token, `rotated_at` = now. Outcome `refreshed`. |
| `previous`, within 120 s of `rotated_at` | Repeat: answer with the sealed `current` again, and a new access token. The grant's tokens are left as they are. Outcome `refresh_retried`. |
| `previous`, later | Replace: `current` = a new token, `rotated_at` = now, `previous` stays *T*. The successor that was never presented is now neither, so it is dead. Outcome `refresh_retried`. |
| anything else | Reuse: the grant is deleted. Outcome `refresh_replayed`. |

Presenting `current` moves it to `previous`, so "the newest has never been presented" needs no
flag of its own. It is simply true while *T* is still `previous`.

**Why the same answer, soon after.** Two copies of one refresh that arrive together are processed
in no particular order, and the client receives only the answer to the copy it is still waiting
for. If a retry replaced the successor, whichever copy went second would kill the token the first
was given. Half the time that is the one the client kept. Giving the same answer to both makes the
order irrelevant. 120 s covers the longest cold start measured (42 s, ADR 0037) plus the longest
retry delay seen (33 s), with room to spare.

**Why a new answer, later.** The 25 h case has nobody racing it, so order doesn't matter. And
handing over the same successor with no time limit would let two holders share a chain forever:
each would refresh with the other's `previous` and receive the same next token.

**A lost conditional write is no longer a theft.** The loser reads the grant again and decides
again, a bounded number of times, and is then answered `temporarily_unavailable`, a refusal a
client may retry. The grant is left alone. ADR 0035 counted a lost write as a replay because it
could not tell two clients from one client sending twice. With `previous` kept, it doesn't need to:
the same rule applies either way, and it still holds when one of the two is a thief (below).
`refresh_race` goes away as an outcome.

## What a thief gains

ADR 0035 already has a limit for a thief: one who steals the live refresh token keeps access until
the real client next refreshes. The client then presents a token that is no longer live, and the
grant ends. This rule keeps that limit, with one exception: a thief who refreshes within 120 s of
the client every time.

- **Steals `current` and redeems first.** The thief gets *U*, and *T* becomes `previous`. If the
  client's *T* comes after 120 s, it replaces *U* straight away, and the thief's next refresh ends
  the grant. If it comes within 120 s, the client is given *U* too, and the two now share it.
- **Stays in step.** Two holders of one chain keep sharing for as long as each of their refreshes
  lands within 120 s of the other's: the second gets the same token as the first, every time. Once
  either refreshes outside that window, the other's token is replaced or dead, and the grant ends at
  the next collision. Copilot's second review of this ADR pointed this out. **This exposure is
  accepted.** Staying in step means knowing when the real client will refresh, to within two
  minutes, every time, without seeing its traffic. A client here refreshes when someone uses it
  after the hour is up, not on a clock: the two token ages #274 recorded were 2.6 h and 4.3 h. A
  thief who guesses wrong once is cut off at the next collision. Both clients seen so far, Claude
  and Gemini, also register as confidential (`client_secret_post`), so a stolen refresh token is
  useless without the client's secret as well. Public clients are not refused, though, so this
  argument doesn't rely on that.
- **Keeps `previous` and presents it again and again.** Each presentation after 120 s replaces the
  client's `current` and gives the thief an hour's access token. The client's next refresh presents
  the dead token, and the grant ends. Detection comes on the client's next refresh, not the
  thief's, as Copilot's first review of this ADR pointed out.
- **Steals a spent token from long ago.** Only `previous` is honoured, and only until `current` is
  first presented. A token two or more rotations old ends the grant, as before.

What changes is what is worth stealing, and how sure detection is. ADR 0035 had one live refresh
token per grant. Now there can be two: `current`, and `previous` until `current` is first used. Either
one gets a thief access until the real client next refreshes more than 120 s apart from them. A
thief who refreshes within 120 s of the client every time is never detected. ADR 0035 caught them on
the client's first refresh. That's the price of answering a duplicated refresh the same way twice,
the case that signs people out today.

## What was not chosen

- **A reuse window alone** (Auth0's reuse interval, Okta's grace period): the old token works for a
  fixed time after rotation, and nothing more. It covers 0 s and 33 s but not the 25 h case. Here
  the window only decides *how* a retry is answered, not *whether* it is.
- **Always replacing on a retry.** It needs nothing sealed, but it depends on the order two
  simultaneous copies happen to be processed in. That is the order 12-09 22:59 happened to get
  right.
- **Always repeating, with no window.** It lets two holders share a chain forever (above).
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
- The grant now holds one sealed refresh token. Rotating the signing key leaves it unopenable. A
  rotation already ends every sign-in, so nothing new is lost.
- Revocation is unchanged: deleting the grant ends every token under it.
- #276 (longer access tokens) and #277 (shorter cold starts) are no longer needed to keep anyone
  signed in. They remain ways to make a wake-up less frequent or shorter.
- Telemetry (#274's table in infra/README.md) gains `refresh_retried`, with `retried_after_s` and
  whether it repeated or replaced, and loses `refresh_race`. `refresh_replayed` now means any
  token of the grant that is neither `current` nor `previous`: one two or more rotations old, one
  whose successor was used, or a successor that a late retry replaced.

## Built (#279)

Built as decided, with two differences:

- **`temporarily_unavailable` doesn't exist at `/token`.** The SDK allows only RFC 6749's token
  error codes, and that one belongs to `/authorize`. A refresh that loses the grant's write five
  times running is answered with a server error instead, which a client may retry, and is recorded
  as `refresh_contended`. The grant is left alone, as decided.
- **A grant that is already gone is `grant_gone`** when a refresh finds it so before writing
  anything, and `grant_revoked_during_refresh` only after one of its writes lost. A second copy of a
  replay therefore reads as `grant_gone`, not as a second replay.

**No decision rests on a read alone.** Cosmos is read at Session consistency, so a read on one
replica can lag a write made on another. Rotating, replacing, repeating and ending are each
confirmed by a write conditional on the version read: a repeat by a write that checks the tokens
are still as read, an ending by a delete that checks the same. A write that loses reads again and
decides again. Review caught the two that first went by the read alone (#281). One could hand a
replayed token a live one, and the other could end a sign-in for presenting its newest token.

The repeated token is sealed under its own key, derived from the signing key with a different
label from the client secrets' key, so neither kind of sealed value opens as the other.
