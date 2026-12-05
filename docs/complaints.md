# Night-rehearsal complaints

A complaint records a noise incident at night. It is opened with the incident
day and minute interval plus the confirmed orders (confirmation slips, recorded
as acknowledgements) whose windows overlap that interval. The rooms of those
orders become the complaint's suspect rooms. A complaint is attributed to
exactly one suspect room. While the room is still unknown the complaint stays
`unidentified` and keeps all of its suspects; an incident whose confirmed
orders fall outside the interval, or with no confirmation yet, keeps an empty
suspect set until a correction moves the interval or adds evidence.

A late correction is a new revision of the same complaint. It may move the day,
start or end, add further confirmed evidence, or name the single attributed room.
Evidence that no longer overlaps the corrected interval is dropped, so the
suspects are recomputed on every revision. Corrections require the current
revision, so two concurrent corrections cannot interleave.

Every complaint mutation advances one global decision epoch. Search reads that
epoch and all complaint rows inside a single write transaction, so the
recommendation and the rationale it returns, and the receipt stored with it,
always describe one decision version.

## Recommendation rules

Search keeps the requested quota. It ranks bookable windows exactly as before
and then applies the complaint decisions:

* An `identified` complaint has one attribution branch: the blamed room.
* An `unidentified` complaint still circles several suspects, so each suspect is
  its own possible attribution branch.
* A chosen window is *involved* under a branch when it belongs to that possibly
  blamed room. The whole evening of the complained day counts, because the
  complaint is about that room, not just the incident minutes.
* If the plain score order already leaves at least one chosen window outside
  every branch, it is kept unchanged.
* Otherwise search returns the highest-scoring selection that still keeps one
  chosen window *uninvolved* under every branch. The rationale reports the
  score before and after the exchange, the windows dropped and added, and the
  uninvolved rooms that remain.
* If no selection of the requested size can avoid every branch, the plain score
  order is returned and `fully_involved_branches` names each complaint and
  possible attribution under which every returned window uses the blamed room.

The quota is never expanded to escape a complaint branch.

Commands: `register-complaint`, `attribute-complaint`, `correct-complaint`,
`complaints` and `complaint`. A search receipt (`search-receipt`) reports
`requires_refresh` once the acoustic contract or the complaint decision version
has moved, and holding or confirming a stale result is refused.
